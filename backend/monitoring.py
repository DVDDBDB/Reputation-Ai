"""Continuous AI Monitoring — snapshot-based KPI/review/engagement change detection.

Runs per-company on demand (sync trigger) and via periodic background task.
Generates AI-explained Alert cards (what changed, why, actions) with severity.
"""
from __future__ import annotations

import asyncio
import logging
import os
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from emergentintegrations.llm.chat import LlmChat, UserMessage

from db import (
    Alert,
    MonitoringSnapshot,
    db,
    new_id,
    utcnow,
)

EMERGENT_LLM_KEY = os.environ["EMERGENT_LLM_KEY"]
AI_PROVIDER = os.environ.get("AI_MODEL_PROVIDER", "openai")
AI_MODEL = os.environ.get("AI_MODEL_NAME", "gpt-5.4")

logger = logging.getLogger("locallift.monitoring")


def _chat(session_id: str, system: str) -> LlmChat:
    return LlmChat(api_key=EMERGENT_LLM_KEY, session_id=session_id,
                   system_message=system).with_model(AI_PROVIDER, AI_MODEL)


def _extract_json(text: str) -> Any:
    if not text:
        return None
    m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Snapshot builder
# ---------------------------------------------------------------------------

async def build_snapshot(tenant_id: str, business_id: str) -> dict:
    """Aggregate current KPIs / reviews / engagement into a comparable snapshot."""
    reviews = await db.reviews.find(
        {"tenant_id": tenant_id, "business_id": business_id}, {"_id": 0}
    ).sort("created_at", -1).to_list(200)
    kpis = await db.kpi_points.find(
        {"tenant_id": tenant_id, "business_id": business_id}, {"_id": 0}
    ).sort("week_start", 1).to_list(30)
    ig_count = await db.ig_comments.count_documents(
        {"tenant_id": tenant_id, "business_id": business_id})
    ig_neg = await db.ig_comments.count_documents(
        {"tenant_id": tenant_id, "business_id": business_id,
         "sentiment": "negative"})
    complaints_open = await db.complaints.count_documents(
        {"tenant_id": tenant_id, "business_id": business_id,
         "status": {"$ne": "resolved"}})

    ratings = [r["rating"] for r in reviews if isinstance(r.get("rating"), int)]
    avg_rating = round(sum(ratings) / len(ratings), 2) if ratings else 0.0
    total_reviews = len(reviews)
    latest_kpi = kpis[-1] if kpis else {}

    return {
        "avg_rating": avg_rating,
        "total_reviews": total_reviews,
        "visibility_score": latest_kpi.get("visibility_score", 0),
        "sentiment_score": latest_kpi.get("sentiment_score", 0.0),
        "ig_comment_count": ig_count,
        "ig_negative_count": ig_neg,
        "open_complaints": complaints_open,
    }


# ---------------------------------------------------------------------------
# Diff detection
# ---------------------------------------------------------------------------

def _classify_severity(kind: str, delta: float) -> str:
    if kind == "rating":
        if delta <= -0.3:
            return "critical"
        if delta <= -0.15:
            return "high"
        if delta <= -0.05:
            return "medium"
        return "low"
    if kind == "negative_ig":
        if delta >= 5:
            return "high"
        if delta >= 2:
            return "medium"
        return "low"
    if kind == "complaints":
        if delta >= 3:
            return "high"
        if delta >= 1:
            return "medium"
        return "low"
    if kind == "visibility":
        if delta <= -8:
            return "high"
        if delta <= -3:
            return "medium"
        return "low"
    if kind == "positive":
        return "low"
    return "low"


# ---------------------------------------------------------------------------
# Action routing — per-kind AI-fixable metadata
# ---------------------------------------------------------------------------

_ACTION_MAP: dict[str, dict] = {
    "rating_drop": {
        "can_ai_fix": True,
        "action_target": "reputation",
        "action_label": "Draft replies with AI",
    },
    "rating_up": {
        "can_ai_fix": False,
        "action_target": "reputation",
        "action_label": "Review new 5★ reviews",
    },
    "new_reviews": {
        "can_ai_fix": True,
        "action_target": "approvals",
        "action_label": "Review AI drafts",
    },
    "visibility_drop": {
        "can_ai_fix": True,
        "action_target": "audit",
        "action_label": "Run AI audit fix",
    },
    "engagement_negative": {
        "can_ai_fix": True,
        "action_target": "reputation",
        "action_label": "Moderate with AI",
    },
    "complaints_up": {
        "can_ai_fix": True,
        "action_target": "approvals",
        "action_label": "Open Approvals inbox",
    },
}


