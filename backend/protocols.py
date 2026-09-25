"""Review Reply Protocol service.

Auto-generates a per-company protocol using AI (based on category + memory)
and applies it when drafting review replies.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Optional

from emergentintegrations.llm.chat import LlmChat, UserMessage

from db import ReviewProtocol, db, new_id, utcnow

EMERGENT_LLM_KEY = os.environ["EMERGENT_LLM_KEY"]
AI_PROVIDER = os.environ.get("AI_MODEL_PROVIDER", "openai")
AI_MODEL = os.environ.get("AI_MODEL_NAME", "gpt-5.4")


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


DEFAULT_PLAYBOOK = {
    "5": "Warm personalised thank-you referencing what the reviewer liked. Invite them back. Autopilot-eligible.",
    "4": "Thank them and acknowledge a specific point from the review. Offer a small next step. Autopilot-eligible.",
    "3": "Thank them, acknowledge the concern, apologise briefly, ask what could improve, share contact details for follow-up.",
    "2": "Apologise, invite direct contact, auto-create an internal complaint, alert manager.",
    "1": "Empathetic response draft, HIGH priority, human approval REQUIRED before publishing.",
}


async def generate_protocol_ai(business: dict, memory: dict) -> dict:
    """Generate a per-company review reply playbook using AI."""
    system = (
        "You author a Review Reply Protocol for a local business. Return ONLY "
        "JSON with keys: tone, reply_length ('short'|'medium'|'long'), "
        "escalation_rules (short string), per_rating_playbook (dict of '1'..'5' "
        "-> a one-sentence guide for how to reply to that star rating), and "
        "suggested_high_risk_keywords (array of ~4 category-specific keywords "
        "the human should approve — do NOT duplicate platform safety words like "
        "'lawsuit','malpractice','HIPAA','harassment' which are already enforced). "
        "Base everything on the business category and brand voice provided."
    )
    ctx = {
        "business": {"name": business["name"], "category": business.get("category")},
        "memory": {
            "brand_voice": memory.get("brand_voice"),
            "tone": memory.get("tone"),
            "review_response_style": memory.get("review_response_style"),
            "approved_claims": memory.get("approved_claims", []),
            "prohibited_claims": memory.get("prohibited_claims", []),
        },
    }
    chat = _chat(f"proto-{new_id('p')}", system)
    try:
        resp = await chat.send_message(UserMessage(text=json.dumps(ctx)))
        data = _extract_json(resp)
        if isinstance(data, dict):
            return {
                "tone": data.get("tone", memory.get("tone", "Warm & Professional")),
                "reply_length": data.get("reply_length", "medium"),
                "escalation_rules": data.get("escalation_rules",
                    "Escalate 1★ and any content mentioning legal/medical/injury/privacy/harassment to human approval."),
                "per_rating_playbook": data.get("per_rating_playbook", DEFAULT_PLAYBOOK),
                "user_high_risk_keywords": data.get("suggested_high_risk_keywords", []),
            }
    except Exception:
        pass
    # Deterministic fallback
    return {
        "tone": memory.get("tone", "Warm & Professional"),
        "reply_length": "medium",
        "escalation_rules": "Escalate 1★ and any content mentioning legal/medical/injury/privacy/harassment to human approval.",
        "per_rating_playbook": DEFAULT_PLAYBOOK,
        "user_high_risk_keywords": [],
    }


async def get_or_create_protocol(tenant_id: str, business_id: str) -> dict:
    existing = await db.review_protocols.find_one({"business_id": business_id}, {"_id": 0})
    if existing:
        return existing
    business = await db.businesses.find_one({"tenant_id": tenant_id, "id": business_id}, {"_id": 0})
    memory = await db.ai_memories.find_one({"business_id": business_id}, {"_id": 0}) or {}
    ai_data = await generate_protocol_ai(business, memory)
    proto = ReviewProtocol(
        tenant_id=tenant_id, business_id=business_id,
        tone=ai_data["tone"],
        reply_length=ai_data["reply_length"],
        contact_phone=(memory.get("phone_numbers") or [None])[0],
        escalation_rules=ai_data["escalation_rules"],
        per_rating_playbook=ai_data["per_rating_playbook"],
        user_high_risk_keywords=ai_data["user_high_risk_keywords"],
    )
    doc = proto.to_mongo()
    await db.review_protocols.insert_one(doc)
    doc.pop("_id", None)
    return doc


def protocol_high_risk_hit(text: str, protocol: dict) -> Optional[str]:
    """Return the first user-defined high-risk keyword the text contains, or None."""
    if not protocol:
        return None
    words = protocol.get("user_high_risk_keywords", []) or []
    low = (text or "").lower()
    for w in words:
        if w and w.lower() in low:
            return w
    return None


def protocol_prohibited_hit(text: str, protocol: dict) -> Optional[str]:
    if not protocol:
        return None
    words = protocol.get("user_prohibited_words", []) or []
    low = (text or "").lower()
    for w in words:
        if w and w.lower() in low:
            return w
    return None
