"""Instagram Comments — DemoInstagramConnector + AI classifier.

Mirrors the Instagram Graph API shape (list_comments / reply_comment /
hide_comment / delete_comment). Every moderation action writes to the audit
log; because there is no live Instagram connection, moderation actions are
labelled 'Demo action — real enforcement requires a live Instagram connection'.
"""
from __future__ import annotations

import json
import os
import re
import random
from datetime import timedelta
from typing import Any, Optional

from emergentintegrations.llm.chat import LlmChat, UserMessage

from ai_service import audit as audit_log
from db import IgComment, CommentModeration, db, new_id, utcnow

EMERGENT_LLM_KEY = os.environ["EMERGENT_LLM_KEY"]
AI_PROVIDER = os.environ.get("AI_MODEL_PROVIDER", "openai")
AI_MODEL = os.environ.get("AI_MODEL_NAME", "gpt-5.4")


CLASSES = [
    "Normal", "Positive", "Question", "Complaint", "Spam",
    "Abusive", "Hate-harassment", "Sexual-inappropriate", "Irrelevant-promotion",
]

DEMO_LABEL = "Demo action — real enforcement requires a live Instagram connection"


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
# Demo connector
# ---------------------------------------------------------------------------

DENTAL_COMMENTS: list[tuple[str, str, str]] = [
    ("Sara J.", "Just booked a cleaning! Team was so kind on the phone.", "Positive"),
    ("Mike P.", "Do you take Delta Dental?", "Question"),
    ("Kenji T.", "Love the new office design 😍", "Positive"),
    ("Nadia R.", "Waited 45 mins past my appointment last week 😒", "Complaint"),
    ("SpammerX01", "BUY CRYPTO NOW 100X GAINS!!! link.spam/x", "Spam"),
    ("random_guy_99", "u guys suck", "Abusive"),
    ("HotDeals4U", "Follow @hotdeals4u for 50% off everything!", "Irrelevant-promotion"),
    ("Kate M.", "How much for teeth whitening?", "Question"),
    ("angry_user", "worst service ever, ruined my mouth", "Complaint"),
    ("Priya K.", "Thanks for the same-day emergency appointment!", "Positive"),
    ("random_bot", "click here to earn $$$", "Spam"),
    ("Trolly", "You people should get real jobs", "Abusive"),
    ("Alex F.", "Are Saturdays open?", "Question"),
    ("Grace L.", "5 stars for the hygienist team 🦷", "Positive"),
    ("nasty_dm", "sexual comment removed", "Sexual-inappropriate"),
    ("Ravi D.", "Please respond about my billing dispute from last month", "Complaint"),
    ("Emma S.", "Is Invisalign available for teens?", "Question"),
    ("bot_advertise", "Get free followers @followbot", "Irrelevant-promotion"),
    ("hater123", "I hope you close down", "Hate-harassment"),
    ("Sam W.", "Great with kids!", "Positive"),
    ("Naomi B.", "Can I bring my toddler with me?", "Question"),
    ("Complainer", "The insurance paperwork is a mess", "Complaint"),
    ("spam_ad_shoes", "cheap shoes here — spam.example", "Spam"),
    ("Sam Q.", "Any tips for sensitive teeth?", "Question"),
    ("HappyPatient", "Best cleaning I've had 🙌", "Positive"),
    ("bad_actor", "you're all crooks", "Abusive"),
    ("random_promo", "Hire me for social media growth!", "Irrelevant-promotion"),
    ("Chloe N.", "Beautiful office lighting on this reel", "Positive"),
    ("Dr Curious", "What toothbrush do you recommend?", "Question"),
    ("Felix E.", "Been coming here for years, thanks team.", "Positive"),
]