def _action_for_kind(kind: str) -> dict:
    return _ACTION_MAP.get(kind, {
        "can_ai_fix": False,
        "action_target": "none",
        "action_label": "Mark as read",
    })


def detect_changes(previous: dict, current: dict) -> list[dict]:
    """Return a list of change dicts describing meaningful deltas."""
    changes: list[dict] = []
    if not previous:
        return changes

    d_rating = round(current.get("avg_rating", 0) - previous.get("avg_rating", 0), 2)
    if abs(d_rating) >= 0.05:
        changes.append({
            "kind": "rating_drop" if d_rating < 0 else "rating_up",
            "metric": "avg_rating",
            "previous": previous.get("avg_rating"),
            "current": current.get("avg_rating"),
            "delta": d_rating,
            "severity": _classify_severity("rating", d_rating) if d_rating < 0 else "low",
        })

    d_reviews = current.get("total_reviews", 0) - previous.get("total_reviews", 0)
    if d_reviews > 0:
        changes.append({
            "kind": "new_reviews",
            "metric": "total_reviews",
            "previous": previous.get("total_reviews"),
            "current": current.get("total_reviews"),
            "delta": d_reviews,
            "severity": "low",
        })

    d_vis = current.get("visibility_score", 0) - previous.get("visibility_score", 0)
    if d_vis <= -3:
        changes.append({
            "kind": "visibility_drop",
            "metric": "visibility_score",
            "previous": previous.get("visibility_score"),
            "current": current.get("visibility_score"),
            "delta": d_vis,
            "severity": _classify_severity("visibility", d_vis),
        })

    d_neg = current.get("ig_negative_count", 0) - previous.get("ig_negative_count", 0)
    if d_neg >= 2:
        changes.append({
            "kind": "engagement_negative",
            "metric": "ig_negative_count",
            "previous": previous.get("ig_negative_count"),
            "current": current.get("ig_negative_count"),
            "delta": d_neg,
            "severity": _classify_severity("negative_ig", d_neg),
        })

    d_comp = current.get("open_complaints", 0) - previous.get("open_complaints", 0)
    if d_comp >= 1:
        changes.append({
            "kind": "complaints_up",
            "metric": "open_complaints",
            "previous": previous.get("open_complaints"),
            "current": current.get("open_complaints"),
            "delta": d_comp,
            "severity": _classify_severity("complaints", d_comp),
        })

    return changes


# ---------------------------------------------------------------------------
# AI explanation card generator
# ---------------------------------------------------------------------------

async def explain_change(change: dict, business: dict) -> dict:
    system = (
        "You are the AI Marketing Manager. Explain a detected change in a local "
        "business's marketing metrics for the owner. Return ONLY JSON with keys: "
        "title (short headline <=70 chars), what_changed (1 sentence), "
        "why (1-2 sentences of likely cause using the metrics), "
        "actions (array of 1-3 short action strings, imperative)."
    )
    prompt = (
        f"Business: {business.get('name')} ({business.get('category')})\n"
        f"Change kind: {change['kind']}\n"
        f"Metric: {change['metric']}\n"
        f"Previous: {change['previous']}\n"
        f"Current: {change['current']}\n"
        f"Delta: {change['delta']}\n"
        f"Severity: {change['severity']}\n"
    )
    chat = _chat(f"alert-{new_id('a')}", system)
    try:
        resp = await chat.send_message(UserMessage(text=prompt))
        data = _extract_json(resp)
        if isinstance(data, dict) and data.get("title"):
            return {
                "title": data.get("title", "")[:120],
                "what_changed": data.get("what_changed", ""),
                "why": data.get("why", ""),
                "actions": [str(a) for a in (data.get("actions") or [])][:3],
            }
    except Exception as exc:
        logger.warning("explain_change LLM failed: %s", exc)

    # Deterministic fallback
    return _fallback_explain(change, business)


