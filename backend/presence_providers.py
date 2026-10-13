"""Data providers for business discovery + presence analysis.

All providers are optional and configured by env vars. When a key is missing
the provider is skipped and reported in `providers_status()` so the UI can tell
the user exactly why a field could not be found (honesty-first).

    GOOGLE_PLACES_API_KEY   Google Places API (New) — GBP, phone, address,
                            website, rating, reviews, hours, photos.
                            (GOOGLE_MAPS_API_KEY is accepted as an alias.)
    SERPER_API_KEY          serper.dev — Google web results + Maps places.
    SERPAPI_API_KEY         serpapi.com — Google web results (alternative).
    BRAVE_SEARCH_API_KEY    Brave Search API (alternative).
    DISCOVERY_COUNTRY       ISO-2 country bias, e.g. IN (optional).

Without any search key we fall back to the legacy DuckDuckGo/Bing HTML
scraper in search.py, which is frequently blocked from datacenter IPs.
"""
from __future__ import annotations

import logging
import os
import re
from typing import Optional

import httpx

from search import _cache_get, _cache_set, web_search as scrape_web_search

logger = logging.getLogger("locallift.providers")

PLACES_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
PLACES_DETAILS_URL = "https://places.googleapis.com/v1/places/{place_id}"

PLACES_SEARCH_FIELDS = ",".join([
    "places.id", "places.displayName", "places.formattedAddress",
    "places.nationalPhoneNumber", "places.internationalPhoneNumber",
    "places.websiteUri", "places.googleMapsUri", "places.rating",
    "places.userRatingCount", "places.primaryTypeDisplayName",
    "places.types", "places.businessStatus", "places.location",
    "places.addressComponents",
])

PLACES_DETAILS_FIELDS = ",".join([
    "id", "displayName", "formattedAddress", "nationalPhoneNumber",
    "internationalPhoneNumber", "websiteUri", "googleMapsUri", "rating",
    "userRatingCount", "regularOpeningHours", "businessStatus",
    "primaryTypeDisplayName", "types", "photos", "reviews",
    "editorialSummary", "addressComponents",
])


def _env(name: str, *aliases: str) -> str:
    for n in (name, *aliases):
        v = os.environ.get(n, "").strip()
        if v:
            return v
    return ""


def places_key() -> str:
    return _env("GOOGLE_PLACES_API_KEY", "GOOGLE_MAPS_API_KEY")


def country() -> str:
    return _env("DISCOVERY_COUNTRY").upper()[:2]


def search_provider() -> str:
    if _env("SERPER_API_KEY"):
        return "serper"
    if _env("SERPAPI_API_KEY"):
        return "serpapi"
    if _env("BRAVE_SEARCH_API_KEY"):
        return "brave"
    return "scrape"


def providers_status() -> dict:
    sp = search_provider()
    warnings: list[str] = []
    if not places_key() and sp != "serper":
        warnings.append(
            "Google Business Profile, phone and address lookup is limited: "
            "set GOOGLE_PLACES_API_KEY (or SERPER_API_KEY) on the server.")
    if sp == "scrape":
        warnings.append(
            "No search API key is configured, so social handle search relies "
            "on free search scraping that is often blocked from servers. Set "
            "SERPER_API_KEY (or SERPAPI_API_KEY / BRAVE_SEARCH_API_KEY).")
    return {
        "google_places": bool(places_key()),
        "search_provider": sp,
        "country": country() or None,
        "warnings": warnings,
    }


def _client(timeout: float = 12.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=6.0),
                             follow_redirects=True)


# ---------------------------------------------------------------------------
# Google Places API (New)
# ---------------------------------------------------------------------------

def _place_from_api(p: dict) -> dict:
    loc = p.get("location") or {}
    comps = p.get("addressComponents") or []

    def comp(kind: str) -> Optional[str]:
        for c in comps:
            if kind in (c.get("types") or []):
                return c.get("longText") or c.get("shortText")
        return None

    country_code = None
    for c in comps:
        if "country" in (c.get("types") or []):
            country_code = c.get("shortText")
    return {
        "source": "google_places",
        "place_id": p.get("id"),
        "cid": None,
        "name": (p.get("displayName") or {}).get("text"),
        "address": p.get("formattedAddress"),
        "city": comp("locality") or comp("administrative_area_level_3"),
        "postcode": comp("postal_code"),
        "country_code": country_code,
        "phone": p.get("internationalPhoneNumber") or p.get("nationalPhoneNumber"),
        "national_phone": p.get("nationalPhoneNumber"),
        "website": p.get("websiteUri"),
        "maps_url": p.get("googleMapsUri"),
        "rating": p.get("rating"),
        "review_count": p.get("userRatingCount"),
        "category": (p.get("primaryTypeDisplayName") or {}).get("text"),
        "types": p.get("types") or [],
        "business_status": p.get("businessStatus"),
        "lat": loc.get("latitude"),
        "lng": loc.get("longitude"),
    }


