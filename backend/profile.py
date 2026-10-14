"""Company Profile + Tri-state (Discovered/Confirmed/Connected) + Profile Completeness.

Metadata is per-field. Never overwrite CONFIRMED fields without explicit user
approval — re-run discovery returns proposed changes, and the frontend calls
the accept endpoint per-field.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Optional

from db import db, utcnow
from discovery import discover_business
from search import fetch_page, parse_page, probe_url, classify_url

logger = logging.getLogger("locallift.profile")

PROFILE_FIELDS = [
    "website_url", "google_business_url", "google_place_id",
    "instagram_url", "instagram_username",
    "facebook_url", "linkedin_url",
    "phone", "address", "city", "state", "country",
    "business_category", "business_description", "logo_url",
]

# Platforms with a tri-state (Discovered ✓ → Confirmed ✓ → Connected ✓)
TRISTATE_PLATFORMS = {
    "website": "website_url",
    "google_business": "google_business_url",
    "instagram": "instagram_url",
    "facebook": "facebook_url",
    "linkedin": "linkedin_url",
}

# Provider ids used by integrations_svc / instagram_oauth in db.connections
CONNECT_PROVIDER = {
    "website": "website_cms",
    "google_business": "google_business_profile",
    "instagram": "instagram",
    "facebook": "facebook",
    "linkedin": "linkedin",
}


# ---------------------------------------------------------------------------
# Profile assembly
# ---------------------------------------------------------------------------

async def get_company_profile(tenant_id: str, business_id: str) -> dict:
    biz = await db.businesses.find_one(
        {"tenant_id": tenant_id, "id": business_id}, {"_id": 0})
    if not biz:
        return {}
    connections = await db.connections.find(
        {"tenant_id": tenant_id, "business_id": business_id, "status": "connected"},
        {"_id": 0},
    ).to_list(20)
    connected_providers = {c["provider"] for c in connections}

    confidence = biz.get("discovery_confidence", {}) or {}
    reasons = biz.get("discovery_reasons", {}) or {}
    last_verified = biz.get("last_verified_at", {}) or {}

    platforms = []
    for pf, field in TRISTATE_PLATFORMS.items():
        value = biz.get(field)
        discovered = bool(value) or bool(confidence.get(pf))
        confirmed = bool(value) and biz.get("confirmed_by_user", False) \
            and pf in (biz.get("confirmed_fields", []) or list(TRISTATE_PLATFORMS.keys()))
        connected = CONNECT_PROVIDER.get(pf, pf) in connected_providers
        platforms.append({
            "platform": pf,
            "field": field,
            "value": value,
            "discovered": discovered,
            "confirmed": confirmed,
            "connected": connected,
            "confidence": confidence.get(pf),
            "reason": reasons.get(pf),
            "last_verified_at": last_verified.get(pf),
        })

    return {
        "business": biz,
        "platforms": platforms,
    }


async def update_profile_field(tenant_id: str, business_id: str,
                               field: str, value: Any,
                               user_id: Optional[str] = None) -> dict:
    """Manual edit of a single field. Marks user-confirmed = true for it."""
    if field not in PROFILE_FIELDS:
        return {"error": "invalid_field"}
    biz = await db.businesses.find_one(
        {"tenant_id": tenant_id, "id": business_id}, {"_id": 0})
    if not biz:
        return {"error": "not_found"}
    if value is not None and not isinstance(value, str):
        return {"error": f"{field} must be text"}
    value = (value or "").strip() or None
    # Links go through the same checks onboarding uses (and are canonicalised).
    import handles as handle_utils
    link_kind = {"website_url": "website", "google_business_url": "google_business",
                 "instagram_url": "instagram", "facebook_url": "facebook",
                 "linkedin_url": "linkedin"}.get(field)
    extra: dict = {}
    if value and link_kind:
        n = handle_utils.normalize(link_kind, value)
        if not n:
            label = link_kind.replace("_", " ").title()
            return {"error": f"That doesn't look like a valid {label} link."}
        value = (n.get("original") if link_kind == "google_business" and n.get("kind") == "maps_link"
                 else n["url"])
        if link_kind == "instagram":
            extra["instagram_username"] = n.get("handle")
    elif link_kind == "instagram" and not value:
        extra["instagram_username"] = None
    reasons = biz.get("discovery_reasons", {}) or {}
    confidence = biz.get("discovery_confidence", {}) or {}
    now = utcnow().isoformat()

    # Map field back to platform key for confidence bookkeeping
    reverse = {v: k for k, v in TRISTATE_PLATFORMS.items()}
    pkey = reverse.get(field)
    updates: dict = {field: value, "updated_at": now, **extra}
    if pkey:
        confirmed = list(biz.get("confirmed_fields") or [])
        if value:
            confidence[pkey] = "HIGH"
            reasons[pkey] = "Entered by you"
            if pkey not in confirmed:
                confirmed.append(pkey)
        else:
            confidence.pop(pkey, None)
            reasons.pop(pkey, None)
            confirmed = [f for f in confirmed if f != pkey]
        updates["discovery_confidence"] = confidence
        updates["discovery_reasons"] = reasons
        updates["confirmed_fields"] = confirmed
        updates["confirmed_by_user"] = True

    if field == "google_business_url":
        # A new listing link invalidates the stored Places id.
        import handles as handle_utils
        updates["google_place_id"] = (handle_utils.normalize_google_business(value or "") or {}).get("place_id")

    await db.businesses.update_one(
        {"id": business_id, "tenant_id": tenant_id},
        {"$set": updates},
    )
    # Keep the legacy profile doc (read by audit / SEO / WhatsApp) in sync.
    legacy = {"website_url": "website", "phone": "phone", "address": "address",
              "business_description": "description", "instagram_url": "instagram",
              "facebook_url": "facebook", "linkedin_url": "linkedin",
              "google_business_url": "google_business", "logo_url": "logo_url"}.get(field)
    if legacy:
        await db.business_profiles.update_one(
            {"business_id": business_id},
            {"$set": {legacy: value, "tenant_id": tenant_id, "updated_at": now}},
            upsert=True)
    return {"ok": True, "field": field, "value": value}


async def verify_field(tenant_id: str, business_id: str,
                       platform: str) -> dict:
    """Re-verify one platform's URL is still reachable. Updates last_verified_at."""
    biz = await db.businesses.find_one(
        {"tenant_id": tenant_id, "id": business_id}, {"_id": 0})
    if not biz:
        return {"error": "not_found"}
    field = TRISTATE_PLATFORMS.get(platform)
    if not field:
        return {"error": "invalid_platform"}
    url = biz.get(field)
    if not url:
        return {"platform": platform, "status": "no_url"}
    probe = await probe_url(url)
    now = utcnow().isoformat()
    last_verified = biz.get("last_verified_at", {}) or {}
    last_verified[platform] = now
    await db.businesses.update_one(
        {"id": business_id, "tenant_id": tenant_id},
        {"$set": {"last_verified_at": last_verified}},
    )
    return {
        "platform": platform,
        "url": url,
        "reachable": probe["ok"],
        "status_code": probe["status"],
        "final_url": probe["final_url"],
        "last_verified_at": now,
    }