def _fallback_explain(change: dict, business: dict) -> dict:
    name = business.get("name", "")
    templates: dict[str, dict] = {
        "rating_drop": {
            "title": f"Rating dropped by {abs(change['delta'])}",
            "what_changed": (
                f"Average rating fell from {change['previous']} to "
                f"{change['current']}."
            ),
            "why": (
                "New low-star reviews likely landed since the last snapshot. "
                "Check the newest Reputation entries for recurring themes."
            ),
            "actions": [
                "Open Reputation and reply to any 1-2★ reviews still unreplied",
                "Ask the AI Manager for a root-cause summary",
                "Route repeated complaints to the Approval Inbox",
            ],
        },
        "rating_up": {
            "title": f"Rating up {change['delta']}",
            "what_changed": (
                f"Average rating rose from {change['previous']} to "
                f"{change['current']}."
            ),
            "why": "Recent positive reviews are lifting your average.",
            "actions": ["Thank recent 5★ reviewers", "Share highlights on Instagram"],
        },
        "new_reviews": {
            "title": f"{change['delta']} new reviews",
            "what_changed": f"{change['delta']} new reviews came in since the last snapshot.",
            "why": "Steady inflow — a good moment to prioritise responses.",
            "actions": ["Review and reply from the Reputation inbox"],
        },
        "visibility_drop": {
            "title": f"Visibility dropped {change['delta']} pts",
            "what_changed": f"Visibility score moved from {change['previous']} to {change['current']}.",
            "why": (
                "Fewer new reviews, less social engagement, or profile changes "
                "may have reduced your local ranking proxy."
            ),
            "actions": [
                "Run a fresh AI Audit",
                "Ensure Google Business Profile is complete",
                "Post fresh content on Instagram this week",
            ],
        },
        "engagement_negative": {
            "title": f"{change['delta']} new negative comments",
            "what_changed": f"{name} received {change['delta']} more negative Instagram comments.",
            "why": "A recent post may be attracting spam/hate — check moderation rules.",
            "actions": ["Review the Comments tab", "Tighten moderation rules for high-risk classes"],
        },
        "complaints_up": {
            "title": f"{change['delta']} new open complaint(s)",
            "what_changed": f"Open complaints went from {change['previous']} to {change['current']}.",
            "why": "Fresh negative reviews were logged as complaints — needs attention.",
            "actions": ["Open Approvals and prioritise", "Ask AI Manager to draft a response"],
        },
    }
    fallback = templates.get(change["kind"], {
        "title": change["kind"],
        "what_changed": f"Change detected on {change['metric']}.",
        "why": "The metric moved beyond the change threshold.",
        "actions": ["Review the dashboard for context"],
    })
    return fallback


# ---------------------------------------------------------------------------
# Main runner
# ---------------------------------------------------------------------------

