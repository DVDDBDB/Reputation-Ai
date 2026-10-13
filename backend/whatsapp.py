"""Phase 6 — WhatsApp Business integration + AI Inbox.

Honesty contract:
- SIMULATION MODE until real Meta Cloud API credentials are verified.
- Access token stored server-side only, encrypted at rest, NEVER returned raw.
- `verify_connection` performs a real GET against graph.facebook.com — connection
  flips to `connected/live` only on a real 200 from Meta.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import httpx
from cryptography.fernet import Fernet
from llm_client import LlmChat, UserMessage

from db import Approval, AuditLog, db, iso, new_id, utcnow
from ai_service import audit, RISK_KEYWORDS, contains_prohibited, detect_risk

logger = logging.getLogger("locallift.whatsapp")


META_GRAPH_BASE = "https://graph.facebook.com/v22.0"

# ---------------------------------------------------------------------------
# Encryption (Fernet) — deterministic key derived from server secret so the
# same env can decrypt tokens across restarts without extra config.
# ---------------------------------------------------------------------------

def _fernet_key() -> bytes:
    seed = (os.environ.get("WHATSAPP_ENC_SECRET")
            or os.environ.get("EMERGENT_LLM_KEY")
            or os.environ["LLM_API_KEY"])
    digest = hashlib.sha256(seed.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


_fernet = Fernet(_fernet_key())


def encrypt_token(plaintext: str) -> str:
    return _fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_token(ciphertext: str) -> str:
    return _fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")


def mask_token(plaintext: str) -> str:
    if not plaintext:
        return ""
    if len(plaintext) <= 4:
        return "•" * len(plaintext)
    return "•" * 8 + plaintext[-4:]


# ---------------------------------------------------------------------------
# Intent types and autonomy defaults
# ---------------------------------------------------------------------------

INTENT_TYPES = [
    "faq_hours",
    "faq_location",
    "faq_service",
    "faq_price",
    "appointment_request",
    "complaint",
    "sales_enquiry",
    "human_handover_request",
    "medical_advice_seeking",
    "spam",
    "general",
]

DEFAULT_AUTONOMY = {
    "faq_hours": "AUTOPILOT",
    "faq_location": "AUTOPILOT",
    "faq_service": "AUTOPILOT",
    "faq_price": "APPROVAL",  # price sensitive
    "appointment_request": "APPROVAL",
    "complaint": "APPROVAL",
    "sales_enquiry": "APPROVAL",
    "human_handover_request": "ESCALATE",
    "medical_advice_seeking": "ESCALATE",
    "spam": "AUTOPILOT",   # AI ignores/no-reply
    "general": "SUGGEST",
}

MODE_LABELS = {
    "SUGGEST": "Draft silently, don't send",
    "APPROVAL": "Draft and wait for human approval",
    "AUTOPILOT": "Reply automatically",
    "ESCALATE": "Stop AI, hand to staff",
}

# Multilingual human-handover phrase list (English / Hindi / Gujarati)
HANDOVER_PHRASES = [
    "talk to person", "talk to a person", "talk to human", "talk to someone",
    "human agent", "real person", "speak to staff", "speak to a person",
    "customer support", "customer care", "call me", "call back",
    "manager", "complaint", "escalate", "refund",
    # Hindi (romanised + devanagari)
    "insaan se baat", "manav se baat", "customer care", "shikayat",
    "मुझसे बात", "इंसान से बात", "मानव से बात", "स्टाफ से बात",
    "मुझे कॉल", "मुझे फोन", "शिकायत", "मैनेजर", "रिफंड",
    # Gujarati
    "માણસ સાથે", "સ્ટાફ સાથે", "ગ્રાહક સેવા", "મને કૉલ", "ફરિયાદ", "મેનેજર", "રિફંડ",
]

# Medical-advice-seeking phrases (healthcare-only escalation)
MEDICAL_ADVICE_MARKERS = [
    "what should i take", "what medicine", "prescribe", "prescription",
    "diagnose", "diagnosis", "is it serious", "should i see a doctor",
    "emergency", "bleeding", "severe pain", "unbearable pain",
    "मुझे क्या दवा", "क्या लेना चाहिए", "इलाज", "गंभीर दर्द", "खून",
    "શું દવા", "શું લેવું", "ગંભીર દુખાવો", "લોહી",
]


def _has_marker(text: str, markers: list[str]) -> Optional[str]:
    lower = (text or "").lower()
    for m in markers:
        if m.lower() in lower:
            return m
    return None


# ---------------------------------------------------------------------------
# Language detection (fast heuristic — LLM does deeper classification)
# ---------------------------------------------------------------------------

def _detect_language_fast(text: str) -> str:
    if not text:
        return "en"
    # Gujarati unicode block
    if re.search(r"[\u0A80-\u0AFF]", text):
        return "gu"
    # Devanagari (Hindi)
    if re.search(r"[\u0900-\u097F]", text):
        return "hi"
    lower = text.lower()
    # Romanised Hindi/Gujarati hints (simple word list)
    hi_hints = ("kya", "kaise", "kyun", "kaisa", "meri", "mujhe", "aap", "hai",
                "nahin", "chahiye", "bill", "shikayat")
    if sum(1 for h in hi_hints if h in lower.split()) >= 2:
        return "hi"
    return "en"


# ---------------------------------------------------------------------------
# LLM helpers
# ---------------------------------------------------------------------------

def _chat(session_id: str, system_message: str) -> LlmChat:
    return LlmChat(session_id=session_id,
                   system_message=system_message)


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
# Message analysis (intent / language / sentiment / urgency)
# ---------------------------------------------------------------------------

async def analyse_message(text: str, business_category: str) -> dict:
    """Return {intent, language, sentiment, urgency, is_complaint, is_sales,
    is_appointment, is_handover, is_medical_advice}."""
    fast_lang = _detect_language_fast(text)
    fast_handover = bool(_has_marker(text, HANDOVER_PHRASES))
    fast_medical = bool(_has_marker(text, MEDICAL_ADVICE_MARKERS))

    system = (
        "You classify incoming customer WhatsApp messages for a local business. "
        "Return ONLY compact JSON with keys: intent (one of: faq_hours, faq_location, "
        "faq_service, faq_price, appointment_request, complaint, sales_enquiry, "
        "human_handover_request, medical_advice_seeking, spam, general), "
        "language (en|hi|gu|other), sentiment (positive|neutral|negative), "
        "urgency (low|medium|high), is_complaint (bool), is_sales (bool), "
        "is_appointment (bool), is_handover (bool), is_medical_advice (bool)."
    )
    chat = _chat(f"wa-classify-{new_id('c')}", system)
    prompt = (f"Business category: {business_category}\n"
              f"Message: {text}\n\nReturn ONLY the JSON.")
    parsed: dict = {}
    try:
        resp = await chat.send_message(UserMessage(text=prompt))
        parsed = _extract_json(resp) or {}
    except Exception as e:
        logger.warning("classify failed: %s", e)

    intent = parsed.get("intent") or "general"
    if intent not in INTENT_TYPES:
        intent = "general"

    result = {
        "intent": intent,
        "language": parsed.get("language") or fast_lang,
        "sentiment": parsed.get("sentiment") or "neutral",
        "urgency": parsed.get("urgency") or "low",
        "is_complaint": bool(parsed.get("is_complaint")) or intent == "complaint",
        "is_sales": bool(parsed.get("is_sales")) or intent == "sales_enquiry",
        "is_appointment": bool(parsed.get("is_appointment")) or intent == "appointment_request",
        "is_handover": bool(parsed.get("is_handover")) or fast_handover
                       or intent == "human_handover_request",
        "is_medical_advice": bool(parsed.get("is_medical_advice")) or fast_medical
                             or intent == "medical_advice_seeking",
    }
    if result["is_handover"]:
        result["intent"] = "human_handover_request"
    if result["is_medical_advice"]:
        # Only relevant when the business is healthcare-category; otherwise keep intent.
        if "health" in business_category.lower() or "dent" in business_category.lower() \
                or "medic" in business_category.lower() or "clinic" in business_category.lower():
            result["intent"] = "medical_advice_seeking"
    return result


# ---------------------------------------------------------------------------
# Reply generation — grounded in business memory + profile
# ---------------------------------------------------------------------------

async def generate_reply(
    thread_id: str, incoming_text: str, business: dict, memory: dict,
    profile: dict, locations: list[dict], history: list[dict], language: str,
    is_healthcare: bool,
) -> str:
    """Ground reply strictly in company data. Reply in the customer's language."""
    hours = memory.get("business_hours") or profile.get("hours") or ""
    address = profile.get("address") or ""
    if locations:
        loc_lines = [f"{l['name']}: {l['address']} ({l['phone']})" for l in locations]
        addr_block = "; ".join(loc_lines)
    else:
        addr_block = address
    approved = ", ".join(memory.get("approved_claims", []) or []) or "(none)"
    prohibited = ", ".join(memory.get("prohibited_claims", []) or []) or "(none)"
    phones = ", ".join(memory.get("phone_numbers", []) or []) or "(none)"
    services = ", ".join(memory.get("services", []) or []) or "(not listed)"
    tone = memory.get("tone", "Warm & Professional")

    hc_rules = ""
    if is_healthcare:
        hc_rules = (
            "\n\nHEALTHCARE SAFETY (HARD RULES — non-negotiable):\n"
            "- NEVER diagnose, prescribe medication, or give clinical advice.\n"
            "- For any symptom / pain / medicine question, respond with a safe "
            "escalation message: recommend the customer call the clinic directly "
            "or, if urgent/emergency, call local emergency services.\n"
            "- NEVER reveal any other patient's information or internal notes.\n"
            "- NEVER admit fault or discuss specific treatments."
        )

    lang_hint = {
        "en": "Reply in English.",
        "hi": "जवाब हिंदी में दें (Reply in Hindi, using Devanagari script).",
        "gu": "જવાબ ગુજરાતીમાં આપો (Reply in Gujarati script).",
    }.get(language, "Reply in the same language as the customer.")

    history_lines = []
    for m in history[-8:]:
        who = "Customer" if m.get("direction") == "in" else "You"
        history_lines.append(f"{who}: {m.get('text', '')[:220]}")
    history_block = "\n".join(history_lines) or "(no prior messages)"

    system = (
        f"You are the AI WhatsApp assistant for {business['name']} ({business['category']}). "
        f"Tone: {tone}. {lang_hint}\n"
        "GROUNDING RULES:\n"
        "- Use ONLY the facts provided below. If a fact is not listed, say so honestly "
        "(e.g. 'let me have our team confirm and get back to you'). NEVER invent "
        "prices, promotions, staff names, or availability.\n"
        "- Keep replies concise (1-3 short sentences for FAQ, up to 5 for complaints).\n"
        "- Use 'we' as the business voice. Be warm and specific.\n"
        f"- NEVER use any wording from the prohibited claims list.{hc_rules}\n\n"
        f"BUSINESS FACTS:\n"
        f"Locations: {addr_block or '(not listed)'}\n"
        f"Business hours: {hours or '(not listed)'}\n"
        f"Services offered: {services}\n"
        f"Contact phone(s): {phones}\n"
        f"Approved claims (may use): {approved}\n"
        f"Prohibited claims (never use): {prohibited}\n\n"
        f"CONVERSATION SO FAR:\n{history_block}\n"
    )
    chat = _chat(f"wa-reply-{thread_id}", system)
    try:
        resp = await chat.send_message(
            UserMessage(text=f"Latest customer message: {incoming_text}\n\nWrite the reply now."))
        text = (resp or "").strip().strip('"').strip()
        if text:
            return text
    except Exception as e:
        logger.warning("reply generation failed: %s", e)

    # Deterministic honest fallback
    fallback = {
        "en": ("Thanks for reaching out. Let me have our team confirm this and get back "
               "to you shortly."),
        "hi": "संदेश के लिए धन्यवाद। हमारी टीम जल्द ही आपसे संपर्क करेगी।",
        "gu": "સંદેશ માટે આભાર. અમારી ટીમ ટૂંક સમયમાં તમારો સંપર્ક કરશે.",
    }
    return fallback.get(language, fallback["en"])