async def rediscover(tenant_id: str, business_id: str) -> dict:
    """Re-run discovery and compute PROPOSED changes (do NOT overwrite).

    User must call `accept_rediscover_change` per field to apply.
    """
    biz = await db.businesses.find_one(
        {"tenant_id": tenant_id, "id": business_id}, {"_id": 0})
    if not biz:
        return {"error": "not_found"}
    result = await discover_business(biz["name"], biz.get("city"),
                                     biz.get("business_description"))
    fields = result.get("fields", {})
    proposed: list[dict] = []
    reverse = {v: k for k, v in TRISTATE_PLATFORMS.items()}
    field_map = {
        "website": "website_url",
        "instagram": "instagram_url",
        "facebook": "facebook_url",
        "linkedin": "linkedin_url",
        "google_business": "google_business_url",
        "phone": "phone",
        "address": "address",
        "description": "business_description",
        "category": "business_category",
        "logo": "logo_url",
    }
    for platform, cfg in fields.items():
        biz_field = field_map.get(platform)
        if not biz_field:
            continue
        current = biz.get(biz_field)
        new_val = cfg.get("value")
        if new_val and str(new_val).rstrip("/") != str(current or "").rstrip("/"):
            proposed.append({
                "platform": platform,
                "field": biz_field,
                "current": current,
                "proposed": new_val,
                "confidence": cfg.get("confidence"),
                "reason": cfg.get("reason"),
                "source_url": cfg.get("source_url"),
            })
    return {
        "proposed_changes": proposed,
        "candidates": result.get("candidates", []),
        "status": result.get("status", "ok"),
    }


async def accept_rediscover_change(tenant_id: str, business_id: str,
                                    field: str, value: Any,
                                    confidence: Optional[str] = None,
                                    reason: Optional[str] = None) -> dict:
    """Apply one proposed change from rediscover (explicit user approval)."""
    return await update_profile_field(tenant_id, business_id, field, value)