async def run_monitoring(tenant_id: str, business_id: str,
                         trigger: str = "sync") -> dict:
    """Compare latest snapshot to previous; create Alerts for meaningful deltas.

    For demo tenants (plan='demo') we apply small realistic drift on every sync
    so that alert cards genuinely surface for the owner. First-ever sync also
    creates a baseline snapshot BEFORE drift is applied, so even the very first
    click produces detectable changes.
    """
    biz = await db.businesses.find_one(
        {"tenant_id": tenant_id, "id": business_id}, {"_id": 0})
    if not biz:
        return {"error": "business_not_found"}

    tenant = await db.tenants.find_one({"id": tenant_id}, {"_id": 0})
    is_demo = (tenant or {}).get("plan") == "demo"

    prev_doc = await db.monitoring_snapshots.find_one(
        {"business_id": business_id}, {"_id": 0},
        sort=[("created_at", -1)],
    )
    previous_metrics = prev_doc.get("metrics") if prev_doc else None

    # Bootstrap: if there is no previous snapshot at all, capture a clean
    # baseline first so drift-vs-baseline diffs are meaningful.
    if previous_metrics is None:
        baseline_metrics = await build_snapshot(tenant_id, business_id)
        baseline_snap = MonitoringSnapshot(
            tenant_id=tenant_id, business_id=business_id,
            metrics=baseline_metrics, trigger="baseline",
        )
        await db.monitoring_snapshots.insert_one(baseline_snap.to_mongo())
        previous_metrics = baseline_metrics

    if is_demo:
        try:
            await _apply_demo_drift(tenant_id, business_id, biz)
        except Exception as exc:
            logger.warning("demo drift failed for %s: %s", business_id, exc)

    current_metrics = await build_snapshot(tenant_id, business_id)
    changes = detect_changes(previous_metrics, current_metrics)

    alerts_created: list[dict] = []
    for change in changes:
        # Skip low-severity noise for auto-alerts on sync
        if change["severity"] == "low" and change["kind"] not in (
                "rating_drop", "rating_up"):
            continue
        explanation = await explain_change(change, biz)
        fix_meta = _action_for_kind(change["kind"])
        alert = Alert(
            tenant_id=tenant_id,
            business_id=business_id,
            kind=change["kind"],
            severity=change["severity"],
            metric=change["metric"],
            previous_value=change["previous"],
            current_value=change["current"],
            delta=change["delta"],
            title=explanation["title"],
            what_changed=explanation["what_changed"],
            why=explanation["why"],
            actions=explanation["actions"],
            can_ai_fix=fix_meta["can_ai_fix"],
            action_target=fix_meta["action_target"],
            action_label=fix_meta["action_label"],
            trigger=trigger,
        )
        await db.alerts.insert_one(alert.to_mongo())
        alerts_created.append(alert.to_mongo())

    # Persist current snapshot
    snap = MonitoringSnapshot(
        tenant_id=tenant_id, business_id=business_id,
        metrics=current_metrics, trigger=trigger,
    )
    await db.monitoring_snapshots.insert_one(snap.to_mongo())

    return {
        "snapshot": current_metrics,
        "previous": previous_metrics,
        "changes_detected": len(changes),
        "alerts_created": len(alerts_created),
        "alerts": alerts_created,
    }


# ---------------------------------------------------------------------------
# Demo drift — small realistic mutation so alerts surface organically
# ---------------------------------------------------------------------------

import random

DRIFT_REVIEW_TEMPLATES = [
    (2, "Waited over 45 minutes past my appointment. Frustrating."),
    (1, "Charged for a service that was never explained. Feels like a billing error."),
    (2, "Staff seemed rushed today, felt like a number rather than a patient."),
    (1, "Really disappointed — quality was not what I expected from the reviews."),
    (2, "The wait time keeps getting worse, please fix scheduling."),
    (5, "Absolute delight — the team was amazing, thank you!"),
    (5, "Best visit I've had. Highly recommend."),
]

DRIFT_COMMENT_TEMPLATES = [
    ("negative", "Complaint", "Poor service today, will not return."),
    ("negative", "Abusive", "You guys are the worst."),
    ("negative", "Complaint", "Nobody replied to my DM. Not okay."),
]