# ---------------------------------------------------------------------------
# Connection storage — encrypted at rest, masked on retrieval
# ---------------------------------------------------------------------------

async def get_connection_public(tenant_id: str, business_id: str) -> dict:
    """Return a redacted connection status suitable for the frontend."""
    doc = await db.wa_connections.find_one(
        {"tenant_id": tenant_id, "business_id": business_id}, {"_id": 0})
    if not doc:
        return {
            "status": "not_connected",
            "mode": "simulation",
            "phone_number_id": None,
            "business_account_id": None,
            "access_token_masked": None,
            "display_number": None,
            "verify_token": None,
            "webhook_url_hint": None,
            "meta_display_phone_number": None,
            "meta_quality_rating": None,
            "verified_at": None,
            "verification_error": None,
            "honesty_label": "Simulation — connect WhatsApp Business API to go live",
        }
    return {
        "status": doc.get("status", "not_connected"),
        "mode": doc.get("mode", "simulation"),
        "phone_number_id": doc.get("phone_number_id"),
        "business_account_id": doc.get("business_account_id"),
        "access_token_masked": doc.get("access_token_last4") and ("••••••••" + doc["access_token_last4"]),
        "display_number": doc.get("display_number"),
        "verify_token": doc.get("verify_token"),
        "webhook_url_hint": doc.get("webhook_url_hint"),
        "meta_display_phone_number": doc.get("meta_display_phone_number"),
        "meta_quality_rating": doc.get("meta_quality_rating"),
        "verified_at": doc.get("verified_at"),
        "verification_error": doc.get("verification_error"),
        "app_secret_set": bool(doc.get("app_secret_encrypted") or os.environ.get("META_APP_SECRET")),
        "honesty_label": (
            "Live — WhatsApp Business API connected"
            if doc.get("status") == "connected"
            else "Simulation — connect WhatsApp Business API to go live"
        ),
    }


