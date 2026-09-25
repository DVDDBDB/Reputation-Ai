"""AI-assisted company discovery.

Given a company name, returns 1-3 plausible matches with public data where
possible + AI-estimated fills. Every field carries a provenance label.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
from emergentintegrations.llm.chat import LlmChat, UserMessage

EMERGENT_LLM_KEY = os.environ["EMERGENT_LLM_KEY"]
AI_PROVIDER = os.environ.get("AI_MODEL_PROVIDER", "openai")
AI_MODEL = os.environ.get("AI_MODEL_NAME", "gpt-5.4")


def _chat(session_id: str, system_message: str) -> LlmChat:
    return LlmChat(
        api_key=EMERGENT_LLM_KEY,
        session_id=session_id,
        system_message=system_message,
    ).with_model(AI_PROVIDER, AI_MODEL)


def _extract_json(text: str) -> Any:
    if not text:
        return None
    m = re.search(r"\[[\s\S]*\]|\{[\s\S]*\}", text)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


async def _fetch_meta(url: str) -> dict:
    """Fetch a URL and pull <title>, description, og:title, viewport."""
    result = {"reachable": False, "html_length": 0, "title": None,
              "description": None, "og_title": None, "has_viewport": False,
              "has_schema": False, "final_url": url}
    try:
        async with httpx.AsyncClient(timeout=6, follow_redirects=True) as client:
            r = await client.get(url, headers={"User-Agent": "LocalLiftAI-Audit/0.1"})
        if r.status_code >= 400:
            return result
        html = r.text or ""
        result["reachable"] = True
        result["html_length"] = len(html)
        result["final_url"] = str(r.url)
        m = re.search(r"<title[^>]*>([^<]{1,300})</title>", html, re.I)
        if m:
            result["title"] = m.group(1).strip()
        m = re.search(r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']{1,400})["\']', html, re.I)
        if m:
            result["description"] = m.group(1).strip()
        m = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']{1,300})["\']', html, re.I)
        if m:
            result["og_title"] = m.group(1).strip()
        result["has_viewport"] = bool(re.search(r'<meta[^>]+name=["\']viewport["\']', html, re.I))
        result["has_schema"] = bool(re.search(r'<script[^>]+type=["\']application/ld\+json["\']', html, re.I))
    except Exception:
        pass
    return result


async def discover_business(name: str) -> dict:
    """Return {matches: [{ ... }], query: name}."""
    system = (
        "You are a business-discovery assistant. Given a business/company name, "
        "return the 1-3 MOST LIKELY real matches worldwide as JSON. Include a "
        "guess of website URL, phone, address, category/industry, short "
        "description, opening hours, and public social handles (instagram, "
        "facebook, linkedin). For each field, set a provenance label of "
        "'Publicly Discovered Data' if you are highly confident it is real, "
        "otherwise 'AI Analysis'. Also add a confidence 0.0-1.0. If the name "
        "is generic and could match many, still return 2-3 diverse plausible "
        "matches — each with a distinguishing hint (e.g., city or category). "
        "Return ONLY a JSON array of objects with keys: "
        "name, website, phone, address, category, description, hours, "
        "instagram, facebook, linkedin, logo_url, confidence, hint, provenance. "
        "'provenance' is a dict of field-name -> label."
    )
    chat = _chat(f"disc-{name[:20]}", system)
    prompt = f"Company name: {name}\n\nReturn the JSON array now."
    matches: list[dict] = []
    try:
        resp = await chat.send_message(UserMessage(text=prompt))
        parsed = _extract_json(resp)
        if isinstance(parsed, list):
            matches = parsed
        elif isinstance(parsed, dict) and "matches" in parsed:
            matches = parsed["matches"]
    except Exception:
        matches = []

    if not matches:
        # Fallback: single AI-estimated match
        matches = [{
            "name": name,
            "website": None,
            "phone": None,
            "address": None,
            "category": "General",
            "description": f"AI-estimated profile for {name}. Details unknown — please edit before confirming.",
            "hours": None,
            "instagram": None,
            "facebook": None,
            "linkedin": None,
            "logo_url": None,
            "confidence": 0.3,
            "hint": "No public data found — all fields are AI-estimated.",
            "provenance": {},
        }]

    # For each match with a website, actually fetch to verify reachability + meta
    for m in matches:
        m.setdefault("provenance", {})
        m.setdefault("confidence", 0.5)
        m.setdefault("hint", "")
        website = (m.get("website") or "").strip()
        if website and not website.startswith("http"):
            website = "https://" + website
            m["website"] = website
        m["website_meta"] = {}
        if website:
            meta = await _fetch_meta(website)
            m["website_meta"] = meta
            if meta.get("reachable"):
                m["provenance"]["website"] = "Publicly Discovered Data"
                if meta.get("description") and not m.get("description"):
                    m["description"] = meta["description"]
                    m["provenance"]["description"] = "Publicly Discovered Data"
        # Ensure every field has a provenance label (default to AI Analysis)
        for key in ("name", "website", "phone", "address", "category",
                    "description", "hours", "instagram", "facebook", "linkedin",
                    "logo_url"):
            m["provenance"].setdefault(key, "AI Analysis" if m.get(key) else "Missing")

    return {"query": name, "matches": matches}
