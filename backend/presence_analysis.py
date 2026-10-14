"""Per-handle online presence analysis + AI analysis.

Runs after the user approves the discovered handles. Each platform collector
only reports what it actually observed, labels where the data came from, and
marks checks it could not evaluate as "unknown" (never guessed):

  website          live fetch of homepage + contact/about pages
  google_business  Google Places API (New) details, or Serper Maps fallback
  instagram        connected Instagram account (Graph API) or public metadata
  facebook         public page metadata
  linkedin         public company page metadata
  consistency      name / phone / address agreement across sources

Then one LLM call turns the collected facts into a prioritised analysis. If
the LLM is unavailable a deterministic analysis is built from failed checks.

Results are stored in `presence_analyses` and the job runs in the background
so the UI can poll its progress.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from bs4 import BeautifulSoup

import handles as H
from db import db, new_id, utcnow
from discovery import _extract_json, crawl_site, inspect_profile, llm_available
from presence_providers import (
    country as default_country,
    google_place_details,
    google_places_text_search,
    maps_places,
    places_key,
    search_provider,
)

logger = logging.getLogger("locallift.presence")

PLATFORMS = ["website", "google_business", "instagram", "facebook", "linkedin"]
LABELS = {
    "website": "Website",
    "google_business": "Google Business Profile",
    "instagram": "Instagram",
    "facebook": "Facebook",
    "linkedin": "LinkedIn",
    "consistency": "Name, phone & address consistency",
    "ai": "AI analysis",
    "audit": "Full business audit",
}
FIELD_OF = {
    "website": "website_url",
    "google_business": "google_business_url",
    "instagram": "instagram_url",
    "facebook": "facebook_url",
    "linkedin": "linkedin_url",
}
WEIGHTS = {"website": 25, "google_business": 30, "instagram": 20, "facebook": 15,
           "linkedin": 10}

_TASKS: set = set()


# ---------------------------------------------------------------------------
# Check helpers
# ---------------------------------------------------------------------------

def _chk(cid: str, label: str, status: str, detail: str = "", weight: int = 2) -> dict:
    return {"id": cid, "label": label, "status": status, "detail": detail, "weight": weight}


def _score(checks: list[dict]) -> Optional[int]:
    known = [c for c in checks if c["status"] != "unknown"]
    total = sum(c["weight"] for c in known)
    if total == 0:
        return None
    got = sum(c["weight"] * {"pass": 1.0, "warn": 0.5}.get(c["status"], 0.0) for c in known)
    return int(round(got / total * 100))


def _tier(value: Optional[float], good: float, ok: float) -> str:
    if value is None:
        return "unknown"
    return "pass" if value >= good else "warn" if value >= ok else "fail"


def _result(platform: str, url: Optional[str], status: str, source: str,
            metrics: dict, checks: list[dict], notes: Optional[list[str]] = None,
            extra: Optional[dict] = None) -> dict:
    score = _score(checks) if status in ("analysed", "limited", "error") else None
    if status == "limited":
        # Don't show a confident score when most checks couldn't be evaluated.
        total = sum(c["weight"] for c in checks) or 1
        known = sum(c["weight"] for c in checks if c["status"] != "unknown")
        if known / total < 0.5:
            score = None
    out = {
        "platform": platform, "label": LABELS[platform], "url": url, "status": status,
        "source": source, "metrics": metrics, "checks": checks,
        "score": score,
        "notes": notes or [], "fetched_at": utcnow().isoformat(),
    }
    if extra:
        out.update(extra)
    return out


def _not_provided(platform: str) -> dict:
    return _result(platform, None, "not_provided", "—", {}, [
        _chk("present", f"{LABELS[platform]} found", "fail",
             f"No {LABELS[platform]} was approved for this business.", 3)])


def _fmt(n: Optional[int]) -> str:
    if n is None:
        return "—"
    return f"{n:,}"


# ---------------------------------------------------------------------------
# Website
# ---------------------------------------------------------------------------

def _page_metrics(html: str, final_url: str) -> dict:
    soup = BeautifulSoup(html or "", "lxml")
    for t in soup(["script", "style", "noscript", "svg"]):
        t.decompose()
    text = soup.get_text(" ", strip=True)
    words = len(re.findall(r"\w+", text))
    imgs = soup.find_all("img")
    missing_alt = sum(1 for i in imgs if not (i.get("alt") or "").strip())
    schema_types: list[str] = []
    for tag in BeautifulSoup(html or "", "lxml").find_all(
            "script", attrs={"type": re.compile("ld\\+json", re.I)}):
        for m in re.finditer(r'"@type"\s*:\s*"([^"]+)"', tag.string or tag.get_text() or ""):
            if m.group(1) not in schema_types:
                schema_types.append(m.group(1))
    return {"word_count": words, "h1_count": len(soup.find_all("h1")),
            "images": len(imgs), "images_missing_alt": missing_alt,
            "https": final_url.startswith("https://"), "schema_types": schema_types[:8],
            "text": text[:20000]}


async def analyse_website(biz: dict, ctx: dict) -> dict:
    url = biz.get("website_url")
    if not url:
        return _not_provided("website")
    crawl = await crawl_site(url, max_extra=2, keep_html=True)
    if not crawl["ok"]:
        return _result("website", url, "error", "Live fetch from our server", {
            "http_status": crawl["status"], "load_ms": crawl["load_ms"]}, [
            _chk("reachable", "Website loads", "fail",
                 f"HTTP {crawl['status'] or 'no response'} — {crawl.get('error') or 'site did not respond'}", 5)])
    pres = crawl["presence"]
    pm = _page_metrics(crawl.get("html", ""), crawl["final_url"])
    cc = ctx.get("country")
    site_phones: list[str] = []
    for x in (pres.get("tel_phones") or []) + [pres.get("ld_phone")] + (pres.get("text_phones") or []):
        p = H.normalize_phone(x, cc)
        if p and not any(H.phones_match(p, q) for q in site_phones):
            site_phones.append(p)
    gbp_phone = ctx.get("gbp_phone")
    approved = ctx.get("approved", {})
    title = pres.get("title") or ""
    desc = pres.get("description") or ""
    checks = [
        _chk("reachable", "Website loads", "pass", f"HTTP {crawl['status']}", 5),
        _chk("https", "Secure (HTTPS)", "pass" if pm["https"] else "fail",
             crawl["final_url"], 3),
        _chk("speed", "Server response time",
             "pass" if crawl["load_ms"] < 2500 else "warn" if crawl["load_ms"] < 5000 else "fail",
             f"{crawl['load_ms']} ms to download the homepage (measured from our server)", 2),
        _chk("title", "Page title",
             "fail" if not title else "pass" if 15 <= len(title) <= 65 else "warn",
             f"“{title[:80]}” ({len(title)} chars)" if title else "No <title> tag", 3),
        _chk("meta_description", "Meta description",
             "fail" if not desc else "pass" if 70 <= len(desc) <= 170 else "warn",
             f"{len(desc)} chars" if desc else "Missing — Google will pick random page text", 3),
        _chk("viewport", "Mobile-friendly viewport", "pass" if pres.get("has_viewport") else "fail",
             "" if pres.get("has_viewport") else "No responsive viewport meta tag", 3),
        _chk("schema", "Business structured data (schema.org)",
             "pass" if any(t.lower() in ("localbusiness", "organization") or "business" in t.lower()
                           or t.lower() in ("dentist", "physician", "restaurant", "store",
                                            "medicalclinic", "realestateagent", "hospital")
                           for t in pm["schema_types"])
             else "warn" if pm["schema_types"] else "fail",
             ", ".join(pm["schema_types"]) or "No JSON-LD found", 3),
        _chk("h1", "Main heading (H1)", "pass" if pm["h1_count"] >= 1 else "fail",
             f"{pm['h1_count']} H1 tag(s)", 2),
        _chk("content", "Homepage content depth",
             _tier(pm["word_count"], 300, 120), f"{pm['word_count']} words", 2),
        _chk("alt_text", "Image alt text",
             "unknown" if not pm["images"] else
             _tier(1 - pm["images_missing_alt"] / pm["images"], 0.8, 0.5),
             f"{pm['images_missing_alt']} of {pm['images']} images missing alt text"
             if pm["images"] else "No images found", 1),
        _chk("click_to_call", "Click-to-call phone",
             "pass" if pres.get("tel_phones") else "warn" if site_phones else "fail",
             ", ".join(pres.get("tel_phones") or site_phones[:2]) or "No phone number on the site", 2),
    ]
    if gbp_phone:
        match = any(H.phones_match(gbp_phone, p) for p in site_phones)
        checks.append(_chk("phone_matches_gbp", "Phone matches Google listing",
                           "pass" if match else "fail" if site_phones else "warn",
                           f"Google: {gbp_phone}" + ("" if match else
                                                    f" · site: {', '.join(site_phones[:2]) or 'none'}"), 2))
    city = ctx.get("city")
    addr_visible = bool(pres.get("address")) or H.city_mentioned(city, pm["text"])
    checks.append(_chk("address", "Address / location visible",
                       "pass" if pres.get("address") else "warn" if addr_visible else "fail",
                       pres.get("address") or (f"Mentions {city}" if addr_visible else "No address found"), 2))
    linked = {}
    for f in ("instagram", "facebook", "linkedin"):
        ap = approved.get(f)
        if not ap:
            continue
        ap_n = H.normalize(f, ap) or {}
        on_site = [H.normalize(f, u) or {} for u in (pres.get(f) or [])]
        linked[f] = any((o.get("handle") or "").lower() == (ap_n.get("handle") or "").lower()
                        for o in on_site)
    if linked:
        n_ok = sum(linked.values())
        checks.append(_chk("links_socials", "Links to your social profiles",
                           "pass" if n_ok == len(linked) else "warn" if n_ok else "fail",
                           ", ".join(f"{k}: {'linked' if v else 'missing'}" for k, v in linked.items()), 2))
    checks.append(_chk("maps_link", "Google Maps link or embed",
                       "pass" if pres.get("google_business") else "warn",
                       "Found" if pres.get("google_business") else "Add a Maps embed on the contact page", 1))
    checks.append(_chk("whatsapp", "WhatsApp chat button",
                       "pass" if pres.get("whatsapp") else "warn",
                       ", ".join(pres.get("whatsapp") or []) or "No wa.me link found", 1))
    checks.append(_chk("email", "Contact email",
                       "pass" if pres.get("emails") else "warn",
                       ", ".join(pres.get("emails") or []) or "No email address found", 1))
    metrics = {
        "final_url": crawl["final_url"], "http_status": crawl["status"],
        "load_ms": crawl["load_ms"], "title": title, "meta_description": desc,
        "word_count": pm["word_count"], "h1_count": pm["h1_count"],
        "images": pm["images"], "images_missing_alt": pm["images_missing_alt"],
        "schema_types": pm["schema_types"], "phones": site_phones[:3],
        "emails": pres.get("emails") or [], "address": pres.get("address"),
        "socials_linked": {f: (pres.get(f) or [])[:2] for f in ("instagram", "facebook", "linkedin")},
        "whatsapp": pres.get("whatsapp") or [],
    }
    return _result("website", url, "analysed", "Live fetch from our server", metrics, checks)


# ---------------------------------------------------------------------------
# Google Business Profile
# ---------------------------------------------------------------------------

def _days_since(iso: Optional[str]) -> Optional[int]:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - dt).days
    except Exception:
        return None


async def _resolve_place(biz: dict) -> tuple[Optional[str], Optional[str]]:
    """Find the Places id of the APPROVED listing. Returns (place_id, how)."""
    url = biz.get("google_business_url") or ""
    n = H.normalize_google_business(url) or {}
    if n.get("place_id"):
        return n["place_id"], "approved"
    if biz.get("google_place_id") and not n.get("cid"):
        return biz["google_place_id"], "approved"
    if not n.get("cid"):
        # Short links (maps.app.goo.gl, g.page …) — follow the redirect for an id.
        try:
            from search import probe_url
            pr = await probe_url(url)
            n2 = H.normalize_google_business(pr.get("final_url") or "") or {}
            n = {**n, **{k: v for k, v in n2.items() if v}}
            if n.get("place_id"):
                return n["place_id"], "approved"
        except Exception:
            pass
    q = f"{biz.get('name')} {biz.get('city') or ''}".strip()
    res = await google_places_text_search(q, page_size=10)
    places = res.get("places") or []
    if n.get("cid"):
        for p in places:
            pc = (H.normalize_google_business(p.get("maps_url") or "") or {}).get("cid")
            if pc == n["cid"]:
                return p["place_id"], "matched by listing ID"
        # The approved listing has a known identity we couldn't find — don't
        # silently analyse a different branch.
        return None, None
    best = None
    for p in places:
        sim = H.name_similarity(biz.get("name") or "", p.get("name") or "")
        if sim >= 0.8 and H.city_mentioned(biz.get("city"), p.get("address")) and \
                (best is None or sim > best[0]):
            best = (sim, p["place_id"])
    return (best[1], "matched by name") if best else (None, None)


async def analyse_google_business(biz: dict, ctx: dict) -> dict:
    url = biz.get("google_business_url")
    if not url:
        return _not_provided("google_business")
    place = None
    source = None
    notes: list[str] = []
    if places_key():
        pid, how = await _resolve_place(biz)
        if pid:
            det = await google_place_details(pid)
            place = det.get("place")
            if place:
                source = "Google Places API (live)"
                if how and how != "approved":
                    notes.append(f"Listing {how}.")
                if how in ("approved", "matched by listing ID"):
                    ctx["place_id"] = pid  # only persist ids we're sure about
            elif det.get("error"):
                notes.append(f"Google Places details failed ({det['error']}).")
        else:
            notes.append("Couldn't match the approved Maps link to a Google place.")
    if place is None and search_provider() == "serper":
        res = await maps_places(f"{biz.get('name')} {biz.get('city') or ''}".strip())
        n = H.normalize_google_business(url) or {}
        cands = res.get("places") or []
        exact = [p for p in cands if n.get("cid") and p.get("cid") == n["cid"]]
        loose = [p for p in cands if not n.get("cid")
                 and H.name_similarity(biz.get("name") or "", p.get("name") or "") >= 0.8
                 and H.city_mentioned(biz.get("city"), p.get("address"))]
        if exact or loose:
            place = (exact or loose)[0]
            source = "Google Maps via Serper"
            notes.append("Hours, photos and review texts need GOOGLE_PLACES_API_KEY.")
    if place is None:
        notes.append("Set GOOGLE_PLACES_API_KEY to analyse rating, reviews, hours and photos.")
        return _result("google_business", url, "limited", "Approved link only", {}, [
            _chk("present", "Google Business Profile linked", "pass", url, 3)], notes)

    cc = place.get("country_code") or ctx.get("country")
    phone = H.normalize_phone(place.get("phone"), cc)
    ctx["gbp_phone"] = phone
    ctx["gbp_address"] = place.get("address")
    ctx["gbp_name"] = place.get("name")
    ctx["country"] = ctx.get("country") or cc
    reviews = place.get("reviews") or []
    latest_days = min([d for d in (_days_since(r.get("publish_time")) for r in reviews)
                       if d is not None], default=None)
    negatives = [r for r in reviews if (r.get("rating") or 5) <= 3]
    approved_site = H.domain_of(biz.get("website_url"))
    gbp_site = H.domain_of(place.get("website"))
    has_details = source == "Google Places API (live)"
    checks = [
        _chk("status", "Business shown as open",
             "unknown" if not place.get("business_status") else
             "pass" if place["business_status"] == "OPERATIONAL" else "fail",
             place.get("business_status") or "", 3),
        _chk("rating", "Star rating", _tier(place.get("rating"), 4.5, 4.0),
             f"{place.get('rating')} ★" if place.get("rating") else "No rating yet", 4),
        _chk("review_volume", "Number of reviews", _tier(place.get("review_count") or 0, 100, 25),
             f"{_fmt(place.get('review_count') or 0)} reviews", 4),
        _chk("review_recency", "Recent reviews",
             "unknown" if latest_days is None else
             "pass" if latest_days <= 90 else "warn" if latest_days <= 365 else "fail",
             f"Newest review shown: {latest_days} days ago" if latest_days is not None
             else "Needs Places API review data", 2),
        _chk("negative_reviews", "Recent negative reviews",
             "unknown" if not reviews else "pass" if not negatives else
             "warn" if len(negatives) == 1 else "fail",
             f"{len(negatives)} of the {len(reviews)} reviews Google shows are 3★ or lower"
             if reviews else "", 2),
        _chk("hours", "Opening hours set",
             "unknown" if not has_details else "pass" if place.get("hours") else "fail",
             "Hours listed" if place.get("hours") else "No opening hours on the listing", 3),
        _chk("photos", "Photos",
             "unknown" if not has_details else _tier(place.get("photo_count") or 0, 10, 5),
             f"{place.get('photo_count') or 0}{'+' if (place.get('photo_count') or 0) >= 10 else ''} photos returned by Google", 2),
        _chk("website", "Website on the listing",
             "fail" if not gbp_site else "pass" if not approved_site or gbp_site == approved_site else "warn",
             place.get("website") or "No website on the listing", 3),
        _chk("phone", "Phone on the listing",
             "fail" if not phone else
             "pass" if not biz.get("phone") or H.phones_match(phone, biz.get("phone")) else "warn",
             phone or "No phone on the listing", 3),
        _chk("category", "Primary category", "pass" if place.get("category") else "warn",
             place.get("category") or "Category not returned", 2),
    ]
    metrics = {
        "name": place.get("name"), "rating": place.get("rating"),
        "review_count": place.get("review_count"), "category": place.get("category"),
        "business_status": place.get("business_status"), "phone": phone,
        "website": place.get("website"), "address": place.get("address"),
        "hours": place.get("hours") or [], "photo_count": place.get("photo_count"),
        "maps_url": place.get("maps_url"),
        "recent_reviews": [{k: r.get(k) for k in ("rating", "text", "author", "relative_time")}
                           for r in reviews[:5]],
    }
    return _result("google_business", url, "analysed", source, metrics, checks, notes)


# ---------------------------------------------------------------------------
# Instagram
# ---------------------------------------------------------------------------

async def _instagram_graph(biz: dict) -> Optional[dict]:
    """Live data when the business connected Instagram via OAuth."""
    acct = await db.instagram_accounts.find_one(
        {"tenant_id": biz["tenant_id"], "business_id": biz["id"], "status": "connected"})
    key = os.getenv("TOKEN_ENCRYPTION_KEY", "")
    if not acct or not acct.get("token_ciphertext") or not key:
        return None
    try:
        from cryptography.fernet import Fernet
        token = Fernet(key.encode()).decrypt(acct["token_ciphertext"].encode()).decode()
    except Exception:
        return None
    base = "https://graph.instagram.com"
    async with httpx.AsyncClient(timeout=15) as c:
        try:
            r = await c.get(f"{base}/me", params={
                "fields": "id,username,name,account_type,followers_count,follows_count,media_count",
                "access_token": token})
            if r.status_code != 200:
                return {"error": f"graph_http_{r.status_code}"}
            prof = r.json()
            # Optional fields — ignore if this API flavour doesn't expose them.
            r2 = await c.get(f"{base}/me", params={"fields": "biography,website",
                                                   "access_token": token})
            if r2.status_code == 200:
                prof.update({k: v for k, v in r2.json().items() if k != "id"})
            r3 = await c.get(f"{base}/me/media", params={
                "fields": "id,media_type,media_product_type,timestamp,like_count,comments_count,permalink",
                "limit": 12, "access_token": token})
            media = r3.json().get("data", []) if r3.status_code == 200 else []
        except Exception as exc:
            logger.warning("instagram graph failed: %s", exc)
            return {"error": "graph_request_failed"}
    return {"profile": prof, "media": media}


async def analyse_instagram(biz: dict, ctx: dict) -> dict:
    url = biz.get("instagram_url")
    if not url:
        # A connected Instagram account counts even if no URL was approved.
        acct = await db.instagram_accounts.find_one(
            {"tenant_id": biz["tenant_id"], "business_id": biz["id"], "status": "connected"},
            {"_id": 0, "username": 1})
        if acct and acct.get("username"):
            url = f"https://www.instagram.com/{acct['username']}/"
            biz = {**biz, "instagram_url": url}
    if not url:
        return _not_provided("instagram")
    n = H.normalize_instagram(url) or {}
    handle = n.get("handle") or url.rstrip("/").split("/")[-1]
    name = biz.get("name") or ""
    graph = await _instagram_graph(biz)
    checks: list[dict] = []
    notes: list[str] = []
    if graph and graph.get("profile"):
        p = graph["profile"]
        media = graph.get("media") or []
        followers = p.get("followers_count")
        now = datetime.now(timezone.utc)
        stamps = []
        for m in media:
            try:
                stamps.append(datetime.fromisoformat(m["timestamp"].replace("+0000", "+00:00")))
            except Exception:
                pass
        last_days = (now - max(stamps)).days if stamps else None
        last30 = sum(1 for s in stamps if (now - s).days <= 30)
        eng = [((m.get("like_count") or 0) + (m.get("comments_count") or 0)) for m in media
               if m.get("like_count") is not None]
        eng_rate = (sum(eng) / len(eng) / followers) if eng and followers else None
        reels = sum(1 for m in media if (m.get("media_product_type") or "") == "REELS")
        bio = p.get("biography")
        site = p.get("website")
        checks = [
            _chk("followers", "Followers", _tier(followers, 2000, 500), _fmt(followers), 3),
            _chk("posts", "Total posts", _tier(p.get("media_count"), 100, 30), _fmt(p.get("media_count")), 2),
            _chk("frequency", "Posts in the last 30 days", _tier(last30, 8, 3) if media else "unknown",
                 f"{last30} posts", 3),
            _chk("recency", "Last post",
                 "unknown" if last_days is None else
                 "pass" if last_days <= 7 else "warn" if last_days <= 30 else "fail",
                 f"{last_days} days ago" if last_days is not None else "", 3),
            _chk("engagement", "Engagement rate (last 12 posts)",
                 _tier(eng_rate, 0.03, 0.01) if eng_rate is not None else "unknown",
                 f"{eng_rate * 100:.2f}% avg likes+comments per follower" if eng_rate is not None else "", 3),
            _chk("reels", "Uses Reels", "pass" if reels >= 3 else "warn" if reels else "fail",
                 f"{reels} of the last {len(media)} posts are Reels", 1) if media else
            _chk("reels", "Uses Reels", "unknown", "", 1),
            _chk("bio", "Bio filled in", "unknown" if bio is None else "pass" if bio else "fail",
                 (bio or "")[:150], 1),
            _chk("bio_link", "Website link in bio",
                 "unknown" if site is None else
                 "pass" if site and (not H.domain_of(biz.get("website_url"))
                                     or H.domain_of(biz.get("website_url")) in site) else "fail",
                 site or "No link in bio", 2),
            _chk("name", "Profile name matches business",
                 "pass" if H.name_similarity(name, p.get("name") or p.get("username") or "") >= 0.6 else "warn",
                 p.get("name") or "", 1),
        ]
        metrics = {"username": p.get("username"), "name": p.get("name"),
                   "account_type": p.get("account_type"), "followers": followers,
                   "following": p.get("follows_count"), "posts": p.get("media_count"),
                   "posts_last_30_days": last30 if media else None,
                   "days_since_last_post": last_days,
                   "engagement_rate_pct": round(eng_rate * 100, 2) if eng_rate is not None else None,
                   "reels_in_last_12": reels if media else None, "bio": bio, "bio_link": site}
        return _result("instagram", url, "analysed", "Connected Instagram account (live)",
                       metrics, checks, notes)
    if graph and graph.get("error"):
        notes.append(f"Connected Instagram account returned an error ({graph['error']}).")

    pg = await inspect_profile("instagram", n.get("url") or url)
    m = pg.get("metrics") or {}
    hs = H.handle_similarity(name, handle)
    checks = [
        _chk("handle", "Handle matches business name", _tier(hs, 0.7, 0.45), f"@{handle}", 1),
    ]
    if pg["blocked"] or not m:
        notes.append("Instagram didn't share public data with our server. Connect the Instagram "
                     "account (Settings → Integrations) for followers, posting frequency and engagement.")
        checks += [_chk("followers", "Followers", "unknown", "", 3),
                   _chk("posts", "Total posts", "unknown", "", 2),
                   _chk("frequency", "Posting frequency", "unknown", "Needs connected account", 3),
                   _chk("engagement", "Engagement rate", "unknown", "Needs connected account", 3)]
        return _result("instagram", url, "limited", "Public profile (blocked)",
                       {"username": handle}, checks, notes)
    followers, following = m.get("followers"), m.get("following")
    checks += [
        _chk("followers", "Followers", _tier(followers, 2000, 500), _fmt(followers), 3),
        _chk("posts", "Total posts", _tier(m.get("posts"), 100, 30), _fmt(m.get("posts")), 2),
        _chk("ratio", "Followers vs following",
             "unknown" if not followers or following is None else
             "pass" if followers >= following else "warn",
             f"{_fmt(followers)} followers / {_fmt(following)} following", 1),
        _chk("name", "Profile name matches business",
             "pass" if H.name_similarity(name, pg.get("display_name") or "") >= 0.6 else "warn",
             pg.get("display_name") or "", 1),
        _chk("frequency", "Posting frequency", "unknown", "Needs connected account", 3),
        _chk("engagement", "Engagement rate", "unknown", "Needs connected account", 3),
    ]
    notes.append("Connect the Instagram account for posting frequency and engagement rate.")
    return _result("instagram", url, "analysed", "Public profile metadata",
                   {"username": m.get("username") or handle, "name": pg.get("display_name"),
                    "followers": followers, "following": following, "posts": m.get("posts")},
                   checks, notes)


# ---------------------------------------------------------------------------
# Facebook / LinkedIn (public metadata)
# ---------------------------------------------------------------------------

async def analyse_facebook(biz: dict, ctx: dict) -> dict:
    url = biz.get("facebook_url")
    if not url:
        return _not_provided("facebook")
    n = H.normalize_facebook(url) or {}
    pg = await inspect_profile("facebook", n.get("url") or url)
    name = biz.get("name") or ""
    if pg["blocked"]:
        return _result("facebook", url, "limited", "Public page (blocked)", {}, [
            _chk("visible", "Page publicly visible", "unknown",
                 f"Facebook returned HTTP {pg['status']} / login wall to our server", 2),
            _chk("audience", "Page followers / likes", "unknown", "", 3)],
            ["Facebook hides most page data from servers. Open the page while logged out to "
             "check it's public; a Facebook connection is needed for full insights."])
    m = pg.get("metrics") or {}
    html = (pg.get("html") or "").lower()
    audience = m.get("followers") or m.get("likes")
    site_dom = H.domain_of(biz.get("website_url"))
    phone_key = H.phone_key(biz.get("phone") or ctx.get("gbp_phone"))
    checks = [
        _chk("visible", "Page publicly visible", "pass", f"HTTP {pg['status']}", 2),
        _chk("name", "Page name matches business",
             "pass" if H.name_similarity(name, pg.get("display_name") or "") >= 0.6 else "warn",
             pg.get("display_name") or "", 1),
        _chk("audience", "Page followers / likes", _tier(audience, 2000, 300),
             _fmt(audience) if audience is not None else "Not shown publicly", 3),
        _chk("website", "Website linked on the page",
             "unknown" if not site_dom else "pass" if site_dom in html else "warn",
             site_dom or "", 2),
        _chk("phone", "Phone on the page",
             "unknown" if not phone_key else "pass" if phone_key in re.sub(r"\D", "", html) else "warn",
             "", 1),
    ]
    metrics = {"name": pg.get("display_name"), "likes": m.get("likes"),
               "followers": m.get("followers"), "talking_about": m.get("talking_about"),
               "were_here": m.get("were_here"),
               "about": (pg.get("og_description") or "")[:300]}
    return _result("facebook", url, "analysed", "Public page metadata", metrics, checks,
                   ["Post frequency and engagement need a Facebook Page connection."])


async def analyse_linkedin(biz: dict, ctx: dict) -> dict:
    url = biz.get("linkedin_url")
    if not url:
        return _not_provided("linkedin")
    n = H.normalize_linkedin(url) or {}
    is_company = n.get("kind") in ("company", "school", "showcase")
    pg = await inspect_profile("linkedin", n.get("url") or url)
    base = [_chk("company_page", "Company page (not a personal profile)",
                 "pass" if is_company else "warn", n.get("kind") or "", 2)]
    if pg["blocked"]:
        return _result("linkedin", url, "limited", "Public page (blocked)", {"slug": n.get("handle")},
                       base + [_chk("followers", "Followers", "unknown",
                                    f"LinkedIn returned HTTP {pg['status']} to our server", 3)],
                       ["LinkedIn blocks most server requests; follower data unavailable."])
    m = pg.get("metrics") or {}
    about = pg.get("og_description") or ""
    site_dom = H.domain_of(biz.get("website_url"))
    checks = base + [
        _chk("followers", "Followers", _tier(m.get("followers"), 1000, 200),
             _fmt(m.get("followers")) if m.get("followers") is not None else "Not shown", 3),
        _chk("about", "About section", "pass" if len(about) >= 80 else "warn",
             about[:150], 1),
        _chk("name", "Page name matches business",
             "pass" if H.name_similarity(biz.get("name") or "", pg.get("display_name") or "") >= 0.6 else "warn",
             pg.get("display_name") or "", 1),
        _chk("website", "Website mentioned",
             "unknown" if not site_dom else "pass" if site_dom in (pg.get("html") or "").lower() else "warn",
             site_dom or "", 1),
    ]
    return _result("linkedin", url, "analysed", "Public page metadata",
                   {"name": pg.get("display_name"), "followers": m.get("followers"),
                    "employees_on_linkedin": m.get("employees_on_linkedin"), "about": about[:300]},
                   checks)


# ---------------------------------------------------------------------------
# NAP consistency
# ---------------------------------------------------------------------------

def analyse_consistency(biz: dict, results: dict, ctx: dict) -> dict:
    gbp = results.get("google_business", {}).get("metrics") or {}
    web = results.get("website", {}).get("metrics") or {}
    rows = [
        {"source": "Approved profile", "name": biz.get("name"), "phone": biz.get("phone"),
         "address": biz.get("address")},
    ]
    if gbp:
        rows.append({"source": "Google Business Profile", "name": gbp.get("name"),
                     "phone": gbp.get("phone"), "address": gbp.get("address")})
    if web:
        rows.append({"source": "Website", "name": web.get("title"),
                     "phone": ", ".join(web.get("phones") or []) or None,
                     "address": web.get("address")})
    checks = []
    ref_phone = biz.get("phone") or gbp.get("phone")
    if ref_phone:
        others = [(r["source"], r["phone"]) for r in rows[1:] if r.get("phone")]
        mism = [s for s, p in others
                if not any(H.phones_match(ref_phone, x) for x in str(p).split(","))]
        checks.append(_chk("phone", "Same phone everywhere",
                           "unknown" if not others else "pass" if not mism else "fail",
                           "Mismatch on: " + ", ".join(mism) if mism else f"{ref_phone}", 3))
    else:
        checks.append(_chk("phone", "Same phone everywhere", "fail", "No phone number approved", 3))
    ref_addr = biz.get("address") or gbp.get("address")
    if ref_addr:
        comps = [(r["source"], H.addresses_match(ref_addr, r.get("address")))
                 for r in rows[1:] if r.get("address")]
        mism = [s for s, ok in comps if ok is False]
        checks.append(_chk("address", "Same address everywhere",
                           "unknown" if not comps or all(ok is None for _, ok in comps)
                           else "pass" if not mism else "fail",
                           "Mismatch on: " + ", ".join(mism) if mism else "", 3))
    else:
        checks.append(_chk("address", "Same address everywhere", "fail", "No address approved", 3))
    if gbp.get("name"):
        sim = H.name_similarity(biz.get("name") or "", gbp["name"])
        checks.append(_chk("name", "Google listing uses the business name",
                           "pass" if sim >= 0.8 else "warn", gbp["name"], 2))
    return {"platform": "consistency", "label": LABELS["consistency"], "rows": rows,
            "checks": checks, "score": _score(checks)}


# ---------------------------------------------------------------------------
# AI analysis
# ---------------------------------------------------------------------------

AI_SYSTEM = (
    "You are a senior digital-marketing analyst for small and local businesses. "
    "Analyse this business's online presence using ONLY the facts provided "
    "(platform metrics, pass/warn/fail checks, recent Google reviews). Rules:\n"
    "- Never invent numbers, followers, reviews, awards or features that are not in the data.\n"
    "- If a platform's status is 'limited' or 'not_provided', say what is missing and recommend "
    "how to fix it (connect the account, create/claim the profile) instead of guessing.\n"
    "- Be specific to the business's category and city; avoid generic advice.\n"
    "- Recommendations must be concrete actions a small team can do this month.\n"
    "Return ONLY JSON with exactly this shape:\n"
    "{\"headline\": str, \"summary\": str (3-5 sentences), "
    "\"overall_assessment\": \"strong\"|\"fair\"|\"weak\", "
    "\"platforms\": {<platform>: {\"verdict\": str, \"strengths\": [str], \"gaps\": [str], "
    "\"recommendations\": [{\"action\": str, \"why\": str, \"impact\": \"high\"|\"medium\"|\"low\", "
    "\"effort\": \"low\"|\"medium\"|\"high\"}]}}, "
    "\"consistency_findings\": [str], "
    "\"review_insights\": {\"positive_themes\": [str], \"negative_themes\": [str], \"reply_tip\": str}, "
    "\"priority_actions\": [{\"action\": str, \"platform\": str, \"why\": str, "
    "\"impact\": \"high\"|\"medium\"|\"low\", \"effort\": \"low\"|\"medium\"|\"high\"}] (max 6, most important first), "
    "\"content_ideas\": [str] (3-5 post ideas), \"data_gaps\": [str]}\n"
    "Platform keys: website, google_business, instagram, facebook, linkedin."
)


def _compact_for_ai(biz: dict, results: dict, consistency: dict) -> dict:
    plats = {}
    for p in PLATFORMS:
        r = results.get(p) or {}
        metrics = {k: v for k, v in (r.get("metrics") or {}).items()
                   if k not in ("recent_reviews", "hours", "socials_linked") and v not in (None, "", [])}
        plats[p] = {
            "status": r.get("status"), "source": r.get("source"), "score": r.get("score"),
            "url": r.get("url"), "metrics": metrics,
            "checks": [{"label": c["label"], "status": c["status"], "detail": c["detail"][:160]}
                       for c in r.get("checks") or []],
            "notes": r.get("notes") or [],
        }
    gbp_reviews = ((results.get("google_business") or {}).get("metrics") or {}).get("recent_reviews") or []
    return {
        "business": {"name": biz.get("name"), "city": biz.get("city"),
                     "category": biz.get("business_category") or biz.get("category"),
                     "description": biz.get("business_description")},
        "platforms": plats,
        "consistency": {"rows": consistency.get("rows"),
                        "checks": [{"label": c["label"], "status": c["status"], "detail": c["detail"]}
                                   for c in consistency.get("checks") or []]},
        "recent_google_reviews": [{"rating": r.get("rating"), "text": (r.get("text") or "")[:400],
                                   "when": r.get("relative_time")} for r in gbp_reviews],
    }


def _as_list(v, n: int = 8) -> list:
    return [x for x in v if x][:n] if isinstance(v, list) else []


def _str_list(v, n: int = 8, ln: int = 300) -> list[str]:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list):
        return []
    return [str(x)[:ln] for x in v if isinstance(x, (str, int, float)) and str(x).strip()][:n]


def _enum(v, allowed: tuple, default: Optional[str] = None) -> Optional[str]:
    v = str(v or "").lower().strip()
    return v if v in allowed else default


def _action(a) -> Optional[dict]:
    if not isinstance(a, dict) or not isinstance(a.get("action"), (str, int, float)):
        return None
    out = {"action": str(a["action"])[:300],
           "why": str(a.get("why") or "")[:300] if isinstance(a.get("why"), (str, int, float)) else "",
           "impact": _enum(a.get("impact"), ("high", "medium", "low"), "medium"),
           "effort": _enum(a.get("effort"), ("low", "medium", "high"), "medium")}
    plat = a.get("platform")
    if plat in PLATFORMS:
        out["platform"] = plat
    return out


def _sanitize_ai(data: dict) -> dict:
    """Coerce LLM output into exactly the shape the UI renders."""
    ri = data.get("review_insights") if isinstance(data.get("review_insights"), dict) else {}
    out = {
        "headline": str(data.get("headline") or "")[:200],
        "summary": str(data.get("summary") or "")[:1500],
        "overall_assessment": _enum(data.get("overall_assessment"), ("strong", "fair", "weak"), "fair"),
        "platforms": {},
        "consistency_findings": _str_list(data.get("consistency_findings")),
        "review_insights": {
            "positive_themes": _str_list(ri.get("positive_themes"), 5),
            "negative_themes": _str_list(ri.get("negative_themes"), 5),
            "reply_tip": str(ri.get("reply_tip") or "")[:400] if isinstance(ri.get("reply_tip"), str) else "",
        },
        "priority_actions": [a for a in (_action(x) for x in (data.get("priority_actions") or [])
                                         if isinstance(data.get("priority_actions"), list)) if a][:6],
        "content_ideas": _str_list(data.get("content_ideas"), 6),
        "data_gaps": _str_list(data.get("data_gaps")),
    }
    plats = data.get("platforms") if isinstance(data.get("platforms"), dict) else {}
    for p, v in plats.items():
        if p not in PLATFORMS or not isinstance(v, dict):
            continue
        recs = v.get("recommendations") if isinstance(v.get("recommendations"), list) else []
        out["platforms"][p] = {
            "verdict": str(v.get("verdict") or "")[:400] if isinstance(v.get("verdict"), str) else "",
            "strengths": _str_list(v.get("strengths"), 5),
            "gaps": _str_list(v.get("gaps"), 5),
            "recommendations": [a for a in (_action(r) for r in recs) if a][:5],
        }
    return out


def fallback_analysis(biz: dict, results: dict, consistency: dict) -> dict:
    """Deterministic analysis from failed checks (used when the LLM is unavailable)."""
    actions = []
    platforms = {}
    for p in PLATFORMS:
        r = results.get(p) or {}
        fails = [c for c in r.get("checks") or [] if c["status"] == "fail"]
        warns = [c for c in r.get("checks") or [] if c["status"] == "warn"]
        passes = [c for c in r.get("checks") or [] if c["status"] == "pass"]
        platforms[p] = {
            "verdict": ("Not set up yet." if r.get("status") == "not_provided" else
                        "Limited data available." if r.get("status") == "limited" else
                        f"Score {r.get('score')}/100."),
            "strengths": [c["label"] for c in passes][:4],
            "gaps": [f"{c['label']}: {c['detail']}" if c["detail"] else c["label"]
                     for c in fails + warns][:5],
            "recommendations": [{"action": f"Fix: {c['label']}", "why": c["detail"],
                                 "impact": "high" if c["weight"] >= 3 else "medium",
                                 "effort": "low"} for c in fails[:3]],
        }
        for c in fails:
            actions.append((c["weight"] * WEIGHTS[p], {
                "action": f"{LABELS[p]}: fix “{c['label']}”", "platform": p,
                "why": c["detail"] or "Failing check", "impact": "high" if c["weight"] >= 3 else "medium",
                "effort": "low"}))
    actions.sort(key=lambda x: -x[0])
    found = sum(1 for p in PLATFORMS if (results.get(p) or {}).get("status") != "not_provided")
    return {
        "headline": f"{found} of {len(PLATFORMS)} online profiles found — see the top fixes below.",
        "summary": ("This analysis was generated from the automated checks because the AI model "
                    "was unavailable. Fix the failing checks in priority order."),
        "overall_assessment": "fair",
        "platforms": platforms,
        "consistency_findings": [f"{c['label']}: {c['detail']}" for c in consistency.get("checks") or []
                                 if c["status"] == "fail"],
        "review_insights": {},
        "priority_actions": [a for _, a in actions[:6]],
        "content_ideas": [],
        "data_gaps": [f"{LABELS[p]}: {', '.join(results[p].get('notes') or ['limited data'])}"
                      for p in PLATFORMS if (results.get(p) or {}).get("status") == "limited"],
    }


async def ai_analysis(biz: dict, results: dict, consistency: dict) -> tuple[dict, str]:
    if not llm_available():
        return fallback_analysis(biz, results, consistency), "rules"
    from llm_client import LlmChat, UserMessage
    try:
        chat = LlmChat(session_id=f"presence-{new_id('ai')}", system_message=AI_SYSTEM)
        resp = await asyncio.wait_for(chat.send_message(UserMessage(
            text=json.dumps(_compact_for_ai(biz, results, consistency), default=str))), timeout=90)
        data = _extract_json(resp)
        if isinstance(data, dict) and (data.get("summary") or data.get("platforms")):
            return _sanitize_ai(data), "llm"
    except Exception as exc:
        logger.warning("presence ai analysis failed: %s", exc)
    return fallback_analysis(biz, results, consistency), "rules"


# ---------------------------------------------------------------------------
# Job orchestration
# ---------------------------------------------------------------------------

def overall_score(results: dict) -> Optional[int]:
    num = den = 0.0
    for p in PLATFORMS:
        r = results.get(p) or {}
        if r.get("status") == "not_provided":
            num += 0
            den += WEIGHTS[p] * (0.5 if p == "linkedin" else 1)
        elif r.get("score") is not None:
            num += r["score"] * WEIGHTS[p]
            den += WEIGHTS[p]
    return int(round(num / den)) if den else None


async def _set_step(aid: str, key: str, status: str, error: Optional[str] = None) -> None:
    upd = {"steps.$.status": status}
    if error:
        upd["steps.$.error"] = error[:200]
    await db.presence_analyses.update_one({"id": aid, "steps.key": key}, {"$set": upd})


async def _step(aid: str, key: str, coro):
    await _set_step(aid, key, "running")
    try:
        res = await coro
        await _set_step(aid, key, "done")
        return res
    except Exception as exc:
        logger.exception("presence step %s failed", key)
        await _set_step(aid, key, "failed", str(exc))
        if key in PLATFORMS:
            return _result(key, None, "error", "Analysis error", {}, [], [str(exc)[:200]])
        return None


async def _run(aid: str, tenant_id: str, business_id: str, run_audit_after: bool) -> None:
    try:
        biz = await db.businesses.find_one({"tenant_id": tenant_id, "id": business_id}, {"_id": 0})
        if not biz:
            raise RuntimeError("business_not_found")
        ctx: dict = {
            "city": biz.get("city"),
            "country": default_country() or None,
            "approved": {p: biz.get(FIELD_OF[p]) for p in PLATFORMS},
        }
        results: dict = {}
        # GBP first: its phone/address feed the website + consistency checks.
        results["google_business"] = await _step(aid, "google_business",
                                                 analyse_google_business(biz, ctx))
        web, ig, fb, li = await asyncio.gather(
            _step(aid, "website", analyse_website(biz, ctx)),
            _step(aid, "instagram", analyse_instagram(biz, ctx)),
            _step(aid, "facebook", analyse_facebook(biz, ctx)),
            _step(aid, "linkedin", analyse_linkedin(biz, ctx)),
        )
        results.update({"website": web, "instagram": ig, "facebook": fb, "linkedin": li})
        await _set_step(aid, "consistency", "running")
        consistency = analyse_consistency(biz, results, ctx)
        await _set_step(aid, "consistency", "done")
        await db.presence_analyses.update_one({"id": aid}, {"$set": {
            "platforms": results, "consistency": consistency,
            "overall_score": overall_score(results), "stage": "ai"}})
        await _set_step(aid, "ai", "running")
        ai, ai_source = await ai_analysis(biz, results, consistency)
        await _set_step(aid, "ai", "done")
        if ctx.get("place_id") and not biz.get("google_place_id"):
            await db.businesses.update_one({"id": business_id, "tenant_id": tenant_id},
                                           {"$set": {"google_place_id": ctx["place_id"]}})
        found = sum(1 for p in PLATFORMS if results[p].get("status") != "not_provided")
        await db.presence_analyses.update_one({"id": aid}, {"$set": {
            "ai": ai, "ai_source": ai_source, "stage": "audit" if run_audit_after else "done",
            "coverage": {"found": found, "total": len(PLATFORMS)}}})
        if run_audit_after:
            await _set_step(aid, "audit", "running")
            try:
                from audit import run_audit
                await asyncio.wait_for(run_audit(tenant_id, business_id), timeout=180)
                await _set_step(aid, "audit", "done")
            except Exception as exc:
                logger.warning("post-presence audit failed: %s", exc)
                await _set_step(aid, "audit", "failed", str(exc) or "timeout")
        await db.presence_analyses.update_one({"id": aid}, {"$set": {
            "status": "done", "stage": "done", "finished_at": utcnow().isoformat()}})
    except Exception as exc:
        logger.exception("presence analysis %s failed", aid)
        await db.presence_analyses.update_one({"id": aid}, {"$set": {
            "status": "failed", "stage": "failed", "error": str(exc)[:300],
            "finished_at": utcnow().isoformat()}})


async def start_analysis(tenant_id: str, business_id: str, triggered_by: str = "user",
                         run_audit_after: bool = False) -> dict:
    cutoff = (utcnow() - timedelta(minutes=10)).isoformat()
    running = await db.presence_analyses.find_one(
        {"tenant_id": tenant_id, "business_id": business_id, "status": "running",
         "created_at": {"$gte": cutoff}}, {"_id": 0}, sort=[("created_at", -1)])
    if running:
        return running
    steps = [{"key": k, "label": LABELS[k], "status": "pending"}
             for k in ("google_business", "website", "instagram", "facebook", "linkedin",
                       "consistency", "ai")]
    if run_audit_after:
        steps.append({"key": "audit", "label": LABELS["audit"], "status": "pending"})
    doc = {"id": new_id("pres"), "tenant_id": tenant_id, "business_id": business_id,
           "status": "running", "stage": "collecting", "steps": steps,
           "triggered_by": triggered_by, "created_at": utcnow().isoformat(),
           "platforms": {}, "consistency": None, "ai": None, "overall_score": None}
    await db.presence_analyses.insert_one(dict(doc))
    task = asyncio.create_task(_run(doc["id"], tenant_id, business_id, run_audit_after))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)
    return doc


async def latest_analysis(tenant_id: str, business_id: str) -> Optional[dict]:
    return await db.presence_analyses.find_one(
        {"tenant_id": tenant_id, "business_id": business_id}, {"_id": 0},
        sort=[("created_at", -1)])


async def get_analysis(tenant_id: str, analysis_id: str) -> Optional[dict]:
    return await db.presence_analyses.find_one({"tenant_id": tenant_id, "id": analysis_id},
                                               {"_id": 0})


async def mark_interrupted() -> None:
    """On startup: analyses left 'running' by a restart can never finish."""
    await db.presence_analyses.update_many(
        {"status": "running"},
        {"$set": {"status": "failed", "stage": "failed",
                  "error": "Server restarted during the analysis — run it again."}})