async def save_credentials(
    tenant_id: str, business_id: str, phone_number_id: str,
    business_account_id: str, access_token: str, display_number: Optional[str],
    webhook_url_hint: Optional[str] = None, app_secret: Optional[str] = None,
) -> dict:
    """Store credentials encrypted. Status stays not_connected until verify."""
    now = utcnow()
    last4 = access_token[-4:] if access_token else ""
    existing = await db.wa_connections.find_one(
        {"tenant_id": tenant_id, "business_id": business_id}, {"_id": 0})
    verify_token = (existing or {}).get("verify_token") or secrets.token_urlsafe(24)
    doc = {
        "tenant_id": tenant_id,
        "business_id": business_id,
        "phone_number_id": phone_number_id,
        "business_account_id": business_account_id,
        "access_token_encrypted": encrypt_token(access_token),
        "access_token_last4": last4,
        "display_number": display_number,
        "verify_token": verify_token,
        "webhook_url_hint": webhook_url_hint,
        "status": "not_connected",
        "mode": "simulation",
        "verification_error": None,
        "verified_at": None,
        "meta_display_phone_number": None,
        "meta_quality_rating": None,
        "updated_at": now.isoformat(),
    }
    if app_secret:
        doc["app_secret_encrypted"] = encrypt_token(app_secret)
    await db.wa_connections.update_one(
        {"tenant_id": tenant_id, "business_id": business_id},
        {"$set": doc, "$setOnInsert": {"id": new_id("wac"),
                                        "created_at": now.isoformat()}},
        upsert=True,
    )
    return await get_connection_public(tenant_id, business_id)


async def webhook_secret(business_id: str) -> Optional[str]:
    """Meta app secret used to verify X-Hub-Signature-256 for this business."""
    doc = await db.wa_connections.find_one({"business_id": business_id}, {"_id": 0})
    if not doc or not doc.get("app_secret_encrypted"):
        return None
    try:
        return decrypt_token(doc["app_secret_encrypted"])
    except Exception:
        return None


async def _load_token(tenant_id: str, business_id: str) -> Optional[str]:
    doc = await db.wa_connections.find_one(
        {"tenant_id": tenant_id, "business_id": business_id}, {"_id": 0})
    if not doc or not doc.get("access_token_encrypted"):
        return None
    try:
        return decrypt_token(doc["access_token_encrypted"])
    except Exception as e:
        logger.warning("token decrypt failed: %s", e)
        return None


async def verify_connection(tenant_id: str, business_id: str) -> dict:
    """REAL Meta Graph API call. Flip to connected/live only on 200."""
    doc = await db.wa_connections.find_one(
        {"tenant_id": tenant_id, "business_id": business_id}, {"_id": 0})
    if not doc:
        return {"ok": False, "status": "not_connected",
                "error": "No credentials saved yet."}
    token = await _load_token(tenant_id, business_id)
    if not token or not doc.get("phone_number_id"):
        return {"ok": False, "status": "not_connected",
                "error": "Missing phone_number_id or access token."}

    url = f"{META_GRAPH_BASE}/{doc['phone_number_id']}"
    try:
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.get(url, params={"access_token": token,
                                          "fields": "display_phone_number,verified_name,quality_rating,code_verification_status"})
        status_code = r.status_code
        body = None
        try:
            body = r.json()
        except Exception:
            body = {"raw": (r.text or "")[:400]}
    except httpx.RequestError as e:
        error_msg = f"Network error reaching Meta Graph API: {e}"
        await db.wa_connections.update_one(
            {"tenant_id": tenant_id, "business_id": business_id},
            {"$set": {"status": "error", "mode": "simulation",
                      "verification_error": error_msg,
                      "updated_at": utcnow().isoformat()}},
        )
        return {"ok": False, "status": "error", "error": error_msg,
                "http_status": None}

    now = utcnow()
    if status_code == 200 and isinstance(body, dict) and body.get("id"):
        await db.wa_connections.update_one(
            {"tenant_id": tenant_id, "business_id": business_id},
            {"$set": {"status": "connected", "mode": "live",
                      "verified_at": now.isoformat(),
                      "verification_error": None,
                      "meta_display_phone_number": body.get("display_phone_number"),
                      "meta_quality_rating": body.get("quality_rating"),
                      "updated_at": now.isoformat()}},
        )
        return {"ok": True, "status": "connected", "http_status": 200,
                "meta_payload": {
                    "id": body.get("id"),
                    "display_phone_number": body.get("display_phone_number"),
                    "verified_name": body.get("verified_name"),
                    "quality_rating": body.get("quality_rating"),
                }}

    # Not connected — honest error
    err = "Meta rejected the credentials."
    if isinstance(body, dict) and body.get("error"):
        e = body["error"]
        err = f"{e.get('type', 'error')}: {e.get('message', err)} (code {e.get('code')})"
    elif isinstance(body, dict) and body.get("raw"):
        err = f"HTTP {status_code}: {body['raw'][:200]}"
    else:
        err = f"HTTP {status_code}"
    await db.wa_connections.update_one(
        {"tenant_id": tenant_id, "business_id": business_id},
        {"$set": {"status": "error", "mode": "simulation",
                  "verification_error": err,
                  "updated_at": now.isoformat()}},
    )
    return {"ok": False, "status": "error", "http_status": status_code,
            "error": err, "meta_body": body}


async def disconnect(tenant_id: str, business_id: str) -> dict:
    await db.wa_connections.update_one(
        {"tenant_id": tenant_id, "business_id": business_id},
        {"$set": {"status": "not_connected", "mode": "simulation",
                  "access_token_encrypted": "", "access_token_last4": "",
                  "app_secret_encrypted": "",
                  "verified_at": None, "verification_error": None,
                  "meta_display_phone_number": None, "meta_quality_rating": None,
                  "updated_at": utcnow().isoformat()}},
    )
    return await get_connection_public(tenant_id, business_id)


# ---------------------------------------------------------------------------
# Autonomy per intent type
# ---------------------------------------------------------------------------

async def get_autonomy(tenant_id: str, business_id: str) -> dict:
    doc = await db.wa_autonomy.find_one(
        {"tenant_id": tenant_id, "business_id": business_id}, {"_id": 0})
    if not doc:
        doc = {"id": new_id("waa"), "tenant_id": tenant_id,
               "business_id": business_id, "rules": dict(DEFAULT_AUTONOMY),
               "updated_at": utcnow().isoformat()}
        await db.wa_autonomy.insert_one(doc)
        doc = {**doc}
        doc.pop("_id", None)
    # Merge defaults for any missing intent
    merged = dict(DEFAULT_AUTONOMY)
    merged.update(doc.get("rules") or {})
    doc["rules"] = merged
    doc["intent_types"] = INTENT_TYPES
    doc["mode_labels"] = MODE_LABELS
    return doc