async def google_places_text_search(query: str, page_size: int = 5) -> dict:
    """Returns {"places": [...], "error": str|None}."""
    key = places_key()
    if not key:
        return {"places": [], "error": "not_configured"}
    ck = f"gplaces:{query.lower()}:{page_size}:{country()}"
    hit = _cache_get(ck)
    if hit is not None:
        return hit
    body: dict = {"textQuery": query, "pageSize": page_size, "languageCode": "en"}
    if country():
        body["regionCode"] = country().lower()
    try:
        async with _client() as c:
            r = await c.post(PLACES_SEARCH_URL, json=body, headers={
                "X-Goog-Api-Key": key,
                "X-Goog-FieldMask": PLACES_SEARCH_FIELDS,
            })
        if r.status_code != 200:
            logger.warning("places search %s: %s", r.status_code, r.text[:300])
            return {"places": [], "error": f"http_{r.status_code}"}
        out = {"places": [_place_from_api(p) for p in (r.json().get("places") or [])],
               "error": None}
        _cache_set(ck, out)
        return out
    except Exception as exc:
        logger.warning("places search failed: %s", exc)
        return {"places": [], "error": "request_failed"}


async def google_place_details(place_id: str) -> dict:
    """Returns {"place": {...}|None, "error": str|None} with reviews/hours/photos."""
    key = places_key()
    if not key:
        return {"place": None, "error": "not_configured"}
    if not place_id or not re.fullmatch(r"[A-Za-z0-9_\-]{10,300}", str(place_id)):
        return {"place": None, "error": "no_place_id"}
    ck = f"gplace:{place_id}"
    hit = _cache_get(ck)
    if hit is not None:
        return hit
    try:
        async with _client() as c:
            r = await c.get(PLACES_DETAILS_URL.format(place_id=place_id),
                            params={"languageCode": "en"},
                            headers={"X-Goog-Api-Key": key,
                                     "X-Goog-FieldMask": PLACES_DETAILS_FIELDS})
        if r.status_code != 200:
            logger.warning("place details %s: %s", r.status_code, r.text[:300])
            return {"place": None, "error": f"http_{r.status_code}"}
        raw = r.json()
        place = _place_from_api(raw)
        hours = raw.get("regularOpeningHours") or {}
        place.update({
            "hours": hours.get("weekdayDescriptions") or [],
            "photo_count": len(raw.get("photos") or []),
            "editorial_summary": (raw.get("editorialSummary") or {}).get("text"),
            "reviews": [{
                "rating": rv.get("rating"),
                "text": ((rv.get("text") or rv.get("originalText") or {}).get("text") or "")[:600],
                "author": (rv.get("authorAttribution") or {}).get("displayName"),
                "publish_time": rv.get("publishTime"),
                "relative_time": rv.get("relativePublishTimeDescription"),
            } for rv in (raw.get("reviews") or [])],
        })
        out = {"place": place, "error": None}
        _cache_set(ck, out)
        return out
    except Exception as exc:
        logger.warning("place details failed: %s", exc)
        return {"place": None, "error": "request_failed"}


# ---------------------------------------------------------------------------
# Web search APIs
# ---------------------------------------------------------------------------

async def _serper(endpoint: str, payload: dict) -> Optional[dict]:
    key = _env("SERPER_API_KEY")
    if not key:
        return None
    try:
        async with _client() as c:
            r = await c.post(f"https://google.serper.dev/{endpoint}", json=payload,
                             headers={"X-API-KEY": key,
                                      "Content-Type": "application/json"})
        if r.status_code != 200:
            logger.warning("serper %s %s: %s", endpoint, r.status_code, r.text[:200])
            return None
        return r.json()
    except Exception as exc:
        logger.warning("serper failed: %s", exc)
        return None


async def _serper_search(q: str, num: int) -> Optional[dict]:
    payload: dict = {"q": q, "num": num}
    if country():
        payload["gl"] = country().lower()
    data = await _serper("search", payload)
    if data is None:
        return None
    results = [{"url": o.get("link"), "title": o.get("title") or "",
                "snippet": o.get("snippet") or "", "position": o.get("position") or i + 1}
               for i, o in enumerate(data.get("organic") or []) if o.get("link")]
    kg = data.get("knowledgeGraph") or None
    return {"provider": "serper", "results": results, "knowledge_graph": kg}