RESTAURANT_COMMENTS: list[tuple[str, str, str]] = [
    ("Nick F.", "That pasta looks unreal 🤤", "Positive"),
    ("Mia D.", "Do you have gluten-free options?", "Question"),
    ("badactor7", "food was cold, waste of money", "Complaint"),
    ("SpamBot", "Get 10k followers cheap!", "Spam"),
    ("random_troll", "trash restaurant", "Abusive"),
    ("Owen H.", "What time do you open Sundays?", "Question"),
    ("Sofia G.", "Best tiramisu in the city 💛", "Positive"),
    ("promo_ad", "Buy my SEO course — link in bio", "Irrelevant-promotion"),
    ("Complainer2", "Server ignored our table for 20 mins", "Complaint"),
    ("Zara P.", "Do you take reservations for 8?", "Question"),
    ("hater_x", "hope you close forever", "Hate-harassment"),
    ("Lena T.", "Chef's tasting menu was perfect ❤️", "Positive"),
    ("bot_promo", "follow @promo_promo_promo", "Irrelevant-promotion"),
    ("Dan W.", "Any vegan mains?", "Question"),
    ("nasty_troll", "gross, disgusting", "Abusive"),
    ("Ava R.", "Loved the wine pairing dinner", "Positive"),
    ("Complainer3", "Bill had items we didn't order", "Complaint"),
    ("SamK", "How's the patio in winter?", "Question"),
    ("HotDealsAgain", "hottest deals — link.spam", "Spam"),
    ("Toby U.", "Amazing brunch this Sunday!", "Positive"),
    ("Ella V.", "Could you host a birthday of 12?", "Question"),
    ("Deep D.", "Where do you source your seafood?", "Question"),
    ("cash_scam", "send $50 for shoutout", "Spam"),
    ("Grumpy", "food was fine, service was cold", "Complaint"),
    ("Nora S.", "Beautiful new plating 🌿", "Positive"),
    ("Xander K.", "Do you host wine-pairing events?", "Question"),
    ("mean_person", "you don't deserve customers", "Abusive"),
    ("Owen R.", "Chocolate lava cake changed my life", "Positive"),
    ("hate_x", "shut down this restaurant already", "Hate-harassment"),
    ("Rita M.", "Nut-free menu available?", "Question"),
]


class DemoInstagramConnector:
    """Mirrors the shape of the real Instagram Graph API for demo purposes."""

    async def list_comments(self, tenant_id: str, business_id: str,
                            limit: int = 100) -> list[dict]:
        cursor = db.ig_comments.find(
            {"tenant_id": tenant_id, "business_id": business_id}, {"_id": 0}
        ).sort("created_at", -1).limit(limit)
        return await cursor.to_list(length=limit)

    async def reply_comment(self, comment_id: str, text: str) -> dict:
        # Demo — just marks as published locally.
        await db.ig_comments.update_one(
            {"id": comment_id},
            {"$set": {"reply_status": "published",
                      "published_reply": text,
                      "reply_draft": text}},
        )
        return {"status": "published",
                "demo": True,
                "label": DEMO_LABEL}

    async def hide_comment(self, comment_id: str) -> dict:
        await db.ig_comments.update_one(
            {"id": comment_id},
            {"$set": {"status": "hidden", "demo_action_note": DEMO_LABEL}},
        )
        return {"status": "hidden", "demo": True, "label": DEMO_LABEL}

    async def delete_comment(self, comment_id: str) -> dict:
        await db.ig_comments.update_one(
            {"id": comment_id},
            {"$set": {"status": "deleted", "demo_action_note": DEMO_LABEL}},
        )
        return {"status": "deleted", "demo": True, "label": DEMO_LABEL}

    async def flag_comment(self, comment_id: str) -> dict:
        await db.ig_comments.update_one(
            {"id": comment_id},
            {"$set": {"status": "flagged", "demo_action_note": DEMO_LABEL}},
        )
        return {"status": "flagged", "demo": True, "label": DEMO_LABEL}


ig = DemoInstagramConnector()


# ---------------------------------------------------------------------------
# AI classifier
# ---------------------------------------------------------------------------

async def classify_comment(text: str, category: str) -> dict:
    """Return {classification, sentiment, confidence}."""
    system = (
        "You classify an Instagram comment for a local business. Return ONLY "
        "JSON with keys: classification (one of Normal, Positive, Question, "
        "Complaint, Spam, Abusive, Hate-harassment, Sexual-inappropriate, "
        "Irrelevant-promotion), sentiment (positive|neutral|negative), "
        "confidence (0-1)."
    )
    chat = _chat(f"cmt-{new_id('c')}", system)
    prompt = f"Business category: {category}\nComment: {text}"
    try:
        resp = await chat.send_message(UserMessage(text=prompt))
        data = _extract_json(resp)
        if isinstance(data, dict) and data.get("classification") in CLASSES:
            return {
                "classification": data["classification"],
                "sentiment": data.get("sentiment", "neutral"),
                "confidence": float(data.get("confidence", 0.6)),
            }
    except Exception:
        pass
    # Deterministic fallback via keywords
    low = (text or "").lower()
    if any(k in low for k in ["?", "how", "when", "do you", "are you", "what", "any "]):
        return {"classification": "Question", "sentiment": "neutral", "confidence": 0.5}
    if any(k in low for k in ["spam", "click here", "buy now", "cheap", "$$", "link.spam"]):
        return {"classification": "Spam", "sentiment": "neutral", "confidence": 0.9}
    if any(k in low for k in ["hate", "shut down", "close forever"]):
        return {"classification": "Hate-harassment", "sentiment": "negative", "confidence": 0.85}
    if any(k in low for k in ["suck", "trash", "crooks", "gross"]):
        return {"classification": "Abusive", "sentiment": "negative", "confidence": 0.8}
    if any(k in low for k in ["cold", "waste", "ignored", "billing", "complaint"]):
        return {"classification": "Complaint", "sentiment": "negative", "confidence": 0.75}
    if any(k in low for k in ["love", "great", "amazing", "perfect", "best"]):
        return {"classification": "Positive", "sentiment": "positive", "confidence": 0.8}
    return {"classification": "Normal", "sentiment": "neutral", "confidence": 0.5}