async def update_autonomy(tenant_id: str, business_id: str, updates: dict) -> dict:
    allowed_modes = {"SUGGEST", "APPROVAL", "AUTOPILOT", "ESCALATE"}
    current = await get_autonomy(tenant_id, business_id)
    rules = dict(current.get("rules") or {})
    for k, v in (updates or {}).items():
        if k in INTENT_TYPES and v in allowed_modes:
            rules[k] = v
    await db.wa_autonomy.update_one(
        {"tenant_id": tenant_id, "business_id": business_id},
        {"$set": {"rules": rules, "updated_at": utcnow().isoformat()}},
        upsert=True,
    )
    return await get_autonomy(tenant_id, business_id)


# ---------------------------------------------------------------------------
# Threads + Messages
# ---------------------------------------------------------------------------

async def _ensure_thread(tenant_id: str, business_id: str, customer_phone: str,
                          customer_name: Optional[str] = None,
                          is_simulated: bool = True) -> dict:
    existing = await db.wa_threads.find_one(
        {"tenant_id": tenant_id, "business_id": business_id,
         "customer_phone": customer_phone}, {"_id": 0})
    if existing:
        return existing
    now = utcnow()
    doc = {
        "id": new_id("wat"),
        "tenant_id": tenant_id,
        "business_id": business_id,
        "customer_phone": customer_phone,
        "customer_name": customer_name or customer_phone,
        "status": "ai_handling",
        "last_intent": None,
        "last_language": "en",
        "last_message_at": now.isoformat(),
        "last_preview": "",
        "unread_count": 0,
        "is_simulated": is_simulated,
        "assigned_to": None,
        "created_at": now.isoformat(),
        "updated_at": now.isoformat(),
    }
    await db.wa_threads.insert_one(doc)
    doc.pop("_id", None)
    return doc


async def _insert_message(thread: dict, *, direction: str, author: str,
                           text: str, author_name: Optional[str] = None,
                           analysis: Optional[dict] = None,
                           autonomy_action: Optional[str] = None,
                           approval_id: Optional[str] = None,
                           delivered: bool = False,
                           delivery_note: Optional[str] = None,
                           is_simulated: bool = True) -> dict:
    now = utcnow()
    msg = {
        "id": new_id("wam"),
        "tenant_id": thread["tenant_id"],
        "business_id": thread["business_id"],
        "thread_id": thread["id"],
        "direction": direction,
        "author": author,
        "author_name": author_name,
        "text": text,
        "language": (analysis or {}).get("language"),
        "intent": (analysis or {}).get("intent"),
        "sentiment": (analysis or {}).get("sentiment"),
        "urgency": (analysis or {}).get("urgency"),
        "is_handover_request": bool((analysis or {}).get("is_handover")),
        "is_medical_advice": bool((analysis or {}).get("is_medical_advice")),
        "autonomy_action": autonomy_action,
        "approval_id": approval_id,
        "delivered": delivered,
        "delivery_note": delivery_note,
        "is_simulated": is_simulated,
        "created_at": now.isoformat(),
    }
    await db.wa_messages.insert_one(msg)
    msg.pop("_id", None)
    # Update thread preview + lang + intent
    updates = {
        "last_message_at": now.isoformat(),
        "last_preview": text[:120],
        "updated_at": now.isoformat(),
    }
    if analysis:
        if analysis.get("language"): updates["last_language"] = analysis["language"]
        if analysis.get("intent"): updates["last_intent"] = analysis["intent"]
    await db.wa_threads.update_one({"id": thread["id"]}, {"$set": updates})
    return msg


async def list_threads(tenant_id: str, business_id: str,
                        status: Optional[str] = None,
                        limit: int = 100) -> list[dict]:
    q: dict = {"tenant_id": tenant_id, "business_id": business_id}
    if status:
        q["status"] = status
    cursor = db.wa_threads.find(q, {"_id": 0}).sort("last_message_at", -1).limit(limit)
    return await cursor.to_list(length=limit)


async def get_thread(tenant_id: str, business_id: str, thread_id: str) -> dict:
    thread = await db.wa_threads.find_one(
        {"tenant_id": tenant_id, "business_id": business_id, "id": thread_id},
        {"_id": 0})
    if not thread:
        return None
    msgs = await db.wa_messages.find(
        {"tenant_id": tenant_id, "business_id": business_id, "thread_id": thread_id},
        {"_id": 0}).sort("created_at", 1).to_list(500)
    thread["messages"] = msgs
    return thread


# ---------------------------------------------------------------------------
# Rules — natural-language parsing + application
# ---------------------------------------------------------------------------

async def parse_rule_nl(natural_language: str, business: dict) -> dict:
    """Parse an NL rule into structured form via LLM."""
    system = (
        "You convert a shop owner's natural-language WhatsApp automation rule into "
        "structured JSON. Return ONLY JSON with keys: title (short label), trigger "
        "{kind: one of 'intent'|'keyword'|'sentiment'|'after_hours'|'delay_no_reply', "
        "value}, action {kind: one of 'autopilot_reply'|'notify_manager'|"
        "'transfer_human'|'ai_answer_using_kb'|'require_approval'|'ignore', params}, "
        "notify (optional string), confidence (0..1). Prefer the intent kinds: "
        f"{', '.join(INTENT_TYPES)}. Example inputs: 'If someone asks for our "
        "address, reply automatically' -> {intent:'faq_location', action:'autopilot_reply'}. "
        "'If a customer asks for a human, transfer immediately' -> "
        "{intent:'human_handover_request', action:'transfer_human'}."
    )
    chat = _chat(f"wa-rule-{new_id('r')}", system)
    try:
        resp = await chat.send_message(UserMessage(text=natural_language))
        data = _extract_json(resp)
        if isinstance(data, dict) and data.get("action"):
            data["natural_language"] = natural_language
            return data
    except Exception as e:
        logger.warning("rule parse failed: %s", e)
    # Deterministic keyword fallback
    lower = natural_language.lower()
    if "address" in lower or "location" in lower or "where" in lower:
        return {"natural_language": natural_language, "title": "Auto-answer location",
                "trigger": {"kind": "intent", "value": "faq_location"},
                "action": {"kind": "autopilot_reply", "params": {}},
                "confidence": 0.8}
    if "human" in lower or "person" in lower or "transfer" in lower:
        return {"natural_language": natural_language, "title": "Transfer to human",
                "trigger": {"kind": "intent", "value": "human_handover_request"},
                "action": {"kind": "transfer_human", "params": {}},
                "confidence": 0.8}
    if "complaint" in lower or "refund" in lower:
        return {"natural_language": natural_language, "title": "Notify on complaint",
                "trigger": {"kind": "intent", "value": "complaint"},
                "action": {"kind": "notify_manager", "params": {}},
                "confidence": 0.8}
    if "after" in lower and ("hour" in lower or "working" in lower):
        return {"natural_language": natural_language, "title": "After-hours AI",
                "trigger": {"kind": "after_hours", "value": True},
                "action": {"kind": "ai_answer_using_kb", "params": {}},
                "confidence": 0.7}
    return {"natural_language": natural_language, "title": "Custom rule",
            "trigger": {"kind": "intent", "value": "general"},
            "action": {"kind": "require_approval", "params": {}},
            "confidence": 0.3}