# ---------------------------------------------------------------------------
# Profile completeness (Feature 4)
# ---------------------------------------------------------------------------

CHECK_STATUS_OK = "ok"          # ✓
CHECK_STATUS_MISSING = "missing"  # ✕
CHECK_STATUS_WEAK = "weak"       # ⚠
CHECK_STATUS_INCONSISTENT = "inconsistent"


def _mk(item: str, status: str, note: str,
        fixable: bool = False, fix_kind: Optional[str] = None,
        fix_payload: Optional[dict] = None) -> dict:
    return {
        "item": item, "status": status, "note": note,
        "fixable": fixable, "fix_kind": fix_kind, "fix_payload": fix_payload or {},
    }


async def profile_completeness(tenant_id: str, business_id: str) -> dict:
    biz = await db.businesses.find_one(
        {"tenant_id": tenant_id, "id": business_id}, {"_id": 0})
    if not biz:
        return {"platforms": []}
    conns = await db.connections.find(
        {"tenant_id": tenant_id, "business_id": business_id,
         "status": "connected"}, {"_id": 0},
    ).to_list(20)
    connected = {c["provider"] for c in conns}

    platforms: list[dict] = []

    # --- Website ---
    website_checks: list[dict] = []
    if biz.get("website_url"):
        page = await fetch_page(biz["website_url"])
        parsed = parse_page(page.get("html", ""), page.get("final_url",
                            biz["website_url"]))
        website_checks.append(_mk("Reachable",
            CHECK_STATUS_OK if page["ok"] else CHECK_STATUS_MISSING,
            f"HTTP {page['status']}"))
        website_checks.append(_mk("Meta title",
            CHECK_STATUS_OK if parsed.get("title") else CHECK_STATUS_MISSING,
            parsed.get("title") or "No <title> tag found"))
        desc = parsed.get("description") or ""
        if not desc:
            website_checks.append(_mk("Meta description",
                CHECK_STATUS_MISSING, "No meta description on homepage",
                fixable=True, fix_kind="seo_description"))
        elif len(desc) < 60:
            website_checks.append(_mk("Meta description",
                CHECK_STATUS_WEAK, f"Description too short ({len(desc)} chars)",
                fixable=True, fix_kind="seo_description"))
        else:
            website_checks.append(_mk("Meta description",
                CHECK_STATUS_OK, desc[:120]))
        website_checks.append(_mk("Mobile viewport",
            CHECK_STATUS_OK if parsed.get("has_viewport") else CHECK_STATUS_MISSING,
            "Mobile viewport tag present" if parsed.get("has_viewport")
            else "Missing responsive viewport meta"))
        website_checks.append(_mk("Schema.org markup",
            CHECK_STATUS_OK if parsed.get("has_schema") else CHECK_STATUS_WEAK,
            "JSON-LD present" if parsed.get("has_schema")
            else "No structured data — hurts SEO"))
        website_checks.append(_mk("Phone visible",
            CHECK_STATUS_OK if parsed.get("phone") else CHECK_STATUS_WEAK,
            parsed.get("phone") or "Add a clickable tel: link"))
    else:
        website_checks.append(_mk("Website URL",
            CHECK_STATUS_MISSING, "No website recorded"))

    platforms.append({
        "platform": "website",
        "label": "Official Website",
        "connected": "website_cms" in connected,
        "checks": website_checks,
    })

    # --- Google Business Profile ---
    gbp_checks = []
    if biz.get("google_business_url"):
        gbp_checks.append(_mk("Business Name", CHECK_STATUS_OK,
            biz.get("name", "—")))
        gbp_checks.append(_mk("Website", CHECK_STATUS_OK if biz.get("website_url")
            else CHECK_STATUS_MISSING, biz.get("website_url") or "Add website to GBP"))
        gbp_checks.append(_mk("Phone", CHECK_STATUS_OK if biz.get("phone")
            else CHECK_STATUS_MISSING, biz.get("phone") or "No phone recorded"))
        gbp_checks.append(_mk("Category", CHECK_STATUS_OK
            if biz.get("business_category") or biz.get("category")
            else CHECK_STATUS_MISSING, biz.get("business_category") or biz.get("category") or "Set primary category"))
        gbp_checks.append(_mk("Opening Hours", CHECK_STATUS_MISSING,
            "Opening hours are not on file — add them",
            fixable=True, fix_kind="add_hours"))
        gbp_checks.append(_mk("Description", CHECK_STATUS_OK
            if biz.get("business_description") else CHECK_STATUS_WEAK,
            biz.get("business_description") or "Write a 250-word description",
            fixable=True, fix_kind="write_description"))
        gbp_checks.append(_mk("Photos (>=10)", CHECK_STATUS_WEAK,
            "Photo count not yet audited — recommended >=10 recent photos",
            fixable=True, fix_kind="request_photos"))
        gbp_checks.append(_mk("Secondary category", CHECK_STATUS_WEAK,
            "Adding a secondary category boosts local search coverage",
            fixable=True, fix_kind="add_secondary_category"))
    else:
        gbp_checks.append(_mk("Google Business Profile",
            CHECK_STATUS_MISSING, "No GBP listing linked — claim yours"))
    platforms.append({
        "platform": "google_business",
        "label": "Google Business Profile",
        "connected": "google_business_profile" in connected,
        "checks": gbp_checks,
    })

    # --- Instagram ---
    ig_checks = []
    if biz.get("instagram_url"):
        page = await fetch_page(biz["instagram_url"])
        parsed = parse_page(page.get("html", ""), page.get("final_url",
                            biz["instagram_url"]))
        title = parsed.get("title") or ""
        desc = parsed.get("description") or ""
        ig_checks.append(_mk("Profile reachable",
            CHECK_STATUS_OK if page["ok"] else CHECK_STATUS_MISSING,
            f"HTTP {page['status']}"))
        ig_checks.append(_mk("Bio present",
            CHECK_STATUS_OK if desc else CHECK_STATUS_WEAK,
            desc[:160] if desc else "Instagram bio missing",
            fixable=bool(not desc), fix_kind="write_bio"))
        ig_checks.append(_mk("Link in bio",
            CHECK_STATUS_OK if biz.get("website_url") else CHECK_STATUS_MISSING,
            "Add your website URL to link-in-bio"))
        ig_checks.append(_mk("Consistent handle",
            CHECK_STATUS_OK if biz.get("instagram_url") else CHECK_STATUS_MISSING,
            biz.get("instagram_url", "")))
    else:
        ig_checks.append(_mk("Instagram",
            CHECK_STATUS_MISSING, "No Instagram profile on file"))
    platforms.append({
        "platform": "instagram",
        "label": "Instagram",
        "connected": "instagram" in connected,
        "checks": ig_checks,
    })

    # --- Facebook ---
    fb_checks = []
    if biz.get("facebook_url"):
        page = await fetch_page(biz["facebook_url"])
        fb_checks.append(_mk("Page reachable",
            CHECK_STATUS_OK if page["ok"] else CHECK_STATUS_WEAK,
            f"HTTP {page['status']}"))
        fb_checks.append(_mk("Website linked",
            CHECK_STATUS_OK if biz.get("website_url") else CHECK_STATUS_MISSING,
            "Facebook About needs your website"))
        fb_checks.append(_mk("Phone visible",
            CHECK_STATUS_OK if biz.get("phone") else CHECK_STATUS_MISSING,
            biz.get("phone") or "Add a phone number to Facebook"))
    else:
        fb_checks.append(_mk("Facebook", CHECK_STATUS_MISSING,
            "No Facebook page on file"))
    platforms.append({
        "platform": "facebook",
        "label": "Facebook",
        "connected": "facebook" in connected,
        "checks": fb_checks,
    })

    # --- LinkedIn ---
    li_checks = []
    if biz.get("linkedin_url"):
        li_checks.append(_mk("Company page on file",
            CHECK_STATUS_OK, biz["linkedin_url"]))
        li_checks.append(_mk("About / description",
            CHECK_STATUS_OK if biz.get("business_description") else CHECK_STATUS_WEAK,
            biz.get("business_description", "")[:120]
            if biz.get("business_description") else "Add a company description",
            fixable=True, fix_kind="write_description"))
    else:
        li_checks.append(_mk("LinkedIn", CHECK_STATUS_MISSING,
            "No LinkedIn page — optional for local businesses"))
    platforms.append({
        "platform": "linkedin",
        "label": "LinkedIn",
        "connected": "linkedin" in connected,
        "checks": li_checks,
    })

    # Aggregate score
    total = sum(len(p["checks"]) for p in platforms)
    ok = sum(1 for p in platforms for c in p["checks"]
              if c["status"] == CHECK_STATUS_OK)
    return {"score": round((ok / max(1, total)) * 100),
            "platforms": platforms,
            "total_checks": total, "passing_checks": ok}


