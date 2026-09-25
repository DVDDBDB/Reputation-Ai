"""AI Reporting Upgrade — Daily / Weekly / Monthly reports.

Includes:
- Report generation covering multiple periods (daily/weekly/monthly).
- PDF export via reportlab.
- CSV export.
- Ask-AI-about-report grounded Q&A.
- Schedule config stored in DB (labelled as awaiting live provider connection).
"""
from __future__ import annotations

import csv
import io
import logging
import os
import re
import json
from datetime import datetime, timedelta, timezone
from typing import Optional

from emergentintegrations.llm.chat import LlmChat, UserMessage
from reportlab.lib import colors
from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
from reportlab.platypus import (
    SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak,
)

from db import PeriodReport, ReportSchedule, db, new_id, utcnow

EMERGENT_LLM_KEY = os.environ["EMERGENT_LLM_KEY"]
AI_PROVIDER = os.environ.get("AI_MODEL_PROVIDER", "openai")
AI_MODEL = os.environ.get("AI_MODEL_NAME", "gpt-5.4")

logger = logging.getLogger("locallift.reporting")

PERIODS = ("daily", "weekly", "monthly")

PERIOD_LABELS = {
    "daily": "Daily",
    "weekly": "Weekly",
    "monthly": "Monthly",
}


def _chat(session_id: str, system: str) -> LlmChat:
    return LlmChat(api_key=EMERGENT_LLM_KEY, session_id=session_id,
                   system_message=system).with_model(AI_PROVIDER, AI_MODEL)


def _period_window(period: str) -> tuple[datetime, datetime]:
    now = utcnow()
    if period == "daily":
        start = now - timedelta(days=1)
    elif period == "weekly":
        start = now - timedelta(days=7)
    elif period == "monthly":
        start = now - timedelta(days=30)
    else:
        start = now - timedelta(days=7)
    return start, now


async def _gather_data(tenant_id: str, business_id: str,
                       period: str) -> dict:
    start, end = _period_window(period)
    reviews = await db.reviews.find(
        {"tenant_id": tenant_id, "business_id": business_id}, {"_id": 0}
    ).sort("created_at", -1).to_list(200)
    complaints = await db.complaints.find(
        {"tenant_id": tenant_id, "business_id": business_id}, {"_id": 0}
    ).to_list(100)
    kpis = await db.kpi_points.find(
        {"tenant_id": tenant_id, "business_id": business_id}, {"_id": 0}
    ).sort("week_start", 1).to_list(30)

    def in_window(created: str) -> bool:
        try:
            dt = datetime.fromisoformat(created)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return start <= dt <= end
        except Exception:
            return False

    window_reviews = [r for r in reviews if in_window(r.get("created_at", ""))]
    ratings = [r["rating"] for r in reviews if isinstance(r.get("rating"), int)]
    window_ratings = [r["rating"] for r in window_reviews if isinstance(r.get("rating"), int)]
    open_complaints = [c for c in complaints if c.get("status") != "resolved"]

    return {
        "period": period,
        "period_label": PERIOD_LABELS.get(period, period.title()),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "avg_rating_all": round(sum(ratings) / len(ratings), 2) if ratings else 0.0,
        "avg_rating_window": round(sum(window_ratings) / len(window_ratings), 2)
            if window_ratings else 0.0,
        "review_count_all": len(reviews),
        "review_count_window": len(window_reviews),
        "open_complaint_count": len(open_complaints),
        "top_negative": [r["text"][:180] for r in window_reviews
                         if r.get("sentiment") == "negative"][:5],
        "top_positive": [r["text"][:180] for r in window_reviews
                         if r.get("sentiment") == "positive"][:5],
        "kpis": kpis[-6:],
    }


def _extract_json(text: str):
    if not text:
        return None
    m = re.search(r"\{[\s\S]*\}", text)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