async def list_rules(tenant_id: str, business_id: str) -> list[dict]:
    return await db.wa_rules.find(
        {"tenant_id": tenant_id, "business_id": business_id}, {"_id": 0}
    ).sort("created_at", -1).to_list(200)


async def save_rule(tenant_id: str, business_id: str, parsed: dict,
                     enabled: bool = True) -> dict:
    now = utcnow()
    doc = {
        "id": new_id("war"),
        "tenant_id": tenant_id,
        "business_id": business_id,
        "natural_language": parsed.get("natural_language", ""),
        "title": parsed.get("title", "Custom rule"),
        "trigger": parsed.get("trigger") or {},
        "action": parsed.get("action") or {},
        "confidence": parsed.get("confidence", 0.5),
        "enabled": enabled,
        "created_at": now.isoformat(),
    }
    await db.wa_rules.insert_one(doc)
    doc.pop("_id", None)
    return doc


def _rule_matches(rule: dict, analysis: dict, incoming_text: str) -> bool:
    trg = rule.get("trigger") or {}
    kind = trg.get("kind")
    val = trg.get("value")
    if not rule.get("enabled", True):
        return False
    if kind == "intent":
        return analysis.get("intent") == val
    if kind == "keyword" and isinstance(val, str):
        return val.lower() in (incoming_text or "").lower()
    if kind == "sentiment":
        return analysis.get("sentiment") == val
    return False


# ---------------------------------------------------------------------------
# Main pipeline — process one incoming customer message
# ---------------------------------------------------------------------------