async def _serpapi_search(q: str, num: int) -> Optional[dict]:
    key = _env("SERPAPI_API_KEY")
    if not key:
        return None
    params = {"engine": "google", "q": q, "num": num, "api_key": key}
    if country():
        params["gl"] = country().lower()
    try:
        async with _client(20) as c:
            r = await c.get("https://serpapi.com/search.json", params=params)
        if r.status_code != 200:
            logger.warning("serpapi %s: %s", r.status_code, r.text[:200])
            return None
        data = r.json()
    except Exception as exc:
        logger.warning("serpapi failed: %s", exc)
        return None
    results = [{"url": o.get("link"), "title": o.get("title") or "",
                "snippet": o.get("snippet") or "", "position": o.get("position") or i + 1}
               for i, o in enumerate(data.get("organic_results") or []) if o.get("link")]
    return {"provider": "serpapi", "results": results,
            "knowledge_graph": data.get("knowledge_graph") or None}


async def _brave_search(q: str, num: int) -> Optional[dict]:
    key = _env("BRAVE_SEARCH_API_KEY")
    if not key:
        return None
    params: dict = {"q": q, "count": min(num, 20)}
    if country():
        params["country"] = country()
    try:
        async with _client() as c:
            r = await c.get("https://api.search.brave.com/res/v1/web/search",
                            params=params,
                            headers={"X-Subscription-Token": key,
                                     "Accept": "application/json"})
        if r.status_code != 200:
            logger.warning("brave %s: %s", r.status_code, r.text[:200])
            return None
        data = r.json()
    except Exception as exc:
        logger.warning("brave failed: %s", exc)
        return None
    results = [{"url": o.get("url"), "title": o.get("title") or "",
                "snippet": o.get("description") or "", "position": i + 1}
               for i, o in enumerate((data.get("web") or {}).get("results") or [])
               if o.get("url")]
    return {"provider": "brave", "results": results, "knowledge_graph": None}


async def search_web(q: str, num: int = 10) -> dict:
    """Unified web search → {"provider", "results": [{url,title,snippet,position}], "knowledge_graph"}."""
    ck = f"sw:{search_provider()}:{q.lower()}:{num}:{country()}"
    hit = _cache_get(ck)
    if hit is not None:
        return hit
    out = None
    for fn in (_serper_search, _serpapi_search, _brave_search):
        out = await fn(q, num)
        if out is not None:
            break
    if out is None:
        hits = await scrape_web_search(q, limit=num)
        out = {"provider": "scrape",
               "results": [dict(h, position=i + 1) for i, h in enumerate(hits)],
               "knowledge_graph": None}
        # A configured API that just failed must be retried next time, not
        # masked by a cached (usually empty) scrape result.
        if search_provider() != "scrape" or not out["results"]:
            return out
    _cache_set(ck, out)
    return out


async def maps_places(query: str) -> dict:
    """Google Places first; Serper Maps as a fallback. → {"places", "provider", "error"}."""
    google_error = None
    if places_key():
        res = await google_places_text_search(query)
        if res["places"] or not res.get("error"):
            return {"places": res["places"], "provider": "google_places",
                    "error": None}
        google_error = res.get("error")  # e.g. http_403 → API not enabled
    payload: dict = {"q": query}
    if country():
        payload["gl"] = country().lower()
    data = await _serper("places", payload)
    if data is None:
        if google_error:
            return {"places": [], "provider": "google_places",
                    "error": google_error}
        return {"places": [], "provider": None,
                "error": "not_configured" if not _env("SERPER_API_KEY") else "request_failed"}
    places = []
    for p in data.get("places") or []:
        cid = str(p.get("cid") or "") or None
        places.append({
            "source": "serper_maps",
            "place_id": p.get("placeId"),
            "cid": cid,
            "name": p.get("title"),
            "address": p.get("address"),
            "city": None, "postcode": None, "country_code": None,
            "phone": p.get("phoneNumber"),
            "national_phone": p.get("phoneNumber"),
            "website": p.get("website"),
            "maps_url": (f"https://maps.google.com/?cid={cid}" if cid else None),
            "rating": p.get("rating"),
            "review_count": p.get("ratingCount"),
            "category": p.get("category"),
            "types": [],
            "business_status": None,
            "lat": p.get("latitude"),
            "lng": p.get("longitude"),
        })
    return {"places": places, "provider": "serper_maps", "error": None}
