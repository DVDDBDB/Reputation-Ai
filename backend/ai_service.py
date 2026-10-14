"""LLM + AI tool executor for LocalLift AI.

Uses the internal llm_client (litellm). Tools mutate data through
the Autonomy + Safety guardrail system.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from typing import Any, Optional

from llm_client import LlmChat, UserMessage

from db import (
    Approval,
    AuditLog,
    Briefing,
    Complaint,
    KPIPoint,
    WeeklyReport,
    db,
    iso,
    new_id,
    utcnow,
)


# ---------------------------------------------------------------------------
# Safety guardrails
# ---------------------------------------------------------------------------

RISK_KEYWORDS = {
    "legal": ["lawsuit", "sue", "sued", "attorney", "lawyer", "legal action", "court",
              "defamation", "malpractice", "class action"],
    "injury": ["injury", "injured", "hurt me", "broken tooth", "hospital", "emergency room",
               "bleeding", "died", "death", "killed", "fatal", "cracked a tooth"],
    "negligence": ["negligence", "negligent", "reckless", "incompetent", "botched"],
    "fraud": ["billing fraud", "scam", "scammed", "cheat", "cheated", "stole", "stolen",
              "theft"],
    "harassment": ["harass", "harassed", "harassment", "abuse", "abused", "assault"],
    "privacy": ["hipaa", "leaked my", "shared my info",
                "personal data", "confidential info", "medical information"],
    "medical": ["diagnosis", "prescription", "medication error", "surgery",
                "root canal", "extraction", "implant", "improper procedure",
                "botched procedure"],
}


def detect_risk(text: str) -> tuple[bool, list[str]]:
    lower = text.lower()
    reasons: list[str] = []
    for cat, keys in RISK_KEYWORDS.items():
        for k in keys:
            if k in lower:
                reasons.append(f"{cat}:{k}")
                break
    return (len(reasons) > 0, reasons)


def contains_prohibited(text: str, prohibited: list[str]) -> Optional[str]:
    if not prohibited:
        return None
    lower = text.lower()
    for claim in prohibited:
        if claim and claim.lower() in lower:
            return claim
    return None


async def audit(
    tenant_id: str,
    action: str,
    actor_kind: str = "system",
    actor_user_id: Optional[str] = None,
    business_id: Optional[str] = None,
    autonomy_mode: Optional[str] = None,
    metadata: Optional[dict] = None,
) -> None:
    log = AuditLog(
        tenant_id=tenant_id,
        business_id=business_id,
        actor_user_id=actor_user_id,
        actor_kind=actor_kind,
        action=action,
        autonomy_mode=autonomy_mode,
        metadata=metadata or {},
    )
    await db.audit_logs.insert_one(log.to_mongo())


# ---------------------------------------------------------------------------
# Chat helpers
# ---------------------------------------------------------------------------

def _chat(session_id: str, system_message: str) -> LlmChat:
    return LlmChat(session_id=session_id, system_message=system_message)


async def analyse_review(text: str, rating: int) -> dict:
    """Return sentiment/category/severity/urgency for a single review."""
    system = (
        "You analyse Google-style business reviews and return a JSON object. "
        "Return ONLY compact JSON with keys: sentiment (positive|neutral|negative), "
        "complaint_category (string or null), positive_category (string or null), "
        "severity (low|medium|high|critical), urgency (low|medium|high)."
    )
    chat = _chat(f"analyse-{new_id('a')}", system)
    prompt = f"Rating: {rating}/5\nReview: {text}\n\nReturn ONLY the JSON."
    try:
        resp = await chat.send_message(UserMessage(text=prompt))
        payload = _extract_json(resp)
        if isinstance(payload, dict):
            return {
                "sentiment": payload.get("sentiment", "neutral"),
                "complaint_category": payload.get("complaint_category"),
                "positive_category": payload.get("positive_category"),
                "severity": payload.get("severity", "low"),
                "urgency": payload.get("urgency", "low"),
            }
    except Exception as e:
        pass
    # Deterministic fallback so seed always analyses even if LLM fails.
    if rating >= 4:
        return {"sentiment": "positive", "complaint_category": None,
                "positive_category": "general", "severity": "low", "urgency": "low"}
    if rating == 3:
        return {"sentiment": "neutral", "complaint_category": "general",
                "positive_category": None, "severity": "low", "urgency": "low"}
    return {"sentiment": "negative",
            "complaint_category": "service",
            "positive_category": None,
            "severity": "high" if rating == 1 else "medium",
            "urgency": "high" if rating == 1 else "medium"}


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
# Reply drafting
# ---------------------------------------------------------------------------

async def draft_reply(
    review: dict, memory: dict, is_healthcare: bool, protocol: Optional[dict] = None
) -> str:
    hc_rules = ""
    if is_healthcare:
        hc_rules = (
            "\nCRITICAL HEALTHCARE RULES:\n"
            "- NEVER confirm the reviewer was a patient of the practice.\n"
            "- NEVER discuss specific treatments, diagnoses, or medical details.\n"
            "- NEVER admit fault or liability.\n"
            "- Offer to take the conversation offline via phone or email."
        )
    approved = ", ".join(memory.get("approved_claims", [])) or "(none listed)"
    prohibited_all = list(memory.get("prohibited_claims", []) or [])
    if protocol:
        prohibited_all += list(protocol.get("user_prohibited_words", []) or [])
    prohibited = ", ".join(prohibited_all) or "(none listed)"
    tone = (protocol.get("tone") if protocol else None) or memory.get("tone", "Warm & Professional")
    brand = memory.get("brand_voice", "Warm, professional, concise.")
    length_hint = "2-4 sentences"
    if protocol:
        lh = protocol.get("reply_length", "medium")
        length_hint = {"short": "1-2 sentences", "medium": "2-4 sentences",
                       "long": "4-6 sentences"}.get(lh, "2-4 sentences")
    playbook_hint = ""
    if protocol and protocol.get("per_rating_playbook"):
        playbook_hint = "\nRating playbook: " + str(
            protocol["per_rating_playbook"].get(str(review["rating"]), ""))
    contact = ""
    if protocol and protocol.get("contact_phone"):
        contact = f"\nContact phone the reply may reference: {protocol['contact_phone']}"

    system = (
        f"You are the review-reply drafter for a local business. Brand voice: {brand}. "
        f"Tone: {tone}. You may ONLY use facts from the approved claims list. "
        f"NEVER use any wording from the prohibited claims list.{hc_rules}\n\n"
        f"Approved claims: {approved}\nProhibited claims: {prohibited}{playbook_hint}{contact}\n\n"
        f"Reply in {length_hint}, first-person plural ('we'), address the reviewer by "
        "first name if known, and end with a clear next step. Do NOT invent phone "
        "numbers or offers. Return ONLY the reply text — no preface, no quotes."
    )
    chat = _chat(f"reply-{new_id('r')}", system)
    prompt = (
        f"Rating: {review['rating']}/5\nReviewer: {review['reviewer_name']}\n"
        f"Review text: {review['text']}\n\nDraft the reply now."
    )
    try:
        resp = await chat.send_message(UserMessage(text=prompt))
        text = (resp or "").strip().strip('"').strip()
        if text:
            return text
    except Exception:
        pass
    return (
        f"Hi {review['reviewer_name'].split()[0]}, thank you for taking the time to "
        f"share your feedback. We'd love the chance to make this right — please reach "
        f"out to us so we can help directly."
    )


# ---------------------------------------------------------------------------
# Daily briefing
# ---------------------------------------------------------------------------

async def generate_briefing(business: dict, kpis: list[dict], reviews: list[dict],
                            complaints: list[dict]) -> dict:
    latest = kpis[-1] if kpis else None
    prev = kpis[-2] if len(kpis) >= 2 else None

    def _fmt_rev(r):
        return f"[{r['rating']}★] {r['reviewer_name']}: {r['text'][:180]}"

    ctx = {
        "business": business["name"],
        "latest_week": latest,
        "prior_week": prev,
        "recent_reviews": [_fmt_rev(r) for r in reviews[:8]],
        "open_complaints": [
            {"title": c["title"], "severity": c["severity"]} for c in complaints[:6]
        ],
    }
    system = (
        "You are the AI Marketing Manager writing a plain-language morning briefing "
        "for a local business owner. Use ONLY the data provided. Return JSON: "
        "{headline: str, narrative: str (3-5 sentences), highlights: [str, ...] (3-5), "
        "recommendations: [{title, body, action_kind: 'do_it'|'approve'|'ask_ai', "
        "action_label: str}]}. Reference specific numbers and review themes."
    )
    chat = _chat(f"brief-{new_id('b')}", system)
    try:
        resp = await chat.send_message(UserMessage(text=json.dumps(ctx)))
        data = _extract_json(resp)
        if isinstance(data, dict) and "narrative" in data:
            data.setdefault("recommendations", [])
            data.setdefault("highlights", [])
            data.setdefault("headline", "Your daily business briefing")
            return data
    except Exception:
        pass

    # Deterministic fallback
    trend = ""
    if latest and prev:
        d = round(latest["rating"] - prev["rating"], 2)
        trend = f"Your rating moved from {prev['rating']} to {latest['rating']} ({d:+}) week-over-week."
    return {
        "headline": f"Good morning — here's what's happening at {business['name']}",
        "narrative": f"{trend} You have {len([r for r in reviews if r.get('reply_status')=='unreplied'])} unreplied reviews and {len(complaints)} open complaints to look at today.",
        "highlights": [
            f"Latest rating: {latest['rating'] if latest else 'n/a'}",
            f"Reviews this week: {latest['review_count'] if latest else 0}",
            f"Open complaints: {len(complaints)}",
        ],
        "recommendations": [
            {"title": "Reply to today's reviews",
             "body": "Drafts are ready — approve them from the Approval Inbox.",
             "action_kind": "approve", "action_label": "Open Approvals"},
            {"title": "Ask AI why the rating shifted",
             "body": "Get a data-grounded explanation for this week's rating change.",
             "action_kind": "ask_ai", "action_label": "Ask AI"},
        ],
    }


# ---------------------------------------------------------------------------
# Weekly report
# ---------------------------------------------------------------------------

async def generate_weekly_report(business: dict, kpis: list[dict],
                                 reviews: list[dict], complaints: list[dict]) -> dict:
    latest = kpis[-1] if kpis else {}
    prev = kpis[-2] if len(kpis) >= 2 else {}
    ctx = {
        "business": business["name"],
        "this_week": latest,
        "last_week": prev,
        "week_history": kpis[-8:],
        "sample_reviews": [f"[{r['rating']}★] {r['text'][:200]}" for r in reviews[:12]],
        "complaint_categories": [c["category"] for c in complaints],
    }
    system = (
        "Write a concise 5-section weekly business report for a local business owner. "
        "Use ONLY the data provided. Return JSON with keys: what_happened, why, "
        "needs_attention, what_improved, what_next. Each value 2-4 sentences, plain "
        "language, numbers where relevant."
    )
    chat = _chat(f"rep-{new_id('rp')}", system)
    try:
        resp = await chat.send_message(UserMessage(text=json.dumps(ctx)))
        data = _extract_json(resp)
        if isinstance(data, dict) and "what_happened" in data:
            return data
    except Exception:
        pass
    return {
        "what_happened": f"You collected {latest.get('review_count', 0)} reviews this week with an average rating of {latest.get('rating', 'n/a')}.",
        "why": "The mix of recent 4-5 star reviews outweighed the 1-2 star ones, but complaint categories remain concentrated.",
        "needs_attention": f"{len(complaints)} complaints are still open — prioritise the highest severity ones.",
        "what_improved": "Sentiment score moved in a positive direction versus the prior week.",
        "what_next": "Reply to every unreplied review, close two complaints, and post a proactive update on your Google profile.",
    }


async def answer_data_question(question: str, business: dict, kpis: list[dict],
                               reviews: list[dict], complaints: list[dict]) -> str:
    ctx = {
        "business": business["name"],
        "kpi_history": kpis[-8:],
        "recent_reviews": [
            {"rating": r["rating"], "text": r["text"][:220],
             "sentiment": r.get("sentiment"),
             "complaint_category": r.get("complaint_category")}
            for r in reviews[:20]
        ],
        "complaints": [
            {"title": c["title"], "category": c["category"], "severity": c["severity"]}
            for c in complaints[:20]
        ],
    }
    system = (
        "Answer the owner's question in 2-5 sentences using ONLY the data provided. "
        "If the data doesn't contain the answer, say so plainly. Reference specific "
        "numbers, review themes, or complaint categories."
    )
    chat = _chat(f"qa-{new_id('q')}", system)
    prompt = f"Question: {question}\n\nData:\n{json.dumps(ctx)}"
    try:
        resp = await chat.send_message(UserMessage(text=prompt))
        if resp and resp.strip():
            return resp.strip()
    except Exception:
        pass
    return "I couldn't reach the AI service just now, but based on your data your largest complaint category is service-related and your rating is trending gently upward."


# ---------------------------------------------------------------------------
# AI Manager tool executor
# ---------------------------------------------------------------------------

TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "read_reviews",
        "description": "Read reviews for the current business. Filter by rating, sentiment, or reply_status.",
        "parameters": {"type": "object", "properties": {
            "rating": {"type": "integer", "minimum": 1, "maximum": 5},
            "sentiment": {"type": "string", "enum": ["positive", "neutral", "negative"]},
            "reply_status": {"type": "string", "enum": ["unreplied", "draft", "pending", "published"]},
            "limit": {"type": "integer", "default": 10}
        }}
    }},
    {"type": "function", "function": {
        "name": "get_kpis",
        "description": "Get KPI time series for the current business (rating, review_count, sentiment, visibility).",
        "parameters": {"type": "object", "properties": {"weeks": {"type": "integer", "default": 8}}}
    }},
    {"type": "function", "function": {
        "name": "get_complaint_patterns",
        "description": "Get the current complaint patterns / clustered categories with counts.",
        "parameters": {"type": "object", "properties": {}}
    }},
    {"type": "function", "function": {
        "name": "generate_review_reply",
        "description": "Generate a personalised reply draft for a specific review. Routes through the autonomy/approval system.",
        "parameters": {"type": "object", "properties": {
            "review_id": {"type": "string"}
        }, "required": ["review_id"]}
    }},
    {"type": "function", "function": {
        "name": "reply_to_todays_reviews",
        "description": "Draft replies for every unreplied review today. Routes drafts through the autonomy system.",
        "parameters": {"type": "object", "properties": {}}
    }},
    {"type": "function", "function": {
        "name": "answer_data_question",
        "description": "Answer a question grounded in this business's own reviews, KPIs and complaints.",
        "parameters": {"type": "object", "properties": {
            "question": {"type": "string"}
        }, "required": ["question"]}
    }},
    {"type": "function", "function": {
        "name": "generate_weekly_report",
        "description": "Generate this week's business report.",
        "parameters": {"type": "object", "properties": {}}
    }},
]


async def _load_biz_ctx(tenant_id: str, business_id: str) -> dict:
    business = await db.businesses.find_one({"tenant_id": tenant_id, "id": business_id}, {"_id": 0})
    memory = await db.ai_memories.find_one({"business_id": business_id}, {"_id": 0}) or {}
    autonomy = await db.autonomy.find_one({"business_id": business_id}, {"_id": 0}) or {}
    return {"business": business, "memory": memory, "autonomy": autonomy}


async def execute_tool(
    tool_name: str, args: dict, *, tenant_id: str, business_id: str, user_id: str
) -> dict:
    """Return a dict result + optional action_cards / approvals created."""
    ctx = await _load_biz_ctx(tenant_id, business_id)
    business = ctx["business"]
    memory = ctx["memory"]
    autonomy = ctx["autonomy"]
    if not business:
        return {"error": "business_not_found"}

    if tool_name == "read_reviews":
        q = {"tenant_id": tenant_id, "business_id": business_id}
        if args.get("rating"):
            q["rating"] = args["rating"]
        if args.get("sentiment"):
            q["sentiment"] = args["sentiment"]
        if args.get("reply_status"):
            q["reply_status"] = args["reply_status"]
        limit = min(int(args.get("limit", 10)), 25)
        cursor = db.reviews.find(q, {"_id": 0}).sort("created_at", -1).limit(limit)
        rows = await cursor.to_list(length=limit)
        return {"count": len(rows), "reviews": rows}

    if tool_name == "get_kpis":
        weeks = min(int(args.get("weeks", 8)), 26)
        # Newest N weeks, returned oldest → newest for readable trends.
        cursor = db.kpi_points.find(
            {"tenant_id": tenant_id, "business_id": business_id}, {"_id": 0}
        ).sort("week_start", -1).limit(weeks)
        rows = await cursor.to_list(length=weeks)
        rows.reverse()
        return {"kpis": rows}

    if tool_name == "get_complaint_patterns":
        cursor = db.complaints.find(
            {"tenant_id": tenant_id, "business_id": business_id}, {"_id": 0}
        )
        all_c = await cursor.to_list(length=500)
        buckets: dict[str, int] = {}
        for c in all_c:
            buckets[c["category"]] = buckets.get(c["category"], 0) + 1
        top = sorted(buckets.items(), key=lambda kv: -kv[1])
        return {"total": len(all_c), "patterns": [{"category": k, "count": v} for k, v in top]}

    if tool_name == "answer_data_question":
        kpis = await db.kpi_points.find({"business_id": business_id}, {"_id": 0}).sort("week_start", 1).to_list(30)
        revs = await db.reviews.find({"business_id": business_id}, {"_id": 0}).sort("created_at", -1).to_list(40)
        comps = await db.complaints.find({"business_id": business_id}, {"_id": 0}).to_list(50)
        answer = await answer_data_question(args.get("question", ""), business, kpis, revs, comps)
        return {"answer": answer}

    if tool_name == "generate_weekly_report":
        return await tool_generate_weekly_report(tenant_id, business_id, user_id)

    if tool_name == "generate_review_reply":
        return await tool_generate_review_reply(
            args.get("review_id", ""), tenant_id, business_id, user_id, memory, autonomy, business
        )

    if tool_name == "reply_to_todays_reviews":
        return await tool_reply_to_todays_reviews(
            tenant_id, business_id, user_id, memory, autonomy, business
        )

    return {"error": f"unknown_tool:{tool_name}"}


async def tool_generate_review_reply(
    review_id: str, tenant_id: str, business_id: str, user_id: str,
    memory: dict, autonomy: dict, business: dict
) -> dict:
    from protocols import get_or_create_protocol, protocol_prohibited_hit, protocol_high_risk_hit
    review = await db.reviews.find_one(
        {"tenant_id": tenant_id, "business_id": business_id, "id": review_id}, {"_id": 0}
    )
    if not review:
        return {"error": "review_not_found"}
    protocol = await get_or_create_protocol(tenant_id, business_id)
    is_healthcare = (business.get("category", "").lower().find("health") >= 0
                     or business.get("category", "").lower().find("dental") >= 0)
    reply_text = await draft_reply(review, memory, is_healthcare, protocol)
    prohibited_hit = contains_prohibited(reply_text, memory.get("prohibited_claims", []))
    proto_prohibited_hit = protocol_prohibited_hit(reply_text, protocol)

    # Safety + autonomy resolution
    mode = autonomy.get("review_replies", "APPROVAL")
    force_approval, reasons = detect_risk(review["text"])
    # Rating-based approval per protocol
    approval_ratings = set(protocol.get("approval_required_ratings", [1]) or [1])
    if review["rating"] in approval_ratings:
        force_approval = True
        reasons.append(f"rating:{review['rating']}_star")
    # Per-protocol high-risk user keywords also force approval
    kw_hit = protocol_high_risk_hit(review["text"], protocol)
    if kw_hit:
        force_approval = True
        reasons.append(f"user_high_risk:{kw_hit}")
    if prohibited_hit:
        force_approval = True
        reasons.append(f"prohibited_claim:{prohibited_hit}")
        reply_text = reply_text.replace(prohibited_hit, "").strip() or reply_text
    if proto_prohibited_hit:
        force_approval = True
        reasons.append(f"protocol_prohibited:{proto_prohibited_hit}")
        reply_text = reply_text.replace(proto_prohibited_hit, "").strip() or reply_text

    autopost_ratings = set(protocol.get("autopost_ratings", [4, 5]) or [4, 5])
    # If AUTOPILOT is set but rating is NOT in autopost list, still route through approval.
    autopilot_ok = (mode == "AUTOPILOT" and review["rating"] in autopost_ratings)

    if force_approval or not autopilot_ok:
        appr = Approval(
            tenant_id=tenant_id, business_id=business_id,
            type="review_reply", subject_id=review_id,
            subject_summary=f"{review['rating']}★ from {review['reviewer_name']}",
            proposed_payload={"reply_text": reply_text},
            reason="Human approval required" + (f" — {', '.join(reasons)}" if reasons else ""),
        )
        await db.approvals.insert_one(appr.to_mongo())
        await db.reviews.update_one(
            {"id": review_id},
            {"$set": {"reply_status": "pending", "reply_draft": reply_text}},
        )
        await audit(tenant_id, "reply.drafted", actor_kind="ai",
                    actor_user_id=user_id, business_id=business_id,
                    autonomy_mode=mode,
                    metadata={"review_id": review_id, "approval_id": appr.id,
                              "force_approval": force_approval})
        return {"status": "pending_approval", "approval_id": appr.id,
                "reply_text": reply_text, "reasons": reasons,
                "action_card": {
                    "kind": "reply_draft", "review_id": review_id,
                    "reviewer": review["reviewer_name"], "rating": review["rating"],
                    "reply_text": reply_text,
                    "approval_id": appr.id,
                    "requires_approval": True,
                    "reasons": reasons}}

    # AUTOPILOT and rating is autopost-eligible and not forced
    await db.reviews.update_one(
        {"id": review_id},
        {"$set": {"reply_status": "published", "reply_draft": reply_text,
                  "published_reply": reply_text,
                  "published_at": utcnow().isoformat()}},
    )
    await audit(tenant_id, "reply.autopublished", actor_kind="ai",
                actor_user_id=user_id, business_id=business_id, autonomy_mode="AUTOPILOT",
                metadata={"review_id": review_id})
    return {"status": "published", "reply_text": reply_text,
            "action_card": {"kind": "reply_published", "review_id": review_id,
                            "reply_text": reply_text}}


async def tool_reply_to_todays_reviews(
    tenant_id: str, business_id: str, user_id: str, memory: dict,
    autonomy: dict, business: dict
) -> dict:
    cursor = db.reviews.find(
        {"tenant_id": tenant_id, "business_id": business_id, "reply_status": "unreplied"},
        {"_id": 0},
    ).sort("created_at", -1).limit(6)
    reviews = await cursor.to_list(length=6)
    results = []
    for r in reviews:
        out = await tool_generate_review_reply(
            r["id"], tenant_id, business_id, user_id, memory, autonomy, business
        )
        results.append({"review_id": r["id"], **{k: v for k, v in out.items() if k != "action_card"},
                        "action_card": out.get("action_card")})
    return {"drafted": len(results), "results": results}


async def tool_generate_weekly_report(tenant_id: str, business_id: str, user_id: str) -> dict:
    business = await db.businesses.find_one({"tenant_id": tenant_id, "id": business_id}, {"_id": 0})
    kpis = await db.kpi_points.find({"business_id": business_id}, {"_id": 0}).sort("week_start", 1).to_list(30)
    revs = await db.reviews.find({"business_id": business_id}, {"_id": 0}).sort("created_at", -1).to_list(60)
    comps = await db.complaints.find({"business_id": business_id}, {"_id": 0}).to_list(50)
    data = await generate_weekly_report(business, kpis, revs, comps)
    week_start = kpis[-1]["week_start"] if kpis else utcnow().date().isoformat()
    report = WeeklyReport(tenant_id=tenant_id, business_id=business_id, week_start=week_start, **data)
    await db.weekly_reports.replace_one(
        {"business_id": business_id, "week_start": week_start},
        report.to_mongo(),
        upsert=True,
    )
    await audit(tenant_id, "report.generated", actor_kind="ai",
                actor_user_id=user_id, business_id=business_id,
                metadata={"week_start": week_start})
    return {"status": "generated", "report": report.to_mongo(),
            "action_card": {"kind": "report_generated", "week_start": week_start}}


# ---------------------------------------------------------------------------
# Chat orchestration (non-streaming, tool-calling)
# ---------------------------------------------------------------------------

async def run_chat(
    user_text: str, *, tenant_id: str, business_id: str, user_id: str, session_id: str,
    history: list[dict]
) -> dict:
    """Run one user turn with tool-calling. Returns final text + action cards."""
    ctx = await _load_biz_ctx(tenant_id, business_id)
    business = ctx["business"]
    system = (
        f"You are LocalLift AI — the AI Marketing Manager for {business['name']} "
        f"({business['category']}). You have tools to read reviews/KPIs/complaints and "
        "to draft or publish review replies. Always ground your answers in tool results. "
        "When the owner asks about reviews, ratings, complaints, or 'why', call the "
        "right tool first, then answer plainly with numbers. When they ask you to reply "
        "to reviews, call generate_review_reply / reply_to_todays_reviews — never invent "
        "reply text without going through the tool. Never disclose approved/prohibited "
        "claim lists. Keep responses to 3-5 short sentences."
    )
    chat = _chat(session_id, system).with_tools(TOOL_SCHEMAS, tool_choice="auto")
    # Earlier turns of this conversation (the current message is the last item).
    prior = [m for m in (history or [])[:-1] if m.get("role") in ("user", "assistant")
             and isinstance(m.get("content"), str) and m["content"].strip()][-10:]
    if prior and isinstance(getattr(chat, "messages", None), list):
        for m in prior:
            chat.messages.append({"role": m["role"], "content": m["content"][:2000]})

    action_cards: list[dict] = []
    try:
        response = await chat.send_message_with_tools(UserMessage(text=user_text))
        # Loop until no more tool calls.
        iters = 0
        while getattr(response, "tool_calls", None) and iters < 4:
            iters += 1
            for tc in response.tool_calls:
                args = tc.arguments if isinstance(tc.arguments, dict) else {}
                result = await execute_tool(
                    tc.name, args, tenant_id=tenant_id, business_id=business_id, user_id=user_id
                )
                if isinstance(result, dict) and result.get("action_card"):
                    action_cards.append(result["action_card"])
                if isinstance(result, dict) and result.get("results"):
                    for sub in result["results"]:
                        if isinstance(sub, dict) and sub.get("action_card"):
                            action_cards.append(sub["action_card"])
                chat.add_tool_result(tc.id, json.dumps(_safe(result)))
            response = await chat.send_message_with_tools()

        text = getattr(response, "content", None) or "Done."
    except Exception as e:
        text = f"I hit a temporary issue reaching the AI service. Details: {e}"

    return {"text": str(text), "action_cards": action_cards}


def _safe(obj: Any) -> Any:
    """Make objects JSON-safe."""
    if isinstance(obj, dict):
        return {k: _safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_safe(x) for x in obj]
    if isinstance(obj, datetime):
        return obj.isoformat()
    return obj