async def process_incoming_message(
    tenant_id: str, business_id: str, customer_phone: str,
    text: str, customer_name: Optional[str] = None,
    is_simulated: bool = True,
) -> dict:
    """Full AI pipeline: classify → guardrails → rules → autonomy → reply."""
    business = await db.businesses.find_one(
        {"tenant_id": tenant_id, "id": business_id}, {"_id": 0})
    if not business:
        return {"error": "business_not_found"}
    memory = await db.ai_memories.find_one({"business_id": business_id}, {"_id": 0}) or {}
    profile = await db.business_profiles.find_one({"business_id": business_id}, {"_id": 0}) or {}
    locations = await db.locations.find(
        {"business_id": business_id}, {"_id": 0}).to_list(20)

    is_healthcare = (
        "health" in (business.get("category", "").lower())
        or "dent" in (business.get("category", "").lower())
        or "medic" in (business.get("category", "").lower())
        or "clinic" in (business.get("category", "").lower())
    )

    thread = await _ensure_thread(tenant_id, business_id, customer_phone,
                                    customer_name, is_simulated=is_simulated)

    # Classify the incoming message
    analysis = await analyse_message(text, business.get("category", ""))

    # Store customer message
    in_msg = await _insert_message(
        thread, direction="in", author="customer",
        author_name=customer_name or thread.get("customer_name"),
        text=text, analysis=analysis, is_simulated=is_simulated,
    )

    # HUMAN HANDOVER — stop AI, mark thread
    if analysis.get("is_handover"):
        await db.wa_threads.update_one(
            {"id": thread["id"]},
            {"$set": {"status": "waiting_for_staff",
                      "updated_at": utcnow().isoformat()}},
        )
        system_msg = await _insert_message(
            thread, direction="out", author="system",
            text=("AI has stopped auto-replying — this conversation is now waiting for "
                  "a team member to respond."),
            autonomy_action="ESCALATE", is_simulated=is_simulated,
        )
        await audit(tenant_id, "whatsapp.handover", actor_kind="ai",
                    business_id=business_id,
                    metadata={"thread_id": thread["id"], "phone": customer_phone})
        return {"incoming": in_msg, "action": "escalate_handover",
                "system_message": system_msg, "thread_id": thread["id"]}

    # If thread is already in human-only status, only store and skip AI
    if thread.get("status") in ("waiting_for_staff", "human_handling"):
        return {"incoming": in_msg, "action": "queued_for_staff",
                "thread_id": thread["id"]}

    # HEALTHCARE — medical advice seeking gets safe escalation, never diagnoses
    if is_healthcare and analysis.get("is_medical_advice"):
        safe_msg_by_lang = {
            "en": ("We're not able to diagnose or advise on symptoms over WhatsApp. If "
                   "this is urgent, please call emergency services. Otherwise, please "
                   "call our clinic directly and we'll book you in as soon as possible."),
            "hi": ("हम व्हाट्सएप पर लक्षणों का निदान या सलाह नहीं दे सकते। यदि यह आपातकालीन है, "
                   "कृपया आपातकालीन सेवाओं को कॉल करें। अन्यथा, कृपया हमारे क्लिनिक को कॉल करें।"),
            "gu": ("અમે વોટ્સએપ પર લક્ષણોનું નિદાન કરી શકતા નથી. જો આ કટોકટી હોય તો કૃપા કરીને ઈમરજન્સી "
                   "સેવાઓને કૉલ કરો, અન્યથા અમારી ક્લિનિકને કૉલ કરો."),
        }
        lang = analysis.get("language") or "en"
        # Prepend clinic phone if we have one
        phones = memory.get("phone_numbers") or []
        phone_line = ""
        if phones:
            phone_line = f" Our clinic: {phones[0]}."
        reply_text = safe_msg_by_lang.get(lang, safe_msg_by_lang["en"]) + phone_line
        # Also flip thread to waiting_for_staff so a human follows up
        await db.wa_threads.update_one(
            {"id": thread["id"]},
            {"$set": {"status": "waiting_for_staff",
                      "updated_at": utcnow().isoformat()}},
        )
        out_msg = await _insert_message(
            thread, direction="out", author="ai", text=reply_text,
            analysis=analysis, autonomy_action="ESCALATE",
            is_simulated=is_simulated,
            delivery_note=("Simulation — not sent to Meta"
                            if is_simulated else "Sent via Meta Graph API"),
        )
        await audit(tenant_id, "whatsapp.medical_safety_escalation",
                    actor_kind="ai", business_id=business_id,
                    metadata={"thread_id": thread["id"]})
        return {"incoming": in_msg, "reply": out_msg, "action": "medical_safe_escalate",
                "thread_id": thread["id"]}

    # SPAM — silently drop (no reply), keep thread in ai_handling but do not send
    if analysis.get("intent") == "spam":
        await audit(tenant_id, "whatsapp.spam_ignored", actor_kind="ai",
                    business_id=business_id,
                    metadata={"thread_id": thread["id"]})
        return {"incoming": in_msg, "action": "spam_ignored",
                "thread_id": thread["id"]}

    # Load history for context
    history = await db.wa_messages.find(
        {"thread_id": thread["id"]}, {"_id": 0}
    ).sort("created_at", 1).to_list(30)

    # Draft the reply
    reply_text = await generate_reply(
        thread["id"], text, business, memory, profile, locations,
        history, analysis.get("language") or "en", is_healthcare,
    )

    # Apply active rules — first match wins for action override
    rules = await list_rules(tenant_id, business_id)
    rule_hit = None
    for r in rules:
        if _rule_matches(r, analysis, text):
            rule_hit = r
            break

    # Determine autonomy mode for this intent
    aut = await get_autonomy(tenant_id, business_id)
    intent_mode = (aut.get("rules") or {}).get(analysis["intent"], "APPROVAL")

    # Rule can override the mode
    if rule_hit:
        act = (rule_hit.get("action") or {}).get("kind")
        if act == "autopilot_reply":
            intent_mode = "AUTOPILOT"
        elif act == "require_approval":
            intent_mode = "APPROVAL"
        elif act == "transfer_human":
            intent_mode = "ESCALATE"
        elif act == "notify_manager":
            intent_mode = "APPROVAL"  # sit in approvals as notification path
        elif act == "ignore":
            return {"incoming": in_msg, "action": "rule_ignored",
                    "rule": rule_hit, "thread_id": thread["id"]}

    # Safety override: risky topics or banned claims are never sent automatically.
    safety_reason = None
    if intent_mode == "AUTOPILOT":
        risky, reasons = detect_risk(text)
        banned = contains_prohibited(reply_text or "", memory.get("prohibited_claims", []))
        if risky or banned:
            intent_mode = "APPROVAL"
            safety_reason = (f"Safety override: {', '.join(reasons)}" if risky
                             else f"Reply mentions a banned claim: {banned}")

    if intent_mode == "ESCALATE":
        await db.wa_threads.update_one(
            {"id": thread["id"]},
            {"$set": {"status": "waiting_for_staff",
                      "updated_at": utcnow().isoformat()}},
        )
        system_msg = await _insert_message(
            thread, direction="out", author="system",
            text="Handed to staff per rules/autonomy.",
            autonomy_action="ESCALATE", is_simulated=is_simulated,
        )
        return {"incoming": in_msg, "action": "escalated",
                "system_message": system_msg, "thread_id": thread["id"]}

    if intent_mode == "APPROVAL":
        appr = Approval(
            tenant_id=tenant_id, business_id=business_id,
            type="whatsapp_reply", subject_id=thread["id"],
            subject_summary=(f"WhatsApp {analysis['intent']} from "
                              f"{thread.get('customer_name') or customer_phone}"),
            proposed_payload={
                "thread_id": thread["id"], "reply_text": reply_text,
                "language": analysis.get("language"),
                "intent": analysis.get("intent"),
                "customer_phone": customer_phone,
                "incoming_text": text, "is_simulated": is_simulated,
            },
            reason=safety_reason or (f"WhatsApp intent {analysis['intent']} routed to approval "
                                     f"(rule={rule_hit['title'] if rule_hit else 'default autonomy'})"),
        )
        await db.approvals.insert_one(appr.to_mongo())
        out_msg = await _insert_message(
            thread, direction="out", author="ai", text=reply_text,
            analysis=analysis, autonomy_action="APPROVAL",
            approval_id=appr.id, delivered=False,
            delivery_note="Awaiting human approval",
            is_simulated=is_simulated,
        )
        await audit(tenant_id, "whatsapp.reply.pending_approval",
                    actor_kind="ai", business_id=business_id,
                    metadata={"thread_id": thread["id"],
                              "approval_id": appr.id,
                              "intent": analysis["intent"]})
        return {"incoming": in_msg, "reply": out_msg, "approval_id": appr.id,
                "action": "pending_approval", "thread_id": thread["id"]}

    if intent_mode == "SUGGEST":
        out_msg = await _insert_message(
            thread, direction="out", author="ai", text=reply_text,
            analysis=analysis, autonomy_action="SUGGEST",
            delivered=False, delivery_note="Draft — not sent (SUGGEST mode)",
            is_simulated=is_simulated,
        )
        return {"incoming": in_msg, "reply": out_msg, "action": "suggested",
                "thread_id": thread["id"]}

    # AUTOPILOT — send now (real Meta if live, else simulate)
    return await _send_reply(
        thread, reply_text, analysis, is_simulated=is_simulated,
        source_autonomy="AUTOPILOT",
    )


async def _send_reply(thread: dict, reply_text: str, analysis: dict,
                      is_simulated: bool, source_autonomy: str,
                      require_delivery: bool = False) -> dict:
    """Send the reply — via Meta if live, else record as simulated.
    With require_delivery, a failed live send records nothing and returns an error."""
    conn = await db.wa_connections.find_one(
        {"tenant_id": thread["tenant_id"], "business_id": thread["business_id"]},
        {"_id": 0})
    delivered = False
    delivery_note = "Simulation — not sent to Meta"
    if conn and conn.get("status") == "connected" and not is_simulated:
        try:
            token = decrypt_token(conn["access_token_encrypted"])
            url = f"{META_GRAPH_BASE}/{conn['phone_number_id']}/messages"
            payload = {"messaging_product": "whatsapp",
                       "to": thread["customer_phone"],
                       "type": "text", "text": {"body": reply_text}}
            async with httpx.AsyncClient(timeout=10.0) as c:
                r = await c.post(url,
                                  headers={"Authorization": f"Bearer {token}",
                                           "Content-Type": "application/json"},
                                  json=payload)
            if r.status_code == 200:
                delivered = True
                body = r.json() if r.content else {}
                mid = ""
                try:
                    mid = body["messages"][0]["id"]
                except Exception:
                    mid = ""
                delivery_note = f"Sent via Meta (message_id={mid})"
            else:
                delivery_note = f"Meta rejected send: HTTP {r.status_code} — {(r.text or '')[:200]}"
        except Exception as e:
            delivery_note = f"Meta send failed: {e}"
        if require_delivery and not delivered:
            return {"error": "send_failed", "delivery_note": delivery_note}
    out_msg = await _insert_message(
        thread, direction="out", author="ai", text=reply_text,
        analysis=analysis, autonomy_action=source_autonomy,
        delivered=delivered, delivery_note=delivery_note,
        is_simulated=is_simulated,
    )
    await audit(thread["tenant_id"], "whatsapp.reply.sent",
                actor_kind="ai", business_id=thread["business_id"],
                autonomy_mode=source_autonomy,
                metadata={"thread_id": thread["id"], "delivered": delivered,
                          "note": delivery_note})
    return {"reply": out_msg, "action": "autopiloted",
            "thread_id": thread["id"], "delivered": delivered,
            "delivery_note": delivery_note}