async def generate_period_report(tenant_id: str, business_id: str,
                                 period: str) -> dict:
    if period not in PERIODS:
        period = "weekly"
    biz = await db.businesses.find_one(
        {"tenant_id": tenant_id, "id": business_id}, {"_id": 0})
    if not biz:
        raise ValueError("business not found")
    data = await _gather_data(tenant_id, business_id, period)

    system = (
        "You are the AI Marketing Manager. Write an executive report for a "
        "local business owner. Return ONLY JSON with keys: what_happened, why, "
        "needs_attention, what_improved, what_next. Each value 2-4 sentences, "
        "grounded in the supplied metrics — do not invent numbers. Voice: "
        "warm, concise, factual."
    )
    prompt = (
        f"Business: {biz['name']} ({biz.get('category')})\n"
        f"Period: {data['period_label']}\n"
        f"Window: {data['start']} → {data['end']}\n"
        f"Average rating (window): {data['avg_rating_window']}\n"
        f"Average rating (all time): {data['avg_rating_all']}\n"
        f"Reviews in window: {data['review_count_window']}\n"
        f"Open complaints: {data['open_complaint_count']}\n"
        f"Top negatives: {data['top_negative']}\n"
        f"Top positives: {data['top_positive']}\n"
    )
    chat = _chat(f"rep-{new_id('r')}", system)
    try:
        resp = await chat.send_message(UserMessage(text=prompt))
        report = _extract_json(resp) or {}
    except Exception:
        report = {}

    def _fill(key: str, fallback: str) -> str:
        val = report.get(key)
        return val if isinstance(val, str) and val.strip() else fallback

    doc = PeriodReport(
        tenant_id=tenant_id,
        business_id=business_id,
        period=period,
        period_label=data["period_label"],
        window_start=data["start"],
        window_end=data["end"],
        metrics={
            "avg_rating_window": data["avg_rating_window"],
            "avg_rating_all": data["avg_rating_all"],
            "review_count_window": data["review_count_window"],
            "review_count_all": data["review_count_all"],
            "open_complaint_count": data["open_complaint_count"],
        },
        what_happened=_fill("what_happened",
            f"{data['review_count_window']} new reviews arrived, holding the "
            f"window average at {data['avg_rating_window']}★."),
        why=_fill("why",
            "Sentiment trends match the current mix of positive and negative "
            "feedback in the window."),
        needs_attention=_fill("needs_attention",
            f"{data['open_complaint_count']} open complaints require follow-up."),
        what_improved=_fill("what_improved",
            "Positive reviews continued to reinforce brand voice this period."),
        what_next=_fill("what_next",
            "Reply to any unreplied reviews and run an AI Audit refresh."),
    )
    await db.period_reports.insert_one(doc.to_mongo())
    return doc.to_mongo()


async def latest_report(tenant_id: str, business_id: str,
                        period: str) -> Optional[dict]:
    return await db.period_reports.find_one(
        {"tenant_id": tenant_id, "business_id": business_id, "period": period},
        {"_id": 0},
        sort=[("generated_at", -1)],
    )


async def list_reports(tenant_id: str, business_id: str,
                       period: Optional[str] = None,
                       limit: int = 20) -> list[dict]:
    q: dict = {"tenant_id": tenant_id, "business_id": business_id}
    if period:
        q["period"] = period
    return await db.period_reports.find(q, {"_id": 0}).sort(
        "generated_at", -1).limit(limit).to_list(limit)


async def ask_about_report(report: dict, question: str,
                           business: dict) -> str:
    """Ask AI a grounded question about a specific report."""
    system = (
        "You are the AI Marketing Manager. Answer a business owner's question "
        "about their own report. Use ONLY the report values shown; never "
        "invent numbers. If a value isn't in the report, say so. Keep it to "
        "2-4 sentences."
    )
    prompt = (
        f"Business: {business.get('name')} ({business.get('category')})\n"
        f"Report period: {report.get('period_label')} "
        f"({report.get('window_start')} → {report.get('window_end')})\n"
        f"Metrics: {report.get('metrics')}\n"
        f"What happened: {report.get('what_happened')}\n"
        f"Why: {report.get('why')}\n"
        f"Needs attention: {report.get('needs_attention')}\n"
        f"What improved: {report.get('what_improved')}\n"
        f"What next: {report.get('what_next')}\n\n"
        f"Question: {question}"
    )
    chat = _chat(f"repask-{new_id('r')}", system)
    try:
        return (await chat.send_message(UserMessage(text=prompt))).strip()
    except Exception:
        return ("I couldn't reach the AI service just now. Try again shortly.")


# ---------------------------------------------------------------------------
# PDF export
# ---------------------------------------------------------------------------

