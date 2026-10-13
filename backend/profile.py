"""Company Profile + Tri-state (Discovered/Confirmed/Connected) + Profile Completeness.

Metadata is per-field. Never overwrite CONFIRMED fields without explicit user
approval — re-run discovery returns proposed changes, and the frontend calls
the accept endpoint per-field.
"""
from __future__ import annotations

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

CONNECT_PROVIDER = {
    "website": "website",
    "google_business": "gbp",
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
    reasons = biz.get("discovery_reasons", {}) or {}
    confidence = biz.get("discovery_confidence", {}) or {}
    now = utcnow().isoformat()

    # Map field back to platform key for confidence bookkeeping
    reverse = {v: k for k, v in TRISTATE_PLATFORMS.items()}
    pkey = reverse.get(field)
    updates: dict = {field: value, "updated_at": now}
    if pkey:
        confidence[pkey] = "HIGH"
        reasons[pkey] = "Manually entered/edited by user"
        updates["discovery_confidence"] = confidence
        updates["discovery_reasons"] = reasons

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
        "connected": "website" in connected,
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
        "connected": "gbp" in connected,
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