# ---------------------------------------------------------------------------
# "Fix with AI" drafts for profile completeness items
# ---------------------------------------------------------------------------

FIX_BRIEFS = {
    "seo_description": ("a 150-160 character meta description for the homepage", 170),
    "write_description": ("a 150-220 word business description for Google, LinkedIn and the website", 1600),
    "add_hours": ("opening-hours text in the form 'Mon–Fri: … / Sat: … / Sun: …' with [fill in] where hours are unknown", 300),
    "add_secondary_category": ("2-3 secondary Google Business Profile categories, one per line, each with a short reason", 500),
    "request_photos": ("a numbered shot list of 10 photos to add to the Google Business Profile", 900),
    "write_bio": ("an Instagram bio of at most 150 characters with one emoji and a link-in-bio call to action", 150),
}

# Where an approved draft is written (None = copy-paste only, no live connector).
FIX_TARGET_FIELD = {"write_description": "business_description"}


def _fallback_fix(fix_kind: str, biz: dict) -> str:
    name = biz.get("name") or "Our business"
    cat = (biz.get("business_category") or biz.get("category") or "local business").lower()
    city = biz.get("city") or "your city"
    return {
        "seo_description": f"{name} — trusted {cat} in {city}. See services, opening hours and reviews, and book your visit today."[:160],
        "write_description": (f"{name} is a {cat} in {city}. [Describe your main services in one or two sentences.] "
                              "[Say who you serve and what makes you different.] "
                              "Call or message us to book, or visit us — directions and opening hours are on our Google listing."),
        "add_hours": "Mon–Fri: [fill in]\nSat: [fill in]\nSun: [fill in]",
        "add_secondary_category": f"[Secondary category 1] — [why it fits {name}]\n[Secondary category 2] — [why it fits]",
        "request_photos": ("1. Storefront / entrance in daylight\n2. Reception or waiting area\n3. Main service area\n"
                           "4. Team photo\n5. Owner or lead professional\n6. Signature service in progress\n"
                           "7. Product or equipment close-up\n8. Happy customer moment (with consent)\n"
                           "9. Before / after result\n10. Exterior with signage at night"),
        "write_bio": f"{cat.title()} in {city} ✨ Book your visit 👇"[:150],
    }.get(fix_kind, f"[Write the improvement for {name} here]")