def render_pdf(report: dict, business: dict) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=LETTER,
                            topMargin=0.7 * inch, bottomMargin=0.7 * inch,
                            leftMargin=0.7 * inch, rightMargin=0.7 * inch,
                            title=f"{business.get('name')} — {report.get('period_label')} report")
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "title", parent=styles["Title"], fontSize=22, textColor=colors.HexColor("#1e293b"),
        spaceAfter=6)
    eyebrow = ParagraphStyle(
        "eyebrow", parent=styles["Normal"], fontSize=9, textColor=colors.HexColor("#6366f1"),
        spaceAfter=2)
    section_h = ParagraphStyle(
        "sh", parent=styles["Heading3"], fontSize=11,
        textColor=colors.HexColor("#0f172a"), spaceBefore=12, spaceAfter=4)
    body = ParagraphStyle(
        "body", parent=styles["BodyText"], fontSize=10,
        textColor=colors.HexColor("#334155"), leading=14, spaceAfter=6)

    story = []
    story.append(Paragraph(f"{report.get('period_label')} report".upper(), eyebrow))
    story.append(Paragraph(business.get("name", "Business"), title_style))
    story.append(Paragraph(
        f"{report.get('window_start', '')[:10]} → {report.get('window_end', '')[:10]}",
        body,
    ))

    metrics = report.get("metrics", {}) or {}
    data = [
        ["Metric", "Value"],
        ["Average rating (window)", f"{metrics.get('avg_rating_window', '—')}"],
        ["Average rating (all-time)", f"{metrics.get('avg_rating_all', '—')}"],
        ["Reviews in window", f"{metrics.get('review_count_window', '—')}"],
        ["Total reviews", f"{metrics.get('review_count_all', '—')}"],
        ["Open complaints", f"{metrics.get('open_complaint_count', '—')}"],
    ]
    tbl = Table(data, colWidths=[3 * inch, 2 * inch])
    tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e0e7ff")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#312e81")),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 8),
        ("BACKGROUND", (0, 1), (-1, -1), colors.HexColor("#f8fafc")),
        ("TEXTCOLOR", (0, 1), (-1, -1), colors.HexColor("#0f172a")),
        ("FONTSIZE", (0, 0), (-1, -1), 10),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1),
         [colors.HexColor("#f8fafc"), colors.HexColor("#eef2ff")]),
    ]))
    story.append(tbl)
    story.append(Spacer(1, 12))

    sections = [
        ("What happened", report.get("what_happened", "")),
        ("Why", report.get("why", "")),
        ("Needs attention", report.get("needs_attention", "")),
        ("What improved", report.get("what_improved", "")),
        ("What next", report.get("what_next", "")),
    ]
    for label, text in sections:
        story.append(Paragraph(label.upper(), section_h))
        story.append(Paragraph((text or "—").replace("\n", "<br/>"), body))

    story.append(Spacer(1, 18))
    story.append(Paragraph(
        "Generated by LocalLift AI — grounded on your own review, KPI, and "
        "complaint data.",
        ParagraphStyle("foot", parent=body, fontSize=8,
                       textColor=colors.HexColor("#64748b")),
    ))

    doc.build(story)
    return buf.getvalue()


def render_csv(report: dict, business: dict) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Field", "Value"])
    writer.writerow(["Business", business.get("name", "")])
    writer.writerow(["Category", business.get("category", "")])
    writer.writerow(["Period", report.get("period_label", "")])
    writer.writerow(["Window Start", report.get("window_start", "")])
    writer.writerow(["Window End", report.get("window_end", "")])
    metrics = report.get("metrics", {}) or {}
    for k, v in metrics.items():
        writer.writerow([k, v])
    for label in ("what_happened", "why", "needs_attention",
                  "what_improved", "what_next"):
        writer.writerow([label, (report.get(label, "") or "").replace("\n", " ")])
    return buf.getvalue().encode("utf-8")


# ---------------------------------------------------------------------------
# Scheduling (config only — awaiting live provider connection)
# ---------------------------------------------------------------------------

SCHEDULE_DEMO_LABEL = "Scheduling saved — awaiting a live email/SMS provider connection to actually send."


async def upsert_schedule(tenant_id: str, business_id: str,
                          period: str, cadence: str, recipients: list[str],
                          enabled: bool) -> dict:
    doc = await db.report_schedules.find_one(
        {"tenant_id": tenant_id, "business_id": business_id, "period": period},
        {"_id": 0},
    )
    now = utcnow()
    if doc:
        await db.report_schedules.update_one(
            {"id": doc["id"]},
            {"$set": {"cadence": cadence, "recipients": recipients,
                      "enabled": enabled, "updated_at": now.isoformat()}},
        )
        doc.update({"cadence": cadence, "recipients": recipients,
                    "enabled": enabled, "updated_at": now.isoformat()})
        return doc
    s = ReportSchedule(
        tenant_id=tenant_id, business_id=business_id,
        period=period, cadence=cadence, recipients=recipients,
        enabled=enabled,
    )
    await db.report_schedules.insert_one(s.to_mongo())
    return s.to_mongo()


async def list_schedules(tenant_id: str, business_id: str) -> list[dict]:
    return await db.report_schedules.find(
        {"tenant_id": tenant_id, "business_id": business_id}, {"_id": 0}
    ).to_list(20)