async def _apply_demo_drift(tenant_id: str, business_id: str,
                            business: dict) -> None:
    """Apply bounded realistic drift so continuous monitoring visibly reacts."""
    r = random.random()

    # 1) Nudge the latest KPI point down (rating and visibility) — always.
    latest_kpi = await db.kpi_points.find_one(
        {"business_id": business_id}, {"_id": 0},
        sort=[("week_start", -1)],
    )
    if latest_kpi:
        new_rating = max(2.5, round(latest_kpi.get("rating", 4.2)
                                     - random.uniform(0.03, 0.12), 2))
        new_vis = max(30, latest_kpi.get("visibility_score", 85)
                          - random.randint(2, 6))
        await db.kpi_points.update_one(
            {"business_id": business_id, "week_start": latest_kpi["week_start"]},
            {"$set": {"rating": new_rating, "visibility_score": new_vis}},
        )

    # 2) Add a new low-star review (drives rating drop + new complaint + engagement).
    if r < 0.75:
        loc = await db.locations.find_one({"business_id": business_id}, {"_id": 0})
        rating, text = random.choice(DRIFT_REVIEW_TEMPLATES)
        sentiment = ("negative" if rating <= 2 else
                     "positive" if rating >= 4 else "neutral")
        severity = "high" if rating <= 2 else "low"
        rev = Review = None  # local scope reset (avoid capture)
        from db import Review as ReviewModel, Complaint as ComplaintModel
        rev = ReviewModel(
            tenant_id=tenant_id, business_id=business_id,
            location_id=(loc or {}).get("id", "loc_unknown"),
            reviewer_name="Live Sync Reviewer",
            rating=rating, text=text,
            sentiment=sentiment,
            complaint_category="wait_time" if "wait" in text.lower()
                else ("billing" if "billing" in text.lower() else "service"),
            severity=severity, urgency="high" if rating <= 2 else "low",
            analysed=True,
        )
        await db.reviews.insert_one(rev.to_mongo())
        if rating <= 2:
            comp = ComplaintModel(
                tenant_id=tenant_id, business_id=business_id,
                location_id=rev.location_id, source_review_id=rev.id,
                title=f"{rev.complaint_category.replace('_',' ').title()} — Live Sync Reviewer",
                category=rev.complaint_category or "general",
                severity="high", urgency="high", status="open",
                suggested_response="Reach out within 24h to acknowledge.",
            )
            await db.complaints.insert_one(comp.to_mongo())

    # 3) Sometimes flip a random Normal comment's sentiment to negative
    #    to simulate engagement drift.
    if r < 0.4:
        target = await db.ig_comments.find_one(
            {"business_id": business_id, "sentiment": {"$in": ["neutral", "positive"]}},
            {"_id": 0},
            sort=[("created_at", -1)],
        )
        if target:
            neg_sentiment, klass, new_text = random.choice(DRIFT_COMMENT_TEMPLATES)
            await db.ig_comments.update_one(
                {"id": target["id"]},
                {"$set": {"sentiment": neg_sentiment,
                          "classification": klass,
                          "text": new_text}},
            )


async def list_alerts(tenant_id: str, business_id: str,
                      limit: int = 30, unread_only: bool = False) -> list[dict]:
    q: dict = {"tenant_id": tenant_id, "business_id": business_id}
    if unread_only:
        q["read"] = False
    rows = await db.alerts.find(q, {"_id": 0}).sort(
        "created_at", -1).limit(limit).to_list(limit)
    # Backfill Phase-4 action metadata for legacy alerts written before
    # can_ai_fix / action_target / action_label existed.
    for r in rows:
        if (r.get("action_target") in (None, "", "none")
                or not r.get("action_label")
                or r.get("can_ai_fix") is None):
            fix_meta = _action_for_kind(r.get("kind", ""))
            r.setdefault("can_ai_fix", fix_meta["can_ai_fix"])
            if not r.get("action_target") or r.get("action_target") == "none":
                r["action_target"] = fix_meta["action_target"]
            if not r.get("action_label"):
                r["action_label"] = fix_meta["action_label"]
    return rows


async def mark_alert_read(tenant_id: str, alert_id: str) -> bool:
    r = await db.alerts.update_one(
        {"tenant_id": tenant_id, "id": alert_id},
        {"$set": {"read": True, "read_at": utcnow().isoformat()}},
    )
    return r.modified_count > 0


# ---------------------------------------------------------------------------
# Background scheduler (per-tenant loop)
# ---------------------------------------------------------------------------

_bg_task: Optional[asyncio.Task] = None
MONITORING_INTERVAL_SECONDS = int(os.environ.get("MONITORING_INTERVAL_SECONDS", "1800"))


async def _monitoring_loop() -> None:
    while True:
        try:
            await asyncio.sleep(MONITORING_INTERVAL_SECONDS)
            businesses = await db.businesses.find({}, {"_id": 0}).to_list(200)
            for b in businesses:
                try:
                    await run_monitoring(b["tenant_id"], b["id"], trigger="schedule")
                except Exception as exc:
                    logger.warning("monitoring failed for %s: %s", b["id"], exc)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.exception("monitoring loop error: %s", exc)


def start_background_monitoring() -> None:
    global _bg_task
    if _bg_task and not _bg_task.done():
        return
    loop = asyncio.get_event_loop()
    _bg_task = loop.create_task(_monitoring_loop())
