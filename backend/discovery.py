"""Business presence discovery (v3).

Input: company name + city + optional short description.
Output: for each field (website, Google Business Profile, Instagram, Facebook,
LinkedIn, phone, address, category, description, logo) a primary value, a
confidence level, the evidence behind it, and up to 3 alternatives the user
can pick from during approval.

How a handle gets identified (strongest signal first):
  1. Linked from the business's own website (anchors, footer, JSON-LD sameAs,
     Google Maps embeds) — the website itself is confirmed via Google Places
     and/or a name match on the page.
  2. Google Places / Maps listing (GBP URL, phone, address, website).
  3. Google knowledge panel (via search API).
  4. Platform-restricted web search ("name city site:instagram.com"), scored
     on handle/title similarity, city mention and description keywords.
  5. Public profile page check (profile name matches, profile links back to
     the website, follower counts).
  6. An LLM check that may only PICK among the candidates found above (or
     reject all of them) — it can never introduce a URL.

Nothing is persisted here; the user approves fields on the onboarding screen.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from typing import Optional
from urllib.parse import unquote, urljoin, urlparse

from bs4 import BeautifulSoup

import handles as H
from presence_providers import (
    country as default_country,
    maps_places,
    providers_status,
    search_web,
)
from search import (
    fetch_page,
    nominatim_search,
    parse_page,
    probe_url,
    wikidata_entity,
    wikipedia_lookup,
)

logger = logging.getLogger("locallift.discovery")

FIELDS = ("website", "google_business", "instagram", "facebook", "linkedin",
          "phone", "address", "category", "description", "logo")
HANDLE_FIELDS = ("website", "google_business", "instagram", "facebook", "linkedin")
SOCIAL_FIELDS = ("instagram", "facebook", "linkedin")

CONF_HIGH = "HIGH"
CONF_MEDIUM = "MEDIUM"
CONF_LOW = "LOW"

SCORE_HIGH = 75
SCORE_MEDIUM = 45
SCORE_MIN = 25

PLATFORM_DOMAIN = {"instagram": "instagram.com", "facebook": "facebook.com",
                   "linkedin": "linkedin.com/company"}


# ---------------------------------------------------------------------------
# Compat shims (audit.py / server.py import these)
# ---------------------------------------------------------------------------

async def _fetch_meta(url: str) -> dict:
    page = await fetch_page(url)
    parsed = parse_page(page.get("html", ""), page.get("final_url", url))
    return {
        "reachable": page["ok"],
        "html_length": len(page.get("html", "") or ""),
        "title": parsed.get("title"),
        "description": parsed.get("description"),
        "og_title": parsed.get("og_title"),
        "has_viewport": parsed.get("has_viewport", False),
        "has_schema": parsed.get("has_schema", False),
        "final_url": page.get("final_url", url),
    }


def _extract_json(text: str):
    if not text:
        return None
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\s*|\s*```$", "", text)
    m = re.search(r"\{[\s\S]*\}|\[[\s\S]*\]", text)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


def llm_available() -> bool:
    return bool(os.environ.get("LLM_API_KEY") or os.environ.get("EMERGENT_LLM_KEY"))


# ---------------------------------------------------------------------------
# Evidence board
# ---------------------------------------------------------------------------

def _confidence(score: float) -> Optional[str]:
    if score >= SCORE_HIGH:
        return CONF_HIGH
    if score >= SCORE_MEDIUM:
        return CONF_MEDIUM
    if score >= SCORE_MIN:
        return CONF_LOW
    return None


class Board:
    """Collects candidates per field and the signals (evidence) behind them."""

    def __init__(self) -> None:
        self.c: dict[str, dict[str, dict]] = {f: {} for f in FIELDS}

    @staticmethod
    def _key(field: str, value: str) -> str:
        if field == "phone":
            return H.phone_key(value) or str(value)
        if field == "website":
            return H.website_key(value)
        if field == "google_business":
            n = H.normalize_google_business(value) or {}
            if n.get("place_id"):
                return "pid:" + n["place_id"]
            if n.get("cid"):
                return "cid:" + n["cid"]
        return str(value).rstrip("/").lower()

    def add(self, field: str, value: Optional[str], *, code: str, label: str,
            points: float, kind: str, source_url: Optional[str] = None,
            title: Optional[str] = None, snippet: Optional[str] = None,
            meta: Optional[dict] = None) -> Optional[dict]:
        if not value:
            return None
        key = self._key(field, value)
        if not key:
            return None
        if field == "google_business" and key not in self.c[field]:
            # Same listing known under its other id (place_id vs cid)?
            n = H.normalize_google_business(value) or {}
            for k, existing in self.c[field].items():
                em = existing["meta"]
                if (n.get("place_id") and n["place_id"] == em.get("place_id")) or \
                   (n.get("cid") and n["cid"] == em.get("cid")):
                    key = k
                    break
        cand = self.c[field].get(key)
        if cand is None:
            cand = {"value": value, "signals": {}, "kinds": [], "title": None,
                    "snippet": None, "meta": {}, "source_url": source_url}
            self.c[field][key] = cand
        elif field == "website" and str(value).startswith("https://") \
                and str(cand["value"]).startswith("http://"):
            cand["value"] = value  # prefer the https form
        sig = cand["signals"].get(code)
        if sig is None or abs(points) > abs(sig["points"]):
            cand["signals"][code] = {"label": label, "points": round(points, 1)}
        if kind and kind not in cand["kinds"]:
            cand["kinds"].append(kind)
        if title and not cand["title"]:
            cand["title"] = title
        if snippet and not cand["snippet"]:
            cand["snippet"] = snippet
        if source_url and not cand.get("source_url"):
            cand["source_url"] = source_url
        if meta:
            for k, v in meta.items():
                if v is not None and cand["meta"].get(k) is None:
                    cand["meta"][k] = v
        return cand

    def get(self, field: str, value: str) -> Optional[dict]:
        return self.c[field].get(self._key(field, value))

    @staticmethod
    def score(cand: dict) -> float:
        return sum(s["points"] for s in cand["signals"].values())

    def ranked(self, field: str, min_score: float = -999) -> list[dict]:
        items = [c for c in self.c[field].values() if self.score(c) >= min_score]
        return sorted(items, key=lambda c: -self.score(c))


def _rank_points(position: Optional[int]) -> int:
    p = position or 10
    return 18 if p <= 3 else 12 if p <= 6 else 6


SOCIAL_TITLE_SUFFIX = re.compile(
    r"\s*(\(@[^)]*\))?\s*[•|·\-–—:]+\s*(instagram( photos and videos)?|facebook|"
    r"linkedin|reels?|photos.*|home)\s*$", re.I)


def _clean_social_title(title: str) -> str:
    t = title or ""
    for _ in range(3):
        t2 = SOCIAL_TITLE_SUFFIX.sub("", t).strip()
        if t2 == t:
            break
        t = t2
    return t


# ---------------------------------------------------------------------------
# Website crawl → linked handles / NAP
# ---------------------------------------------------------------------------

CONTACT_HINTS = re.compile(r"contact|about|reach|location|find-?us|visit|connect|branches",
                           re.I)
TYPE_HINTS = ("organization", "localbusiness", "business", "store", "restaurant",
              "clinic", "medical", "dentist", "physician", "hospital", "hotel",
              "realestate", "agency", "service", "shop", "school", "corporation")


def _ld_entities(soup: BeautifulSoup) -> list[dict]:
    out: list[dict] = []
    for tag in soup.find_all("script", attrs={"type": re.compile("ld\\+json", re.I)}):
        try:
            data = json.loads(tag.string or tag.get_text() or "{}")
        except Exception:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            e = stack.pop()
            if isinstance(e, list):
                stack.extend(e)
                continue
            if not isinstance(e, dict):
                continue
            if isinstance(e.get("@graph"), list):
                stack.extend(e["@graph"])
            out.append(e)
    return out


def _ld_address(addr) -> Optional[str]:
    if isinstance(addr, list) and addr:
        addr = addr[0]
    if isinstance(addr, dict):
        parts = [addr.get("streetAddress"), addr.get("addressLocality"),
                 addr.get("addressRegion"), addr.get("postalCode")]
        country = addr.get("addressCountry")
        if isinstance(country, dict):
            country = country.get("name")
        parts.append(country)
        s = ", ".join(str(p).strip() for p in parts if p)
        return s or None
    if isinstance(addr, str) and addr.strip():
        return addr.strip()
    return None


def extract_presence(html: str, base_url: str) -> dict:
    """Pull every handle / contact signal out of one HTML page."""
    soup = BeautifulSoup(html or "", "lxml")
    base_dom = H.domain_of(base_url)
    found: dict = {"instagram": [], "facebook": [], "linkedin": [],
                   "google_business": [], "tel_phones": [], "whatsapp": [],
                   "emails": [], "contact_links": []}

    def push(key: str, val) -> None:
        if val and val not in found[key]:
            found[key].append(val)

    refs: list[tuple[str, str]] = []
    for a in soup.find_all("a", href=True):
        refs.append((a["href"], a.get_text(" ", strip=True)[:60]))
    for t in soup.find_all("iframe", src=True):
        refs.append((t["src"], ""))
    for href, text in refs:
        href = (href or "").strip()
        low = href.lower()
        if low.startswith("tel:"):
            push("tel_phones", unquote(href.split(":", 1)[1]).strip())
            continue
        if low.startswith("mailto:"):
            push("emails", href.split(":", 1)[1].split("?")[0].strip().lower())
            continue
        try:
            full = urljoin(base_url, href)
        except Exception:
            continue
        if re.search(r"wa\.me/|whatsapp\.com/send", full, re.I):
            m = re.search(r"wa\.me/(\d{7,15})|phone=(\d{7,15})", full)
            if m:
                push("whatsapp", "+" + (m.group(1) or m.group(2)))
            continue
        field = H.classify(full)
        if field:
            n = H.normalize(field, full)
            if n:
                push(field, n["url"])
            continue
        if (H.domain_of(full) == base_dom
                and (CONTACT_HINTS.search(urlparse(full).path)
                     or CONTACT_HINTS.search(text or ""))):
            clean = full.split("#")[0]
            if clean.rstrip("/") != base_url.rstrip("/"):
                push("contact_links", clean)

    # Footers rendered by JS frameworks often only exist in inline scripts.
    for m in re.finditer(r"https?://(?:www\.)?instagram\.com/[A-Za-z0-9._]{2,30}/?", html or ""):
        n = H.normalize_instagram(m.group(0))
        if n:
            push("instagram", n["url"])
    for m in re.finditer(r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/company/[A-Za-z0-9\-_.%]{2,100}/?",
                         html or ""):
        n = H.normalize_linkedin(m.group(0))
        if n:
            push("linkedin", n["url"])

    ld_name = ld_phone = ld_address = ld_logo = ld_desc = None
    for e in _ld_entities(soup):
        t = e.get("@type")
        t = " ".join(t) if isinstance(t, list) else str(t or "")
        if not any(x in t.lower() for x in TYPE_HINTS):
            continue
        ld_name = ld_name or e.get("name")
        if not ld_phone and e.get("telephone"):
            tel = e["telephone"]
            ld_phone = str(tel[0] if isinstance(tel, list) and tel else tel)
        ld_address = ld_address or _ld_address(e.get("address"))
        logo = e.get("logo") or e.get("image")
        if isinstance(logo, list) and logo:
            logo = logo[0]
        if isinstance(logo, dict):
            logo = logo.get("url") or logo.get("contentUrl")
        if isinstance(logo, str) and not ld_logo:
            ld_logo = urljoin(base_url, logo)
        ld_desc = ld_desc or e.get("description")
        same_as = e.get("sameAs") or []
        if isinstance(same_as, str):
            same_as = [same_as]
        for u in list(same_as) + [e.get("hasMap")]:
            if not isinstance(u, str):
                continue
            field = H.classify(u)
            if field:
                n = H.normalize(field, u)
                if n:
                    push(field, n["url"])

    try:
        parsed = parse_page(html, base_url)
    except Exception as exc:  # malformed markup must never break discovery
        logger.warning("parse_page failed for %s: %s", base_url, exc)
        parsed = {}
    if ld_name is not None and not isinstance(ld_name, str):
        ld_name = str(ld_name)
    og_image = None
    tag = soup.find("meta", attrs={"property": re.compile("^og:image$", re.I)})
    if tag and tag.get("content"):
        og_image = urljoin(base_url, tag["content"])
    text = soup.get_text(" ", strip=True)
    text_phones = [p for p in (parsed.get("phones") or []) if p not in found["tel_phones"]]
    return {
        **found,
        "title": parsed.get("title"),
        "og_site_name": parsed.get("og_site_name"),
        "schema_name": ld_name or parsed.get("schema_name"),
        "description": parsed.get("description") or (ld_desc[:300] if isinstance(ld_desc, str) else None),
        "ld_phone": ld_phone,
        "text_phones": text_phones[:3],
        "address": ld_address or parsed.get("address"),
        "logo": ld_logo or og_image,
        "has_schema": parsed.get("has_schema"),
        "has_viewport": parsed.get("has_viewport"),
        "text_sample": text[:4000],
        "emails": list(dict.fromkeys(found["emails"] + (parsed.get("emails") or [])))[:5],
    }


def _merge_presence(a: dict, b: dict) -> dict:
    out = dict(a)
    for k in ("instagram", "facebook", "linkedin", "google_business", "tel_phones",
              "whatsapp", "emails", "text_phones"):
        out[k] = list(dict.fromkeys((a.get(k) or []) + (b.get(k) or [])))
    for k in ("ld_phone", "address", "logo", "schema_name", "description"):
        out[k] = a.get(k) or b.get(k)
    out["text_sample"] = ((a.get("text_sample") or "") + " " + (b.get("text_sample") or ""))[:8000]
    return out


async def crawl_site(url: str, max_extra: int = 2, keep_html: bool = False) -> dict:
    t0 = time.monotonic()
    page = await fetch_page(url)
    res = {"url": url, "final_url": page.get("final_url", url), "ok": page["ok"],
           "status": page["status"], "presence": {},
           "load_ms": int((time.monotonic() - t0) * 1000), "error": page.get("error")}
    if keep_html:
        res["html"] = page.get("html", "")
    if not page["ok"]:
        return res
    try:
        pres = extract_presence(page["html"], page["final_url"])
    except Exception as exc:
        logger.warning("extract_presence failed for %s: %s", url, exc)
        res["presence"] = {}
        return res
    extra = pres.get("contact_links", [])[:max_extra]
    if extra:
        pages = await asyncio.gather(*[fetch_page(u) for u in extra], return_exceptions=True)
        for p in pages:
            if isinstance(p, dict) and p.get("ok"):
                try:
                    pres = _merge_presence(pres, extract_presence(p["html"], p["final_url"]))
                except Exception as exc:
                    logger.warning("extract_presence failed for %s: %s", p.get("final_url"), exc)
    res["presence"] = pres
    return res


# ---------------------------------------------------------------------------
# Public profile page check
# ---------------------------------------------------------------------------

async def inspect_profile(platform: str, url: str) -> dict:
    page = await fetch_page(url)
    out = {"url": url, "status": page["status"], "reachable": page["ok"],
           "blocked": True, "display_name": None, "og_description": None,
           "metrics": {}, "html": ""}
    if not page["ok"]:
        return out
    soup = BeautifulSoup(page["html"], "lxml")

    def meta(prop: str) -> Optional[str]:
        t = soup.find("meta", attrs={"property": re.compile(f"^{prop}$", re.I)}) \
            or soup.find("meta", attrs={"name": re.compile(f"^{prop}$", re.I)})
        return t.get("content").strip() if t and t.get("content") else None

    title = soup.title.get_text(strip=True) if soup.title else ""
    og_title = meta("og:title") or ""
    og_desc = meta("og:description") or meta("description") or ""
    if H.looks_like_login_wall(title, og_title, platform):
        return out
    out["blocked"] = False
    out["display_name"] = _clean_social_title(og_title or title)
    out["og_description"] = og_desc
    if platform == "instagram":
        out["metrics"] = H.parse_instagram_meta(og_desc)
        if out["metrics"].get("display_name"):
            out["display_name"] = out["metrics"]["display_name"]
    elif platform == "facebook":
        out["metrics"] = H.parse_facebook_meta(og_desc)
    elif platform == "linkedin":
        out["metrics"] = H.parse_linkedin_meta(og_desc)
    out["html"] = page["html"][:200000]
    return out


# ---------------------------------------------------------------------------
# LLM check — may only choose among candidates
# ---------------------------------------------------------------------------

AI_SYSTEM = (
    "You verify which online profiles belong to one specific business. You get "
    "the business name, city, an optional description, any already-confirmed "
    "facts, and for each platform a numbered list of candidate profiles with "
    "search titles, snippets and evidence. For each platform pick the index of "
    "the candidate that is this business's OWN official profile, or null if "
    "none clearly is.\nRules:\n"
    "- Never invent, edit or combine URLs. Only choose from the given indices.\n"
    "- A different business with a similar name, a different city or branch "
    "(when a city is given), an employee's personal profile, a fan page, a "
    "news article or a directory listing is NOT a match.\n"
    "- Evidence such as 'Linked from the official website' is very strong.\n"
    "Return ONLY JSON: {\"<platform>\": {\"choice\": <int or null>, "
    "\"confidence\": \"high\"|\"medium\"|\"low\", \"reason\": \"<max 20 words>\"}}"
)


async def _ai_check(name: str, city: Optional[str], description: Optional[str],
                    board: Board, fields: list[str]) -> dict:
    from llm_client import LlmChat, UserMessage

    def top_value(f: str) -> Optional[str]:
        r = board.ranked(f, SCORE_MIN)
        return r[0]["value"] if r else None

    payload: dict = {
        "business": {"name": name, "city": city, "description": description,
                     "website": top_value("website"), "phone": top_value("phone"),
                     "address": top_value("address"), "category": top_value("category")},
        "platforms": {},
    }
    index: dict[str, list[dict]] = {}
    for f in fields:
        cands = board.ranked(f, 10)[:4]
        if not cands:
            continue
        index[f] = cands
        payload["platforms"][f] = [{
            "i": i,
            "url": c["value"],
            "title": (c.get("title") or "")[:140],
            "snippet": (c.get("snippet") or "")[:240],
            "evidence": [s["label"] for s in c["signals"].values() if s["points"] > 0][:6],
            "profile": {k: c["meta"].get(k) for k in ("display_name", "followers", "address", "rating")
                        if c["meta"].get(k) is not None},
        } for i, c in enumerate(cands)]
    if not payload["platforms"]:
        return {}
    chat = LlmChat(session_id=f"discovery-{int(time.time() * 1000)}", system_message=AI_SYSTEM)
    resp = await chat.send_message(UserMessage(text=json.dumps(payload)))
    data = _extract_json(resp)
    if not isinstance(data, dict):
        return {}
    applied: dict = {}
    for f, verdict in data.items():
        if f not in index or not isinstance(verdict, dict):
            continue
        cands = index[f]
        choice = verdict.get("choice")
        conf = str(verdict.get("confidence") or "low").lower()
        reason = str(verdict.get("reason") or "")[:160]
        if isinstance(choice, int) and 0 <= choice < len(cands):
            pts = {"high": 25, "medium": 15}.get(conf, 8)
            cands[choice]["signals"]["ai_check"] = {
                "label": f"AI check: {reason}" if reason else "AI check agrees", "points": pts}
            for i, c in enumerate(cands):
                if i != choice and "website_link" not in c["signals"]:
                    c["signals"]["ai_check"] = {"label": "AI check preferred another profile",
                                                "points": -10}
            applied[f] = {"choice": cands[choice]["value"], "confidence": conf, "reason": reason}
        elif choice is None:
            pen = {"high": -35, "medium": -20}.get(conf, -8)
            for c in cands:
                if "website_link" not in c["signals"] and "places" not in c["signals"]:
                    c["signals"]["ai_check"] = {
                        "label": f"AI check: {reason}" if reason else "AI check: not this business",
                        "points": pen}
            applied[f] = {"choice": None, "confidence": conf, "reason": reason}
    return applied


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

def _safe(res, default):
    return default if isinstance(res, Exception) or res is None else res


async def discover_business(name: str, city: Optional[str] = None,
                            description: Optional[str] = None) -> dict:
    t0 = time.monotonic()
    name = (name or "").strip()
    city = (city or "").strip() or None
    description = (description or "").strip() or None
    prov = providers_status()
    out: dict = {
        "query": name, "city": city, "description": description,
        "sources_used": [], "providers": prov, "warnings": list(prov["warnings"]),
        "candidates": [], "primary_index": None, "fields": {}, "status": "ok",
        "ai_check": {"used": False, "verdicts": {}}, "extras": {},
    }
    if not name:
        out["status"] = "not_found"
        return out

    q_base = f"{name} {city}" if city else name
    board = Board()
    sources: set[str] = set()

    # ---------------- Stage A: parallel lookups ----------------
    jobs = {
        "maps": maps_places(q_base),
        "general": search_web(q_base, 10),
        "instagram": search_web(f"{q_base} site:instagram.com", 10),
        "facebook": search_web(f"{q_base} site:facebook.com", 10),
        "linkedin": search_web(f"{name} site:linkedin.com/company", 10),
        "osm": nominatim_search(name, city, limit=5),
        "wiki": wikipedia_lookup(name),
    }
    raw = dict(zip(jobs.keys(), await asyncio.gather(*jobs.values(), return_exceptions=True)))
    maps = _safe(raw["maps"], {"places": [], "provider": None, "error": "request_failed"})
    general = _safe(raw["general"], {"provider": None, "results": [], "knowledge_graph": None})
    social_search = {p: _safe(raw[p], {"provider": None, "results": []}) for p in SOCIAL_FIELDS}
    osm_rows = _safe(raw["osm"], [])
    wiki = _safe(raw["wiki"], None)

    # Second chance for platforms with nothing usable (brand-level search)
    retry = [p for p in SOCIAL_FIELDS
             if not any(H.normalize(p, r["url"]) for r in social_search[p]["results"])]
    if retry:
        alt_q = {p: (f"{name} site:{PLATFORM_DOMAIN[p]}" if p != "linkedin"
                     else f"{q_base} linkedin") for p in retry}
        more = await asyncio.gather(*[search_web(q, 10) for q in alt_q.values()],
                                    return_exceptions=True)
        for p, res in zip(alt_q.keys(), more):
            res = _safe(res, None)
            if res and res.get("results"):
                social_search[p] = res

    search_provider = general.get("provider") or prov["search_provider"]
    any_results = bool(general.get("results")) or any(
        s.get("results") for s in social_search.values())
    if prov["search_provider"] != "scrape" and search_provider == "scrape":
        out["warnings"].append(
            f"The {prov['search_provider']} search API request failed (check the key and "
            "remaining credits) — fell back to free search scraping.")
    if any_results:
        sources.add(f"web_search:{search_provider}")
    elif search_provider == "scrape" and prov["search_provider"] == "scrape":
        out["warnings"].append(
            "Web search returned nothing — the free search fallback is probably "
            "blocked from this server. Add SERPER_API_KEY for reliable handle detection.")

    # ---------------- Stage B: Google Maps / Places ----------------
    if maps.get("error") and maps["error"] != "not_configured":
        out["warnings"].append(
            f"Google Maps lookup failed ({maps['error']}). Check the API key and "
            "that “Places API (New)” is enabled in Google Cloud.")
    scored_places = []
    for p in maps.get("places") or []:
        sim = H.name_similarity(name, p.get("name") or "")
        cm = H.city_mentioned(city, p.get("address"), p.get("city"))
        kw = H.keyword_overlap(description, p.get("category"), " ".join(p.get("types") or []),
                               p.get("name"))
        s = sim * 60 + (20 if cm else 0) + kw * 10 + (5 if p.get("website") else 0)
        if city and not cm:
            s -= 20
        scored_places.append({"score": s, "sim": sim, "city": cm, "place": p})
    scored_places.sort(key=lambda x: -x["score"])
    good_places = [x for x in scored_places if x["sim"] >= 0.5 and (x["city"] or not city)]
    place_country = None
    if good_places:
        sources.add(maps.get("provider") or "maps")
        place_country = good_places[0]["place"].get("country_code")
    phone_cc = place_country or default_country() or None

    for idx, gp in enumerate(good_places[:3]):
        p = gp["place"]
        w = 1.0 if idx == 0 else 0.55
        lbl = f"Google Maps listing “{p.get('name')}”"
        gbp_url = None
        if p.get("place_id") and str(p["place_id"]).startswith("ChIJ"):
            gbp_url = f"https://www.google.com/maps/place/?q=place_id:{p['place_id']}"
        elif p.get("maps_url"):
            n = H.normalize_google_business(p["maps_url"])
            gbp_url = n["url"] if n else p["maps_url"]
        cid = p.get("cid") or (H.normalize_google_business(p.get("maps_url") or "") or {}).get("cid")
        meta = {"place_id": p.get("place_id"), "cid": cid, "rating": p.get("rating"),
                "review_count": p.get("review_count"), "display_name": p.get("name"),
                "address": p.get("address"), "maps_url": p.get("maps_url")}
        c = board.add("google_business", gbp_url, code="places", label=lbl, points=55 * w,
                      kind="places", title=p.get("name"), snippet=p.get("address"), meta=meta)
        if c:
            c["signals"]["name_match"] = {"label": f"Name match {round(gp['sim'] * 100)}%",
                                          "points": round(gp["sim"] * 25, 1)}
            if gp["city"]:
                c["signals"]["city_match"] = {"label": f"Located in {city}", "points": 12}
        # A listing that matches the name exactly in the right city is itself
        # strong proof for its NAP fields.
        nap = (50 + 25 * gp["sim"] + (5 if gp["city"] else 0)) * w
        site = H.normalize_website(p.get("website") or "")
        if site:
            board.add("website", site["url"], code="places",
                      label="Website listed on the Google Business Profile",
                      points=nap - 5, kind="places", meta={"domain": site["domain"]})
        ph = H.normalize_phone(p.get("phone"), p.get("country_code") or phone_cc)
        board.add("phone", ph, code="places", label="Phone on the Google Business Profile",
                  points=nap, kind="places")
        board.add("address", p.get("address"), code="places",
                  label="Address on the Google Business Profile", points=nap, kind="places")
        board.add("category", p.get("category"), code="places",
                  label="Primary category on Google", points=nap - 5, kind="places")

    if len(good_places) >= 2:
        for i, gp in enumerate(good_places[:5]):
            p = gp["place"]
            out["candidates"].append({
                "rank": i, "source": maps.get("provider"),
                "url": p.get("maps_url"),
                "google_business": (f"https://www.google.com/maps/place/?q=place_id:{p['place_id']}"
                                    if p.get("place_id") else p.get("maps_url")),
                "place_id": p.get("place_id"),
                "website": p.get("website"),
                "headline": p.get("name"),
                "snippet": p.get("address"),
                "phone": H.normalize_phone(p.get("phone"), p.get("country_code") or phone_cc),
                "address": p.get("address"),
                "category": p.get("category"),
                "rating": p.get("rating"),
                "review_count": p.get("review_count"),
                "socials": {},
                "confidence": CONF_HIGH if gp["score"] >= 70 else CONF_MEDIUM,
                "reasons": [f"Google Maps · name match {round(gp['sim'] * 100)}%"]
                           + ([f"in {city}"] if gp["city"] else []),
            })
        top, second = good_places[0]["score"], good_places[1]["score"]
        out["primary_index"] = 0 if top - second >= 15 else None

    # ---------------- Stage C: general search + knowledge panel ----------------
    kg = general.get("knowledge_graph") or {}
    if kg and H.name_similarity(name, kg.get("title") or "") >= 0.6:
        sources.add("knowledge_panel")
        attrs = kg.get("attributes") or {}

        def attr(*keys):
            for k in keys:
                for ak, av in attrs.items():
                    if ak.lower().startswith(k):
                        return av
            return None

        site = H.normalize_website(kg.get("website") or "")
        if site:
            board.add("website", site["url"], code="knowledge_graph",
                      label="Website in Google's knowledge panel", points=45, kind="kg")
        ph = H.normalize_phone(kg.get("phone") or attr("phone"), phone_cc)
        board.add("phone", ph, code="knowledge_graph", label="Phone in Google's knowledge panel",
                  points=40, kind="kg")
        board.add("address", kg.get("address") or attr("address"), code="knowledge_graph",
                  label="Address in Google's knowledge panel", points=40, kind="kg")
        board.add("category", kg.get("type"), code="knowledge_graph",
                  label="Type in Google's knowledge panel", points=40, kind="kg")
        if kg.get("description"):
            board.add("description", kg["description"][:400], code="knowledge_graph",
                      label="Google knowledge panel description", points=30, kind="kg")
        urls = [pr.get("link") for pr in (kg.get("profiles") or []) if isinstance(pr, dict)]
        urls += [v for v in kg.values() if isinstance(v, str) and v.startswith("http")]
        for u in urls:
            f = H.classify(u or "")
            n = H.normalize(f, u) if f else None
            if n:
                board.add(f, n["url"], code="knowledge_graph",
                          label="Profile listed in Google's knowledge panel", points=45, kind="kg",
                          meta={"handle": n.get("handle")})

    for r in general.get("results") or []:
        url = r.get("url") or ""
        f = H.classify(url)
        if f in SOCIAL_FIELDS:
            _add_social_search(board, f, r, name, city, description, "general search")
            continue
        if f == "google_business":
            n = H.normalize_google_business(url)
            if n:
                board.add("google_business", n["url"], code="search_rank",
                          label=f"Google Maps link in search results (#{r.get('position')})",
                          points=_rank_points(r.get("position")) + 10, kind="search",
                          title=r.get("title"), snippet=r.get("snippet"),
                          meta={"place_id": n.get("place_id"), "cid": n.get("cid")})
            continue
        site = H.normalize_website(url)
        if not site:
            continue
        dom_root = site["domain"].split(".")[0]
        sim = max(H.handle_similarity(name, dom_root),
                  H.name_similarity(name, r.get("title") or ""))
        if sim < 0.35:
            continue
        c = board.add("website", site["url"], code="search_rank",
                      label=f"Search result #{r.get('position')} for “{q_base}”",
                      points=_rank_points(r.get("position")), kind="search",
                      title=r.get("title"), snippet=r.get("snippet"),
                      meta={"domain": site["domain"]})
        if c:
            c["signals"]["name_match"] = {"label": f"Domain/title matches the name ({round(sim * 100)}%)",
                                          "points": round(sim * 35, 1)}
            if H.city_mentioned(city, r.get("title"), r.get("snippet")):
                c["signals"]["city_match"] = {"label": f"Mentions {city}", "points": 8}

    for p in SOCIAL_FIELDS:
        for r in social_search[p].get("results") or []:
            if H.classify(r.get("url") or "") == p:
                _add_social_search(board, p, r, name, city, description,
                                   f"{PLATFORM_DOMAIN[p].split('/')[0]} search")

    # ---------------- Stage D: OpenStreetMap + Wikidata ----------------
    for row in osm_rows[:5]:
        if H.name_similarity(name, row.get("name") or "") < 0.6:
            continue
        if city and not H.city_mentioned(city, row.get("display_name"), row.get("city")):
            continue
        sources.add("openstreetmap")
        site = H.normalize_website(row.get("website") or "")
        if site:
            board.add("website", site["url"], code="osm", label="Website on OpenStreetMap",
                      points=25, kind="osm")
        board.add("phone", H.normalize_phone(row.get("phone"), phone_cc), code="osm",
                  label="Phone on OpenStreetMap", points=25, kind="osm")
        board.add("address", row.get("display_name"), code="osm",
                  label="Address on OpenStreetMap", points=20, kind="osm")
        for f in ("instagram", "facebook"):
            n = H.normalize(f, row.get(f) or "")
            if n:
                board.add(f, n["url"], code="osm", label=f"{f.title()} tag on OpenStreetMap",
                          points=30, kind="osm")

    if wiki and H.name_similarity(name, wiki.get("title") or "") >= 0.85 and (
            not city or H.city_mentioned(city, wiki.get("extract"))
            or H.keyword_overlap(description, wiki.get("extract")) >= 0.3):
        wd = {}
        if wiki.get("wikidata_qid"):
            try:
                wd = await wikidata_entity(wiki["wikidata_qid"])
            except Exception:
                wd = {}
        if wd:
            sources.add("wikidata")
        site = H.normalize_website(wd.get("website") or "")
        if site:
            board.add("website", site["url"], code="wikidata", label="Official website on Wikidata",
                      points=40, kind="wikidata")
        for f in SOCIAL_FIELDS:
            n = H.normalize(f, wd.get(f) or "")
            if n:
                board.add(f, n["url"], code="wikidata", label=f"{f.title()} on Wikidata",
                          points=40, kind="wikidata")
        if wiki.get("extract"):
            board.add("description", wiki["extract"][:400], code="wikipedia",
                      label="Wikipedia summary", points=25, kind="wikipedia")
        if wd.get("logo"):
            board.add("logo", wd["logo"], code="wikidata", label="Logo on Wikidata",
                      points=30, kind="wikidata")

    # ---------------- Stage E: crawl the website candidates ----------------
    site_cands = board.ranked("website", 15)[:2]
    crawls: list[dict] = []
    if site_cands:
        try:
            crawls = await asyncio.wait_for(
                asyncio.gather(*[crawl_site(c["value"]) for c in site_cands],
                               return_exceptions=True), timeout=20)
        except asyncio.TimeoutError:
            crawls = []
        crawls = [c if isinstance(c, dict) else
                  {"ok": False, "status": 0, "final_url": cand["value"], "presence": {}}
                  for cand, c in zip(site_cands, crawls)]
    gbp_top = board.ranked("google_business", SCORE_MIN)
    gbp_top_meta = gbp_top[0]["meta"] if gbp_top else {}
    phone_top = board.ranked("phone", SCORE_MIN)
    for cand, crawl in zip(site_cands, crawls):
        cand["meta"]["crawl"] = {"ok": crawl["ok"], "status": crawl["status"],
                                 "final_url": crawl["final_url"]}
        if not crawl["ok"]:
            cand["signals"]["unreachable"] = {"label": f"Website didn't load (HTTP {crawl['status']})",
                                              "points": -20}
            continue
        pres = crawl["presence"]
        cand["meta"]["presence"] = pres
        brand = " ".join(x for x in (pres.get("schema_name"), pres.get("og_site_name"),
                                     pres.get("title")) if x)
        sim = H.name_similarity(name, brand)
        if sim >= 0.6:
            cand["signals"]["site_identity"] = {
                "label": "Website title/brand matches the business name", "points": 25}
        elif sim < 0.35:
            cand["signals"]["site_identity"] = {
                "label": "Website title doesn't mention the business name", "points": -15}
        site_phones = [H.normalize_phone(x, phone_cc) for x in
                       (pres.get("tel_phones") or []) + [pres.get("ld_phone")]
                       + (pres.get("text_phones") or []) + (pres.get("whatsapp") or [])]
        if phone_top and any(H.phones_match(phone_top[0]["value"], x) for x in site_phones if x):
            cand["signals"]["phone_match"] = {"label": "Same phone as the Google listing", "points": 20}
        if gbp_top_meta:
            for g in pres.get("google_business") or []:
                n = H.normalize_google_business(g) or {}
                if (n.get("place_id") and n["place_id"] == gbp_top_meta.get("place_id")) or \
                   (n.get("cid") and n["cid"] == gbp_top_meta.get("cid")):
                    cand["signals"]["links_gbp"] = {"label": "Website links to the same Google listing",
                                                    "points": 20}
        if H.city_mentioned(city, pres.get("address"), pres.get("text_sample")):
            cand["signals"]["city_match"] = {"label": f"Website mentions {city}", "points": 10}
        kw = H.keyword_overlap(description, pres.get("title"), pres.get("description"),
                               pres.get("text_sample"))
        if kw:
            cand["signals"]["desc_match"] = {"label": "Website matches your description",
                                             "points": round(kw * 12, 1)}

    site_rank = board.ranked("website", SCORE_MIN)
    winner = site_rank[0] if site_rank else None
    if winner and winner["meta"].get("presence"):
        sources.add("official_website")
        pres = winner["meta"]["presence"]
        dom = H.domain_of(winner["value"])
        strong = Board.score(winner) >= SCORE_MEDIUM
        for f in SOCIAL_FIELDS:
            for u in pres.get(f) or []:
                n = H.normalize(f, u)
                if not n:
                    continue
                c = board.add(f, n["url"], code="website_link", label=f"Linked from {dom}",
                              points=60 if strong else 35, kind="website",
                              meta={"handle": n.get("handle"), "kind": n.get("kind")})
                if c and "name_match" not in c["signals"]:
                    hs = H.handle_similarity(name, n.get("handle") or "")
                    c["signals"]["name_match"] = {"label": f"Handle matches the name ({round(hs * 100)}%)",
                                                  "points": round(hs * 20, 1)}
                if f == "linkedin" and n.get("kind") == "person" and c:
                    c["signals"]["person_profile"] = {
                        "label": "Personal LinkedIn profile, not a company page", "points": -15}
        for g in pres.get("google_business") or []:
            n = H.normalize_google_business(g)
            if not n or n.get("kind") != "place":
                continue
            # Board.add merges with an existing listing that shares its place_id/cid.
            board.add("google_business", n["url"], code="website_link",
                      label=f"Google Maps link on {dom}", points=50 if strong else 30,
                      kind="website", meta={"place_id": n.get("place_id"), "cid": n.get("cid")})
        for tel in pres.get("tel_phones") or []:
            board.add("phone", H.normalize_phone(tel, phone_cc), code="website",
                      label=f"Click-to-call number on {dom}", points=45 if strong else 25,
                      kind="website")
        if pres.get("ld_phone"):
            board.add("phone", H.normalize_phone(pres["ld_phone"], phone_cc), code="website_schema",
                      label=f"Phone in {dom} structured data", points=45 if strong else 25,
                      kind="website")
        for tel in pres.get("text_phones") or []:
            board.add("phone", H.normalize_phone(tel, phone_cc), code="website_text",
                      label=f"Number printed on {dom}", points=25, kind="website")
        for wa in pres.get("whatsapp") or []:
            board.add("phone", H.normalize_phone(wa, phone_cc), code="whatsapp",
                      label=f"WhatsApp number on {dom}", points=30, kind="website")
        if pres.get("address"):
            board.add("address", pres["address"], code="website",
                      label=f"Address in {dom} structured data", points=45, kind="website")
        if pres.get("description"):
            board.add("description", pres["description"][:400], code="website",
                      label=f"Meta description on {dom}", points=40, kind="website")
        if pres.get("logo"):
            board.add("logo", pres["logo"], code="website", label=f"Logo from {dom}",
                      points=45, kind="website")
        out["extras"]["emails"] = pres.get("emails") or []

    if description:
        board.add("description", description, code="user", label="Provided by you",
                  points=100, kind="user")

    # ---------------- Stage F: public profile checks ----------------
    winner_dom = H.domain_of(winner["value"]) if winner else ""
    checks = []
    for f in SOCIAL_FIELDS:
        for c in board.ranked(f, 15)[:2]:
            checks.append((f, c))
    if checks:
        try:
            pages = await asyncio.wait_for(
                asyncio.gather(*[inspect_profile(f, c["value"]) for f, c in checks],
                               return_exceptions=True), timeout=14)
        except asyncio.TimeoutError:
            pages = []
        for (f, c), pg in zip(checks, pages):
            if isinstance(pg, Exception) or not pg:
                continue
            c["meta"]["profile_check"] = {"blocked": pg["blocked"], "status": pg["status"]}
            if pg["blocked"]:
                continue
            sources.add("profile_pages")
            for k, v in (pg.get("metrics") or {}).items():
                c["meta"].setdefault(k, v)
            dn = pg.get("display_name") or ""
            if dn:
                c["meta"].setdefault("display_name", dn)
                s = H.name_similarity(name, dn)
                if s >= 0.6:
                    c["signals"]["profile_verified"] = {
                        "label": f"Profile name “{dn[:60]}” matches", "points": 15}
                elif s < 0.3:
                    c["signals"]["profile_verified"] = {
                        "label": f"Profile name “{dn[:60]}” doesn't match", "points": -15}
            if winner_dom and winner_dom in (pg.get("html") or "").lower():
                c["signals"]["bio_links_website"] = {
                    "label": f"Profile links to {winner_dom}", "points": 35}
            if H.city_mentioned(city, pg.get("og_description")):
                c["signals"].setdefault("city_match", {"label": f"Profile mentions {city}",
                                                       "points": 8})

    # ---------------- Stage G: AI check on ambiguous handles ----------------
    ambiguous = [f for f in HANDLE_FIELDS if _is_ambiguous(board, f)]
    if ambiguous and llm_available():
        try:
            verdicts = await asyncio.wait_for(
                _ai_check(name, city, description, board, ambiguous), timeout=25)
            if verdicts:
                out["ai_check"] = {"used": True, "verdicts": verdicts}
                sources.add("ai_check")
        except Exception as exc:  # timeout / LLM error → evidence scores stand alone
            logger.warning("discovery ai check skipped: %s", exc)

    # ---------------- Stage H: finalise ----------------
    _merge_same_addresses(board)
    for f in FIELDS:
        for c in board.c[f].values():
            kinds = [k for k in c["kinds"] if k != "user"]
            if len(set(kinds)) >= 2 and "agreement" not in c["signals"]:
                c["signals"]["agreement"] = {
                    "label": f"Confirmed by {len(set(kinds))} independent sources", "points": 15}
        out["fields"][f] = _field_output(board, f)

    contact = ("website", "google_business", "instagram", "facebook", "linkedin",
               "phone", "address")
    if not any(out["fields"][f]["value"] for f in contact):
        out["status"] = "not_found"
    if out["fields"]["google_business"]["value"]:
        out["place_id"] = out["fields"]["google_business"]["meta"].get("place_id")
    out["sources_used"] = sorted(sources)
    out["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
    return out


def _add_social_search(board: Board, field: str, r: dict, name: str,
                       city: Optional[str], description: Optional[str], where: str) -> None:
    n = H.normalize(field, r.get("url") or "")
    if not n:
        return
    title = r.get("title") or ""
    snippet = r.get("snippet") or ""
    hs = H.handle_similarity(name, n.get("handle") or "")
    ts = H.name_similarity(name, _clean_social_title(title))
    sim = max(hs, ts)
    c = board.add(field, n["url"], code="search_rank",
                  label=f"#{r.get('position')} in {where}",
                  points=_rank_points(r.get("position")), kind="search",
                  title=title, snippet=snippet,
                  meta={"handle": n.get("handle"), "kind": n.get("kind")})
    if not c:
        return
    prev = c["signals"].get("name_match", {}).get("points", -1)
    pts = round(sim * 35, 1)
    if pts > prev:
        c["signals"]["name_match"] = {"label": f"Name match {round(sim * 100)}%", "points": pts}
    if c["signals"]["name_match"]["points"] < 0.45 * 35:
        c["signals"]["weak_name"] = {"label": "Name doesn't clearly match", "points": -25}
    else:
        c["signals"].pop("weak_name", None)
    if H.city_mentioned(city, title, snippet):
        c["signals"]["city_match"] = {"label": f"Mentions {city}", "points": 12}
    kw = H.keyword_overlap(description, title, snippet)
    if kw:
        c["signals"]["desc_match"] = {"label": "Matches your description",
                                      "points": round(kw * 12, 1)}
    if field == "linkedin" and n.get("kind") == "person":
        c["signals"]["person_profile"] = {
            "label": "Personal LinkedIn profile, not a company page", "points": -15}


def _merge_same_addresses(board: Board) -> None:
    """Google's formatted address and the website's schema address are usually
    the same place written differently — fold them into one candidate."""
    ranked = board.ranked("address")
    keys = {id(c): k for k, c in board.c["address"].items()}
    for i, keep in enumerate(ranked):
        if id(keep) not in keys:
            continue
        for other in ranked[i + 1:]:
            if id(other) not in keys:
                continue
            if H.addresses_match(keep["value"], other["value"]):
                for code, sig in other["signals"].items():
                    cur = keep["signals"].get(code)
                    if cur is None or sig["points"] > cur["points"]:
                        keep["signals"][code] = sig
                for k in other["kinds"]:
                    if k not in keep["kinds"]:
                        keep["kinds"].append(k)
                board.c["address"].pop(keys.pop(id(other)), None)


def _is_ambiguous(board: Board, field: str) -> bool:
    ranked = board.ranked(field, 10)
    if not ranked:
        return False
    top = ranked[0]
    top_s = Board.score(top)
    if ("website_link" in top["signals"] or "places" in top["signals"]) and top_s >= SCORE_HIGH:
        return False
    if top_s >= 85 and (len(ranked) == 1 or top_s - Board.score(ranked[1]) >= 20):
        return False
    return True


def _field_output(board: Board, field: str) -> dict:
    ranked = board.ranked(field, SCORE_MIN)

    def pack(c: dict) -> dict:
        s = Board.score(c)
        sigs = sorted(c["signals"].values(), key=lambda x: -x["points"])
        pos = [x["label"] for x in sigs if x["points"] > 0]
        neg = [x["label"] for x in sigs if x["points"] < 0]
        meta = {k: v for k, v in c["meta"].items() if k not in ("presence", "crawl")}
        return {"value": c["value"], "confidence": _confidence(s), "score": int(round(min(s, 100))),
                "evidence": pos[:6], "warnings": neg[:3], "title": c.get("title"),
                "snippet": c.get("snippet"), "meta": meta}

    if not ranked:
        return {"value": None, "confidence": None, "status": "not_found", "score": 0,
                "reason": "Not found in any source.", "evidence": [], "warnings": [],
                "source_url": None, "alternatives": [], "meta": {}}
    top = pack(ranked[0])
    top.update({
        "status": "discovered",
        "reason": " · ".join(top["evidence"][:3]) or "Weak match — please check",
        "source_url": ranked[0].get("source_url"),
        "alternatives": [pack(c) for c in ranked[1:4]],
    })
    return top


# ---------------------------------------------------------------------------
# Re-search one field (onboarding "search again" button)
# ---------------------------------------------------------------------------

async def refine_field(name: str, city: Optional[str], field: str,
                       exclude_urls: Optional[list[str]] = None,
                       feedback: Optional[str] = None,
                       description: Optional[str] = None) -> dict:
    exclude = {str(u).rstrip("/").lower() for u in (exclude_urls or [])}
    extra = f" {feedback.strip()}" if feedback and feedback.strip() else ""
    q_base = f"{name} {city or ''}".strip()
    options: list[dict] = []

    def keep(url: str) -> bool:
        return url.rstrip("/").lower() not in exclude and not any(
            o["url"].rstrip("/").lower() == url.rstrip("/").lower() for o in options)

    if field == "google_business":
        res = await maps_places(f"{name}{extra} {city or ''}".strip())
        for p in res.get("places") or []:
            url = (f"https://www.google.com/maps/place/?q=place_id:{p['place_id']}"
                   if p.get("place_id") else p.get("maps_url"))
            if not url or not keep(url):
                continue
            rating = f" · ★ {p['rating']} ({p.get('review_count') or 0})" if p.get("rating") else ""
            options.append({"url": url, "title": p.get("name") or url,
                            "snippet": f"{p.get('address') or ''}{rating}",
                            "name_match": round(H.name_similarity(name, p.get("name") or ""), 2),
                            "place_id": p.get("place_id"), "phone": p.get("phone"),
                            "website": p.get("website"), "address": p.get("address")})
        if not options:
            sr = await search_web(f"{q_base}{extra} google maps", 10)
            for r in sr.get("results") or []:
                n = H.normalize_google_business(r["url"])
                if n and keep(n["url"]):
                    options.append({"url": n["url"], "title": r.get("title"),
                                    "snippet": r.get("snippet"),
                                    "name_match": round(H.name_similarity(name, r.get("title") or ""), 2)})
        provider = res.get("provider")
    elif field == "website":
        sr = await search_web(f"{q_base}{extra} official website", 10)
        provider = sr.get("provider")
        for r in sr.get("results") or []:
            site = H.normalize_website(r["url"])
            if not site or not keep(site["url"]):
                continue
            sim = max(H.handle_similarity(name, site["domain"].split(".")[0]),
                      H.name_similarity(name, r.get("title") or ""))
            options.append({"url": site["url"], "title": r.get("title"),
                            "snippet": r.get("snippet"), "name_match": round(sim, 2)})
    elif field in SOCIAL_FIELDS:
        dom = PLATFORM_DOMAIN[field]
        queries = [f"{q_base}{extra} site:{dom}", f"{name}{extra} site:{dom}"]
        results = await asyncio.gather(*[search_web(q, 10) for q in queries])
        provider = results[0].get("provider")
        for sr in results:
            for r in sr.get("results") or []:
                n = H.normalize(field, r["url"])
                if not n or not keep(n["url"]):
                    continue
                sim = max(H.handle_similarity(name, n.get("handle") or ""),
                          H.name_similarity(name, _clean_social_title(r.get("title") or "")))
                city_hit = H.city_mentioned(city, r.get("title"), r.get("snippet"))
                options.append({"url": n["url"], "title": r.get("title"),
                                "snippet": r.get("snippet"), "handle": n.get("handle"),
                                "name_match": round(min(1.0, sim + (0.1 if city_hit else 0)), 2)})
    else:
        return {"field": field, "options": [], "status": "unsupported_refine"}
    options.sort(key=lambda o: -(o.get("name_match") or 0))
    return {"field": field, "options": options[:6], "provider": provider,
            "status": "ok" if options else "not_found"}


# ---------------------------------------------------------------------------
# Verify a manually pasted URL
# ---------------------------------------------------------------------------

async def verify_url(url: str, field: str, name: str) -> dict:
    url = (url or "").strip()
    if field in HANDLE_FIELDS:
        n = H.normalize(field, url)
        if not n:
            return {"url": url, "field": field, "ok": False, "status": 0,
                    "host_matches": False, "final_url": url,
                    "error": f"not_a_valid_{field}_url"}
        target = n["url"] if field != "google_business" else n.get("original") or n["url"]
    else:
        n = None
        target = url if url.startswith(("http://", "https://")) else "https://" + url
    probe = await probe_url(target)
    result = {"url": url, "field": field, "ok": probe["ok"], "status": probe["status"],
              "final_url": probe.get("final_url", target), "host_matches": True}
    if field in SOCIAL_FIELDS:
        result["final_url"] = n["url"]
        result["handle"] = n.get("handle")
        if probe["status"] in (0, 401, 403, 429, 999) or 300 <= probe["status"] < 400:
            # Social networks block servers; the URL shape is valid, identity unverified.
            result["ok"] = True
            result["unverified"] = True
    if field == "google_business":
        fn = H.normalize_google_business(probe.get("final_url") or "") or n
        result["final_url"] = fn["url"]
        result["place_id"] = fn.get("place_id") or n.get("place_id")
        if not probe["ok"]:
            result["ok"] = True
            result["unverified"] = True
    if field == "website" and probe["ok"]:
        page = await fetch_page(target)
        pres = extract_presence(page.get("html", ""), page.get("final_url", target)) if page["ok"] else {}
        brand = " ".join(x for x in (pres.get("schema_name"), pres.get("og_site_name"),
                                     pres.get("title")) if x)
        result["name_match"] = round(H.name_similarity(name, brand), 2)
        result["title"] = pres.get("title")
        result["extracted"] = {
            "phone": (pres.get("tel_phones") or [pres.get("ld_phone")])[0] if pres else None,
            "address": pres.get("address"),
            "socials": {f: (pres.get(f) or [None])[0] for f in SOCIAL_FIELDS if pres.get(f)},
            "google_business": (pres.get("google_business") or [None])[0] if pres else None,
            "description": pres.get("description"),
        }
    return result