# ---------------------------------------------------------------------------
# Staff reply / return to AI
# ---------------------------------------------------------------------------

async def staff_reply(tenant_id: str, business_id: str, thread_id: str,
                       text: str, user_id: str, user_name: str) -> dict:
    thread = await db.wa_threads.find_one(
        {"tenant_id": tenant_id, "business_id": business_id, "id": thread_id},
        {"_id": 0})
    if not thread:
        return {"error": "thread_not_found"}
    await db.wa_threads.update_one(
        {"id": thread_id},
        {"$set": {"status": "human_handling", "assigned_to": user_id,
                  "updated_at": utcnow().isoformat()}},
    )
    result = await _send_reply(
        thread, text, {"intent": "general"},
        is_simulated=thread.get("is_simulated", True), source_autonomy="HUMAN",
    )
    # Override author to staff on the message we just inserted
    if result.get("reply"):
        await db.wa_messages.update_one(
            {"id": result["reply"]["id"]},
            {"$set": {"author": "staff", "author_name": user_name}},
        )
        result["reply"]["author"] = "staff"
        result["reply"]["author_name"] = user_name
    return result


async def send_approved_reply(tenant_id: str, business_id: str, thread_id: str,
                              text: str) -> dict:
    """Send a reply a human approved in the Approvals inbox."""
    thread = await db.wa_threads.find_one(
        {"tenant_id": tenant_id, "business_id": business_id, "id": thread_id}, {"_id": 0})
    if not thread:
        return {"error": "thread_not_found"}
    return await _send_reply(thread, text, {"intent": "approved"},
                             is_simulated=thread.get("is_simulated", True),
                             source_autonomy="APPROVED", require_delivery=True)


async def return_to_ai(tenant_id: str, business_id: str, thread_id: str,
                        user_id: str) -> dict:
    r = await db.wa_threads.update_one(
        {"tenant_id": tenant_id, "business_id": business_id, "id": thread_id},
        {"$set": {"status": "ai_handling", "assigned_to": None,
                  "updated_at": utcnow().isoformat()}},
    )
    if r.modified_count == 0:
        return {"error": "thread_not_found"}
    thread = await db.wa_threads.find_one({"id": thread_id}, {"_id": 0})
    await _insert_message(
        thread, direction="out", author="system",
        text="Conversation handed back to AI.",
        autonomy_action="SYSTEM", is_simulated=thread.get("is_simulated", True),
    )
    return {"ok": True, "status": "ai_handling"}


async def resolve_thread(tenant_id: str, business_id: str, thread_id: str) -> dict:
    await db.wa_threads.update_one(
        {"tenant_id": tenant_id, "business_id": business_id, "id": thread_id},
        {"$set": {"status": "resolved",
                  "updated_at": utcnow().isoformat()}},
    )
    return {"ok": True, "status": "resolved"}


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

async def whatsapp_report(tenant_id: str, business_id: str,
                           days: int = 30) -> dict:
    since = (utcnow() - timedelta(days=days)).isoformat()
    threads = await db.wa_threads.find(
        {"tenant_id": tenant_id, "business_id": business_id,
         "last_message_at": {"$gte": since}}, {"_id": 0}
    ).to_list(500)
    msgs = await db.wa_messages.find(
        {"tenant_id": tenant_id, "business_id": business_id,
         "created_at": {"$gte": since}}, {"_id": 0}
    ).to_list(2000)

    total_conversations = len(threads)
    ai_handled = 0
    human_handled = 0
    complaints = 0
    appointments = 0
    leads = 0
    unanswered = 0
    intent_counts: dict[str, int] = {}
    response_deltas: list[float] = []

    for t in threads:
        if t.get("status") in ("human_handling", "waiting_for_staff"):
            human_handled += 1
        else:
            ai_handled += 1

    # Group messages per thread for response-time calc + unanswered
    by_thread: dict[str, list[dict]] = {}
    for m in msgs:
        by_thread.setdefault(m["thread_id"], []).append(m)
        intent = m.get("intent")
        if intent:
            intent_counts[intent] = intent_counts.get(intent, 0) + 1
        if intent == "complaint" and m.get("direction") == "in":
            complaints += 1
        if intent == "appointment_request" and m.get("direction") == "in":
            appointments += 1
        if intent == "sales_enquiry" and m.get("direction") == "in":
            leads += 1

    for tid, mlist in by_thread.items():
        mlist.sort(key=lambda x: x.get("created_at", ""))
        last_in_ts = None
        last_in_was_answered = True
        for m in mlist:
            if m.get("direction") == "in":
                if last_in_ts is not None and not last_in_was_answered:
                    pass
                last_in_ts = m.get("created_at")
                last_in_was_answered = False
            elif m.get("direction") == "out" and last_in_ts:
                try:
                    dt_in = datetime.fromisoformat(last_in_ts)
                    dt_out = datetime.fromisoformat(m.get("created_at"))
                    response_deltas.append((dt_out - dt_in).total_seconds())
                except Exception:
                    pass
                last_in_was_answered = True
                last_in_ts = None
        if last_in_ts and not last_in_was_answered:
            unanswered += 1

    avg_response_seconds = (sum(response_deltas) / len(response_deltas)) \
        if response_deltas else None
    ai_resolution_rate = (ai_handled / total_conversations) if total_conversations else 0

    top_intents = sorted(intent_counts.items(), key=lambda kv: -kv[1])[:6]

    # AI narrative
    narrative = await _report_narrative(
        tenant_id, business_id, days,
        {
            "total_conversations": total_conversations,
            "ai_handled": ai_handled,
            "human_handled": human_handled,
            "unanswered": unanswered,
            "complaints": complaints,
            "appointments": appointments,
            "leads": leads,
            "avg_response_seconds": avg_response_seconds,
            "top_intents": [{"intent": k, "count": v} for k, v in top_intents],
        }
    )

    return {
        "days": days,
        "total_conversations": total_conversations,
        "ai_handled": ai_handled,
        "human_handled": human_handled,
        "unanswered": unanswered,
        "complaints": complaints,
        "appointments": appointments,
        "leads": leads,
        "avg_response_seconds": avg_response_seconds,
        "ai_resolution_rate": round(ai_resolution_rate, 3),
        "top_intents": [{"intent": k, "count": v} for k, v in top_intents],
        "narrative": narrative,
    }


