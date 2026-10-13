"""Real web search + multi-source discovery helpers.

Sources (all real, no paid keys):
1. OpenStreetMap Nominatim         — great for local businesses (POI records)
2. Wikipedia + Wikidata            — great for brands (official website + social claims)
3. Direct social handle probing    — HTTP-verifies instagram/facebook/linkedin/twitter slugs
4. Hardened web search             — DDG (cookie-primed) + Bing (redirect unwrap), UA-rotated

Every URL surfaced is fetched with a real HTTP request. 429/blocked responses are
returned honestly as "unverified" — never faked into HIGH confidence.
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from typing import Optional
from urllib.parse import quote, unquote, urlparse, urljoin

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger("locallift.search")

# Contact UA — Nominatim requires a real UA with contact info.
NOMINATIM_UA = "LocalLiftAI/1.0 (contact@locallift.demo)"
WIKIPEDIA_UA = "LocalLiftAI/1.0 (contact@locallift.demo)"

BROWSER_UAS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/121.0.0.0 Safari/537.36",
]


def _ua() -> str:
    return random.choice(BROWSER_UAS)


# ---------------------------------------------------------------------------
# Minimal in-process TTL cache (search results, Nominatim, Wikipedia)
# ---------------------------------------------------------------------------

_cache: dict[str, tuple[float, object]] = {}
CACHE_TTL_S = 900  # 15 minutes


def _cache_get(key: str):
    hit = _cache.get(key)
    if not hit:
        return None
    ts, val = hit
    if time.time() - ts > CACHE_TTL_S:
        _cache.pop(key, None)
        return None
    return val


def _cache_set(key: str, val) -> None:
    _cache[key] = (time.time(), val)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SOCIAL_HOSTS = {
    "instagram": ("instagram.com", "www.instagram.com"),
    "facebook": ("facebook.com", "www.facebook.com", "m.facebook.com"),
    "linkedin": ("linkedin.com", "www.linkedin.com"),
    "twitter": ("twitter.com", "x.com", "www.twitter.com", "www.x.com"),
    "youtube": ("youtube.com", "www.youtube.com"),
    "tiktok": ("tiktok.com", "www.tiktok.com"),
}

SOCIAL_TEMPLATES = {
    "instagram": "https://www.instagram.com/{slug}/",
    "facebook": "https://www.facebook.com/{slug}/",
    "linkedin": "https://www.linkedin.com/company/{slug}/",
    "twitter": "https://twitter.com/{slug}/",
}


def _client(ua: Optional[str] = None) -> httpx.AsyncClient:
    from handles import guarded_client
    return guarded_client(
        timeout=httpx.Timeout(10.0, connect=6.0),
        follow_redirects=True,
        headers={
            "User-Agent": ua or _ua(),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )


# ---------------------------------------------------------------------------
# Nominatim (OpenStreetMap)
# ---------------------------------------------------------------------------

async def nominatim_search(query: str, city: Optional[str] = None,
                            limit: int = 5) -> list[dict]:
    q = f"{query} {city}".strip() if city else query
    key = f"nom:{q.lower()}:{limit}"
    hit = _cache_get(key)
    if hit is not None:
        return hit
    try:
        async with httpx.AsyncClient(
            timeout=10, follow_redirects=True,
            headers={"User-Agent": NOMINATIM_UA,
                      "Accept": "application/json",
                      "Accept-Language": "en"},
        ) as c:
            r = await c.get("https://nominatim.openstreetmap.org/search",
                             params={"q": q, "format": "json",
                                     "limit": limit, "addressdetails": 1,
                                     "extratags": 1, "namedetails": 1})
        if r.status_code != 200:
            _cache_set(key, [])
            return []
        rows = r.json() or []
        out: list[dict] = []
        for row in rows:
            ex = row.get("extratags") or {}
            names = row.get("namedetails") or {}
            addr = row.get("address") or {}
            out.append({
                "name": names.get("name") or row.get("display_name", "").split(",")[0],
                "display_name": row.get("display_name"),
                "website": (ex.get("website") or ex.get("contact:website")
                             or ex.get("url")),
                "phone": (ex.get("phone") or ex.get("contact:phone")
                           or ex.get("contact:mobile")),
                "email": ex.get("email") or ex.get("contact:email"),
                "opening_hours": ex.get("opening_hours"),
                "city": addr.get("city") or addr.get("town") or addr.get("village"),
                "state": addr.get("state"),
                "country": addr.get("country"),
                "lat": row.get("lat"),
                "lon": row.get("lon"),
                "instagram": _maybe_socialize(ex.get("contact:instagram") or ex.get("instagram"), "instagram"),
                "facebook": _maybe_socialize(ex.get("contact:facebook") or ex.get("facebook"), "facebook"),
                "twitter": _maybe_socialize(ex.get("contact:twitter") or ex.get("twitter"), "twitter"),
                "category": row.get("type") or row.get("class"),
                "osm_id": row.get("osm_id"),
            })
        _cache_set(key, out)
        return out
    except Exception as exc:
        logger.warning("nominatim failed: %s", exc)
        return []


def _maybe_socialize(val: Optional[str], kind: str) -> Optional[str]:
    if not val:
        return None
    v = val.strip()
    if v.startswith(("http://", "https://")):
        return v.rstrip("/")
    v = v.lstrip("@").split("/")[0]
    if v:
        tmpl = SOCIAL_TEMPLATES.get(kind)
        return tmpl.format(slug=v).rstrip("/") if tmpl else None
    return None


# ---------------------------------------------------------------------------
# Wikipedia + Wikidata
# ---------------------------------------------------------------------------

async def wikipedia_lookup(name: str) -> Optional[dict]:
    """Returns {title, extract, wikidata_qid} for a name via REST summary."""
    key = f"wiki:{name.lower()}"
    hit = _cache_get(key)
    if hit is not None:
        return hit
    # REST summary — try the exact name
    try:
        async with httpx.AsyncClient(timeout=8, follow_redirects=True,
                                       headers={"User-Agent": WIKIPEDIA_UA}) as c:
            path = quote(name.replace(" ", "_"), safe="")
            r = await c.get(f"https://en.wikipedia.org/api/rest_v1/page/summary/{path}")
        if r.status_code != 200:
            _cache_set(key, None)
            return None
        d = r.json()
        result = {
            "title": d.get("title"),
            "extract": d.get("extract") or "",
            "wikidata_qid": d.get("wikibase_item"),
            "url": (d.get("content_urls") or {}).get("desktop", {}).get("page"),
        }
        _cache_set(key, result)
        return result
    except Exception as exc:
        logger.warning("wikipedia lookup failed: %s", exc)
        _cache_set(key, None)
        return None


WIKIDATA_PROPS = {
    "website": "P856",
    "instagram": "P2003",
    "facebook": "P2013",
    "twitter": "P2002",
    "linkedin": "P4264",
    "youtube": "P2397",
    "tiktok": "P7085",
    "logo": "P154",
    "hq_country": "P17",
    "industry": "P452",
}


async def wikidata_entity(qid: str) -> dict:
    key = f"wd:{qid}"
    hit = _cache_get(key)
    if hit is not None:
        return hit
    try:
        async with httpx.AsyncClient(timeout=8, follow_redirects=True,
                                       headers={"User-Agent": WIKIPEDIA_UA}) as c:
            r = await c.get(f"https://www.wikidata.org/wiki/Special:EntityData/{qid}.json")
        if r.status_code != 200:
            _cache_set(key, {})
            return {}
        ent = r.json().get("entities", {}).get(qid, {})
        claims = ent.get("claims", {})

        def _first(pid: str):
            c = claims.get(pid, [])
            if not c:
                return None
            v = c[0].get("mainsnak", {}).get("datavalue", {}).get("value")
            if isinstance(v, dict):
                return v.get("id") or v.get("text") or v.get("value")
            return v

        out: dict = {}
        for k, pid in WIKIDATA_PROPS.items():
            v = _first(pid)
            if v:
                if k in ("instagram", "facebook", "twitter", "linkedin", "youtube", "tiktok"):
                    out[k] = _maybe_socialize(str(v), k if k != "linkedin" else "linkedin")
                elif k == "logo":
                    out[k] = f"https://commons.wikimedia.org/wiki/Special:FilePath/{v}"
                else:
                    out[k] = str(v)
        _cache_set(key, out)
        return out
    except Exception as exc:
        logger.warning("wikidata entity failed: %s", exc)
        return {}


# ---------------------------------------------------------------------------
# Direct handle probing
# ---------------------------------------------------------------------------

async def probe_social_handle(kind: str, slug: str) -> dict:
    """HTTP-verify a candidate social handle. 429 → 'exists_unverified' (honest)."""
    url = SOCIAL_TEMPLATES.get(kind, "").format(slug=slug).rstrip("/")
    if not url:
        return {"ok": False, "status": 0, "url": None}
    key = f"probe:{url}"
    hit = _cache_get(key)
    if hit is not None:
        return hit
    result = {"url": url, "kind": kind, "slug": slug,
              "ok": False, "status": 0, "state": "not_found"}
    try:
        async with _client() as c:
            r = await c.get(url)
        result["status"] = r.status_code
        if r.status_code == 200:
            html = r.text or ""
            # Verify slug/name is actually in the page (og:title, title, etc.)
            soup = BeautifulSoup(html, "lxml")
            title = (soup.title.get_text() if soup.title else "").lower()
            og = ""
            for m in soup.find_all("meta"):
                p = (m.get("property") or "").lower()
                if p in ("og:title", "og:description", "og:site_name"):
                    og += " " + (m.get("content") or "")
            body = (title + " " + og).lower()
            if slug.lower() in body or slug.lower().replace("_", "") in body.replace("_", ""):
                result["ok"] = True
                result["state"] = "verified"
                result["title"] = title[:150]
            else:
                result["state"] = "reachable_unverified"
        elif r.status_code == 429:
            # Rate-limited by IG/etc. — honest partial signal
            result["state"] = "rate_limited"
        elif r.status_code in (301, 302, 303, 307, 308):
            result["state"] = "redirect"
        elif r.status_code == 404:
            result["state"] = "not_found"
    except Exception as exc:
        result["error"] = str(exc)[:200]
    _cache_set(key, result)
    return result


def generate_slugs(name: str) -> list[str]:
    """Candidate handle slugs from a business name."""
    name = name.strip()
    tokens = [t for t in re.findall(r"[A-Za-z0-9]+", name) if t]
    if not tokens:
        return []
    joined = "".join(tokens).lower()
    hyphen = "-".join(tokens).lower()
    underscore = "_".join(tokens).lower()
    dotted = ".".join(tokens).lower()
    slugs = list(dict.fromkeys([joined, hyphen, underscore, dotted]))
    # Also include with 'the_' prefix if it starts with an adjective-ish token
    return slugs[:5]


# ---------------------------------------------------------------------------
# Hardened web search (DDG + Bing)
# ---------------------------------------------------------------------------

_ddg_client: Optional[httpx.AsyncClient] = None
_ddg_primed = False
_ddg_lock = asyncio.Lock()


async def _get_ddg_client() -> httpx.AsyncClient:
    global _ddg_client, _ddg_primed
    async with _ddg_lock:
        if _ddg_client is None:
            _ddg_client = httpx.AsyncClient(
                timeout=httpx.Timeout(10.0, connect=6.0),
                follow_redirects=True,
                headers={"User-Agent": _ua(),
                          "Accept": "text/html,application/xhtml+xml",
                          "Accept-Language": "en-US,en;q=0.9",
                          "Referer": "https://duckduckgo.com/"},
            )
        if not _ddg_primed:
            try:
                await _ddg_client.get("https://duckduckgo.com/")
                _ddg_primed = True
            except Exception as exc:
                logger.warning("ddg prime failed: %s", exc)
    return _ddg_client


async def web_search(query: str, limit: int = 8) -> list[dict]:
    """Return [{url,title,snippet}]. Empty on total failure. Cached ~15 min."""
    key = f"ws:{query.lower()}:{limit}"
    hit = _cache_get(key)
    if hit is not None:
        return hit

    results = await _ddg_search(query, limit)
    if not results:
        await asyncio.sleep(0.5)
        results = await _bing_search(query, limit)
    _cache_set(key, results)
    return results


async def _ddg_search(query: str, limit: int) -> list[dict]:
    try:
        client = await _get_ddg_client()
        r = await client.post("https://html.duckduckgo.com/html/",
                              data={"q": query})
        if r.status_code == 202 or r.status_code >= 400:
            return []
        return _parse_ddg_html(r.text, limit)
    except Exception as exc:
        logger.warning("ddg failed: %s", exc)
        return []


def _unwrap_ddg(href: str) -> str:
    if not href:
        return href
    if href.startswith("//"):
        href = "https:" + href
    m = re.search(r"[?&]uddg=([^&]+)", href)
    if m:
        return unquote(m.group(1))
    return href


def _parse_ddg_html(html: str, limit: int) -> list[dict]:
    soup = BeautifulSoup(html, "lxml")
    out: list[dict] = []
    for r in soup.select(".result"):
        a = r.select_one(".result__a")
        snip = r.select_one(".result__snippet")
        if not a or not a.get("href"):
            continue
        url = _unwrap_ddg(a["href"])
        title = a.get_text(" ", strip=True)
        snippet = snip.get_text(" ", strip=True) if snip else ""
        if url and url.startswith(("http://", "https://")):
            out.append({"url": url, "title": title, "snippet": snippet})
        if len(out) >= limit:
            break
    return out


async def _bing_search(query: str, limit: int) -> list[dict]:
    try:
        async with _client(ua=_ua()) as c:
            r = await c.get("https://www.bing.com/search",
                             params={"q": query, "form": "QBLH"})
        if r.status_code >= 400:
            return []
        soup = BeautifulSoup(r.text, "lxml")
        wrapped: list[tuple[str, str, str]] = []
        for li in soup.select("li.b_algo"):
            h2 = li.select_one("h2 a")
            if not h2 or not h2.get("href"):
                continue
            snippet_el = li.select_one(".b_caption p, .b_caption")
            snippet = snippet_el.get_text(" ", strip=True) if snippet_el else ""
            wrapped.append((h2["href"], h2.get_text(" ", strip=True), snippet))
            if len(wrapped) >= limit:
                break
        resolved = await asyncio.gather(*[_resolve_bing(h[0]) for h in wrapped])
        out = []
        for (raw, title, snippet), real in zip(wrapped, resolved):
            if real and real.startswith(("http://", "https://")) and "bing.com" not in urlparse(real).netloc:
                out.append({"url": real, "title": title, "snippet": snippet})
        return out
    except Exception as exc:
        logger.warning("bing failed: %s", exc)
        return []


async def _resolve_bing(url: str) -> Optional[str]:
    if "bing.com/ck/" not in url:
        return url
    try:
        async with _client() as c:
            r = await c.head(url)
        return str(r.url)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Page fetch + parse (unchanged from Phase 5 v1)
# ---------------------------------------------------------------------------

async def fetch_page(url: str) -> dict:
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    result = {"ok": False, "status": 0, "url": url, "final_url": url,
              "html": "", "error": None}
    from handles import is_public_url
    if not await is_public_url(url):
        result["error"] = "blocked_internal_address"
        return result
    try:
        async with _client() as c:
            r = await c.get(url)
        result["status"] = r.status_code
        result["final_url"] = str(r.url)
        result["html"] = r.text or ""
        result["ok"] = r.status_code < 400 and len(result["html"]) > 200
    except Exception as exc:
        result["error"] = ("blocked_internal_address" if "blocked_internal_address" in str(exc)
                           else str(exc)[:200])
    return result


def classify_url(url: str) -> Optional[str]:
    h = urlparse(url).netloc.lower()
    for kind, hosts in SOCIAL_HOSTS.items():
        if any(h == p or h.endswith("." + p) for p in hosts):
            return kind
    return None


PHONE_RE = re.compile(r"(?:\+?\d{1,3}[\s.-]?)?(?:\(?\d{2,4}\)?[\s.-]?)\d{3,4}[\s.-]?\d{3,4}")
EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[A-Za-z]{2,10}")


def parse_page(html: str, base_url: str) -> dict:
    soup = BeautifulSoup(html or "", "lxml")

    def _clean(s):
        return re.sub(r"\s+", " ", s).strip() if s else None

    def _meta(name=None, prop=None):
        if name:
            t = soup.find("meta", attrs={"name": re.compile(f"^{name}$", re.I)})
            if t and t.get("content"): return _clean(t["content"])
        if prop:
            t = soup.find("meta", attrs={"property": re.compile(f"^{prop}$", re.I)})
            if t and t.get("content"): return _clean(t["content"])
        return None

    title = _clean(soup.title.get_text()) if soup.title else None
    description = _meta(name="description") or _meta(prop="og:description") or ""
    og_title = _meta(prop="og:title")
    og_site_name = _meta(prop="og:site_name")
    canonical = None
    link = soup.find("link", rel=re.compile("canonical", re.I))
    if link and link.get("href"): canonical = link["href"]

    socials: dict[str, str] = {}
    google_maps: Optional[str] = None
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if href.startswith("#"): continue
        try:
            full = urljoin(base_url, href)
        except Exception:
            continue
        kind = classify_url(full)
        if kind and kind not in socials:
            socials[kind] = full.split("?")[0].rstrip("/")
        if ("google.com/maps" in full or "goo.gl/maps" in full
                or "maps.app.goo.gl" in full or "g.page/" in full):
            if not google_maps:
                google_maps = full

    phones: list[str] = []
    for a in soup.find_all("a", href=re.compile(r"^tel:", re.I)):
        tel = a["href"].split(":", 1)[1].strip()
        if tel and tel not in phones: phones.append(tel)
    if not phones:
        text = soup.get_text(" ", strip=True)[:8000]
        for m in PHONE_RE.finditer(text):
            digits = re.sub(r"\D", "", m.group(0))
            if 7 <= len(digits) <= 15 and m.group(0) not in phones:
                phones.append(m.group(0).strip())
                if len(phones) >= 3: break

    emails = []
    body_text = soup.get_text(" ", strip=True)[:15000]
    for e in EMAIL_RE.findall(body_text):
        if e.lower() not in emails and not e.lower().endswith(".png"):
            emails.append(e.lower())
        if len(emails) >= 3: break

    ld_name = ld_phone = ld_address = ld_url = None
    for tag in soup.find_all("script", attrs={"type": re.compile("ld\\+json", re.I)}):
        try:
            import json as _json
            data = _json.loads(tag.string or "{}")
        except Exception:
            continue
        entries = data if isinstance(data, list) else [data]
        for e in entries:
            if not isinstance(e, dict): continue
            t = str(e.get("@type", "")).lower()
            if any(x in t for x in ("organization","localbusiness","restaurant","store","business")):
                ld_name = ld_name or e.get("name")
                if not ld_phone and e.get("telephone"):
                    tel = e["telephone"]
                    ld_phone = str(tel[0] if isinstance(tel, list) and tel else tel)
                addr = e.get("address")
                if isinstance(addr, list) and addr:
                    addr = addr[0]
                if isinstance(addr, dict) and not ld_address:
                    country = addr.get("addressCountry")
                    if isinstance(country, dict):
                        country = country.get("name")
                    ld_address = ", ".join(str(x).strip() for x in [
                        addr.get("streetAddress"), addr.get("addressLocality"),
                        addr.get("addressRegion"), addr.get("postalCode"), country]
                        if x and not isinstance(x, (dict, list))) or None
                elif isinstance(addr, str) and not ld_address:
                    ld_address = addr
                if not ld_url and isinstance(e.get("url"), str): ld_url = e["url"]
                if ld_name is not None and not isinstance(ld_name, str): ld_name = str(ld_name)
                same_as = e.get("sameAs") or []
                if isinstance(same_as, list):
                    for u in same_as:
                        if not isinstance(u, str): continue
                        k = classify_url(u)
                        if k and k not in socials: socials[k] = u.split("?")[0].rstrip("/")

    return {"title": title, "og_title": og_title, "og_site_name": og_site_name,
            "description": _clean(description), "canonical": canonical,
            "socials": socials, "google_maps": google_maps,
            "phone": ld_phone or (phones[0] if phones else None),
            "phones": phones, "email": emails[0] if emails else None, "emails": emails,
            "address": ld_address, "schema_name": ld_name, "schema_url": ld_url,
            "has_viewport": bool(soup.find("meta", attrs={"name": re.compile("viewport", re.I)})),
            "has_schema": bool(soup.find("script", attrs={"type": re.compile("ld\\+json", re.I)}))}


async def probe_url(url: str) -> dict:
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    from handles import is_public_url
    if not await is_public_url(url):
        return {"ok": False, "status": 0, "final_url": url, "error": "blocked_internal_address"}
    try:
        async with _client() as c:
            try:
                r = await c.head(url)
                if r.status_code >= 400 or r.status_code == 405:
                    r = await c.get(url)
            except httpx.RequestError:
                r = await c.get(url)
        return {"ok": r.status_code < 400, "status": r.status_code,
                "final_url": str(r.url)}
    except Exception as exc:
        return {"ok": False, "status": 0, "final_url": url,
                "error": str(exc)[:200]}