async def draft_profile_fix(biz: dict, memory: dict, platform: str, item: str,
                            fix_kind: str) -> dict:
    """Return {"proposed_value", "source"} — LLM draft, or a fill-in template."""
    brief, max_len = FIX_BRIEFS.get(fix_kind, (f"an improvement for '{item}'", 800))
    try:
        from llm_client import LlmChat, UserMessage
        system = (
            "You write short, accurate marketing copy for a small business's online profiles. "
            "Use ONLY facts in the context; never invent awards, years in business, prices or "
            "claims. Where a needed fact is missing, write a [fill in] placeholder. Return only "
            "the text, no quotes or preamble.")
        ctx = {
            "task": f"Write {brief} for the {platform} profile item '{item}'.",
            "business": {k: biz.get(k) for k in ("name", "city", "business_category", "category",
                                                 "business_description", "website_url", "phone", "address")},
            "brand_voice": memory.get("brand_voice"), "services": memory.get("services", []),
            "approved_claims": memory.get("approved_claims", []),
            "prohibited_claims": memory.get("prohibited_claims", []),
        }
        chat = LlmChat(session_id=f"profilefix-{business_key(biz)}", system_message=system)
        text = (await chat.send_message(UserMessage(text=json.dumps(ctx, default=str)))) or ""
        text = text.strip().strip('"').strip()
        if text:
            return {"proposed_value": text[:max_len + 200], "source": "AI draft"}
    except Exception as exc:
        logger.info("profile fix LLM unavailable: %s", exc)
    return {"proposed_value": _fallback_fix(fix_kind, biz), "source": "Template — fill in the [brackets]"}


def business_key(biz: dict) -> str:
    return str(biz.get("id") or "biz")[-12:]


async def apply_profile_fix(tenant_id: str, business_id: str, payload: dict) -> str:
    """Apply an approved profile fix where we own the data; otherwise label it."""
    field = FIX_TARGET_FIELD.get(payload.get("fix_kind") or "")
    value = (payload.get("proposed_value") or "").strip()
    if field and value:
        await update_profile_field(tenant_id, business_id, field, value)
        return "Saved to your company profile"
    return "Copy-paste ready — paste it into the platform (no live connection)"