async def _report_narrative(tenant_id: str, business_id: str,
                             days: int, metrics: dict) -> dict:
    system = (
        "You are the AI Marketing Manager. Write a short WhatsApp performance "
        "narrative for a local business owner. Return JSON: "
        "{what_customers_asked: str, needed_staff_intervention: str, "
        "faqs_to_add: [str, ...]}. Ground everything in the metrics provided. "
        "Do NOT invent numbers."
    )
    chat = _chat(f"wa-report-{new_id('n')}", system)
    try:
        resp = await chat.send_message(UserMessage(
            text=f"Window: last {days} days.\nMetrics: {json.dumps(metrics)}"))
        data = _extract_json(resp)
        if isinstance(data, dict):
            return {
                "what_customers_asked": data.get("what_customers_asked", ""),
                "needed_staff_intervention": data.get("needed_staff_intervention", ""),
                "faqs_to_add": data.get("faqs_to_add", []),
            }
    except Exception as e:
        logger.warning("wa narrative failed: %s", e)
    top = metrics.get("top_intents", [])
    top_text = ", ".join(f"{t['intent']} ({t['count']})" for t in top[:4]) or "no data yet"
    return {
        "what_customers_asked": f"Top asks in this window: {top_text}.",
        "needed_staff_intervention": (f"{metrics['human_handled']} of "
                                       f"{metrics['total_conversations']} threads "
                                       "needed human handling."),
        "faqs_to_add": [t["intent"] for t in top[:3]],
    }


# ---------------------------------------------------------------------------
# Webhook verification (Meta Cloud API standard)
# ---------------------------------------------------------------------------

async def verify_webhook_challenge(business_id: str, mode: str,
                                    verify_token: str,
                                    challenge: str) -> Optional[str]:
    doc = await db.wa_connections.find_one({"business_id": business_id}, {"_id": 0})
    if not doc:
        return None
    if mode != "subscribe":
        return None
    if doc.get("verify_token") != verify_token:
        return None
    return challenge


async def handle_webhook_event(business_id: str, body: dict) -> dict:
    """Process an incoming WhatsApp webhook event from Meta."""
    doc = await db.wa_connections.find_one({"business_id": business_id}, {"_id": 0})
    if not doc:
        return {"ok": False, "error": "unknown business"}
    tenant_id = doc["tenant_id"]
    processed = 0
    try:
        entry = body.get("entry", [])
        for e in entry:
            changes = e.get("changes", []) or []
            for c in changes:
                value = c.get("value", {}) or {}
                contacts = value.get("contacts", []) or []
                name_by_wa: dict = {}
                for ct in contacts:
                    name_by_wa[ct.get("wa_id", "")] = (ct.get("profile") or {}).get("name")
                for m in value.get("messages", []) or []:
                    phone = m.get("from") or ""
                    text = ""
                    if m.get("type") == "text":
                        text = (m.get("text") or {}).get("body") or ""
                    else:
                        text = f"[{m.get('type')} message]"
                    if not phone or not text:
                        continue
                    await process_incoming_message(
                        tenant_id, business_id, phone, text,
                        customer_name=name_by_wa.get(phone),
                        is_simulated=False,
                    )
                    processed += 1
    except Exception as e:
        logger.exception("webhook parse failed")
        return {"ok": False, "error": str(e)}
    return {"ok": True, "processed": processed}


# ---------------------------------------------------------------------------
# Seed helpers — realistic simulated conversations per demo business
# ---------------------------------------------------------------------------

DENTAL_SEED = [
    ("+14155550301", "Alex Morgan", "en", [
        "Hi, what are your timings?",           # faq_hours -> autopilot
        "And Sunday?",                              # context test
    ]),
    ("+14155550302", "Priya Shah", "hi", [
        "मुझे कल appointment चाहिए whitening के लिए",
    ]),
    ("+14155550303", "Marcus Chen", "en", [
        "My tooth still hurts after the root canal last week. Not happy at all.",
    ]),
    ("+14155550304", "Elena Rossi", "en", [
        "Where are you located?",
    ]),
    ("+14155550305", "Jamal Wright", "en", [
        "I want to talk to a person about my last bill please.",
    ]),
    ("+14155550306", "Sofia Alvarez", "gu", [
        "તમારી whitening ની ફી કેટલી છે?",
    ]),
    ("+14155550307", "Ben O'Connor", "en", [
        "I have severe tooth pain since morning, what medicine should I take?",
    ]),
    ("+14155550308", "Yuki Tanaka", "en", [
        "Can I book an appointment for Friday 3pm please?",
    ]),
    ("+14155550309", "Rachel Klein", "en", [
        "Do you offer teeth whitening and what is the price?",
    ]),
    ("+14155550310", "David Park", "en", [
        "🚀 Buy cheap crypto here — 500% returns! Click bit.ly/x",
    ]),
    ("+14155550311", "Aisha Patel", "en", [
        "My child is bleeding from the mouth. This is an emergency.",
    ]),
    ("+14155550312", "Liam Murphy", "en", [
        "Thanks for the great service last week!",
    ]),
]

BISTRO_SEED = [
    ("+16175550401", "Chloe Bennett", "en", [
        "Hi, are you open tonight?",
        "And Sunday brunch?",
    ]),
    ("+16175550402", "Kwame Boateng", "en", [
        "Can I book a table for 4 on Saturday 7pm?",
    ]),
    ("+16175550403", "Isabelle Fischer", "en", [
        "My pasta was cold last night. Really disappointing.",
    ]),
    ("+16175550404", "Noah Reyes", "en", [
        "What's the address of the Harbor View Cafe?",
    ]),
    ("+16175550405", "Maya Iyer", "hi", [
        "मुझे मैनेजर से बात करनी है, complaint है",
    ]),
    ("+16175550406", "Ethan Wallace", "gu", [
        "તમારો vegan menu છે?",
    ]),
    ("+16175550407", "Grace Nakamura", "en", [
        "Do you do private events for 30 people?",
    ]),
    ("+16175550408", "Diego Hernandez", "en", [
        "How much is the tasting menu?",
    ]),
    ("+16175550409", "Fatima Al-Sayed", "en", [
        "🎁 FREE gift cards inside, DM us now!",
    ]),
    ("+16175550410", "Owen Gallagher", "en", [
        "Awesome dinner last night, chef was amazing!",
    ]),
]


async def seed_whatsapp_threads(tenant_id: str, business_id: str,
                                 seed_list) -> int:
    """Run each seed message through the real pipeline so intents/replies
    look authentic. Skips if threads already exist for this business."""
    existing = await db.wa_threads.count_documents(
        {"tenant_id": tenant_id, "business_id": business_id})
    if existing:
        return existing
    # Ensure autonomy exists with defaults
    await get_autonomy(tenant_id, business_id)
    count = 0
    for phone, name, _lang, messages in seed_list:
        for text in messages:
            await process_incoming_message(
                tenant_id, business_id, phone, text,
                customer_name=name, is_simulated=True,
            )
            count += 1
    return count