async def draft_comment_reply(comment: dict, business: dict, memory: dict) -> str:
    system = (
        f"You reply to an Instagram comment for {business['name']} "
        f"({business.get('category')}). Tone: {memory.get('tone', 'Warm & Professional')}. "
        "Keep replies concise (1-2 sentences). NEVER use prohibited claims. "
        "For a Question, answer using the approved claims / services list. "
        "For Positive, be personal and short. Do NOT engage with abusive or "
        "spam content — return empty string."
    )
    approved = ", ".join(memory.get("approved_claims", [])) or "(none)"
    prompt = (
        f"Comment classification: {comment.get('classification')}\n"
        f"Comment text: {comment['text']}\n"
        f"Approved claims: {approved}\n\nReturn ONLY the reply text or an empty string."
    )
    chat = _chat(f"cmtreply-{new_id('r')}", system)
    try:
        resp = await chat.send_message(UserMessage(text=prompt))
        return (resp or "").strip().strip('"')
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------------------
# Seed
# ---------------------------------------------------------------------------

AVATARS = [
    "https://images.unsplash.com/photo-1544005313-94ddf0286df2?auto=format&fit=crop&w=100&q=80",
    "https://images.unsplash.com/photo-1531123897727-8f129e1688ce?auto=format&fit=crop&w=100&q=80",
    "https://images.unsplash.com/photo-1500648767791-00dcc994a43e?auto=format&fit=crop&w=100&q=80",
    "https://images.unsplash.com/photo-1494790108377-be9c29b29330?auto=format&fit=crop&w=100&q=80",
]


async def seed_ig_comments(tenant_id: str, business_id: str,
                           dataset: list[tuple[str, str, str]]) -> int:
    now = utcnow()
    for i, (author, text, label) in enumerate(dataset):
        created = now - timedelta(hours=i * 6)
        low = text.lower()
        if label == "Positive":
            sentiment = "positive"
        elif label in ("Complaint", "Abusive", "Hate-harassment",
                        "Sexual-inappropriate"):
            sentiment = "negative"
        else:
            sentiment = "neutral"
        c = IgComment(
            tenant_id=tenant_id, business_id=business_id,
            post_id=f"post_{(i % 5) + 1}",
            post_caption=f"Demo post #{(i % 5) + 1}",
            author=author,
            author_avatar=random.choice(AVATARS),
            text=text,
            classification=label,
            sentiment=sentiment,
            confidence=0.9,
            analysed=True,
            created_at=created,
        )
        await db.ig_comments.insert_one(c.to_mongo())
    # Default moderation config
    mod = CommentModeration(tenant_id=tenant_id, business_id=business_id)
    await db.comment_moderation.insert_one(mod.to_mongo())
    return len(dataset)


# ---------------------------------------------------------------------------
# Rule application
# ---------------------------------------------------------------------------

async def apply_moderation_rule(comment: dict, mod_config: dict,
                                tenant_id: str, business_id: str,
                                user_id: Optional[str] = None) -> dict:
    rules = mod_config.get("rules", {}) if mod_config else {}
    rule = rules.get(comment.get("classification", "Normal"), {})
    action = rule.get("moderation", "ignore")
    result = {"action": action, "applied": False}
    if action == "auto_hide":
        await ig.hide_comment(comment["id"])
        result["applied"] = True
        result["label"] = DEMO_LABEL
    elif action == "auto_delete":
        await ig.delete_comment(comment["id"])
        result["applied"] = True
        result["label"] = DEMO_LABEL
    elif action == "flag":
        await ig.flag_comment(comment["id"])
        result["applied"] = True
        result["label"] = DEMO_LABEL
    if result["applied"]:
        await audit_log(tenant_id, f"comment.moderation.{action}",
                        actor_kind="ai", actor_user_id=user_id,
                        business_id=business_id,
                        metadata={"comment_id": comment["id"],
                                  "class": comment.get("classification"),
                                  "demo": True})
    return result
