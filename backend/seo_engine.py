"""Phase 7 — Real Website Crawler + Evidence-Based SEO Engine.

Honesty contract:
- Every fact returned to the UI has a `source` label (LIVE_WEBSITE / PSI / AI_ANALYSIS / ...).
- AI writes narrative text only; scores + issues come from deterministic rubrics
  fed by real crawled data.
- If a data source is unavailable (PSI rate-limited, robots.txt blocked, etc.),
  we record "unavailable" honestly — NEVER estimate.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urljoin, urlparse, urldefrag
from xml.etree import ElementTree as ET

import httpx
from bs4 import BeautifulSoup
from emergentintegrations.llm.chat import LlmChat, UserMessage

from db import db, new_id, utcnow

logger = logging.getLogger("locallift.seo")

EMERGENT_LLM_KEY = os.environ["EMERGENT_LLM_KEY"]
AI_PROVIDER = os.environ.get("AI_MODEL_PROVIDER", "openai")
AI_MODEL = os.environ.get("AI_MODEL_NAME", "gpt-5.4")

UA = "LocalLiftAICrawler/1.0 (+contact@locallift.demo)"

# ---------------------------------------------------------------------------
# LLM helper
# ---------------------------------------------------------------------------

def _chat(session_id: str, system: str) -> LlmChat:
    return LlmChat(api_key=EMERGENT_LLM_KEY, session_id=session_id,
                   system_message=system).with_model(AI_PROVIDER, AI_MODEL)


def _extract_json(text: str) -> Any:
    if not text:
        return None
    m = re.search(r"\{[\s\S]*\}|\[[\s\S]*\]", text)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# HTTP client + parse helpers
# ---------------------------------------------------------------------------

def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(12.0, connect=6.0),
        follow_redirects=True,
        headers={"User-Agent": UA,
                 "Accept": "text/html,application/xhtml+xml,*/*",
                 "Accept-Language": "en-US,en;q=0.9"},
    )


def _abs(base: str, href: str) -> Optional[str]:
    if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
        return None
    try:
        url = urljoin(base, href.strip())
        url, _ = urldefrag(url)
        return url
    except Exception:
        return None


def _same_origin(u1: str, u2: str) -> bool:
    try:
        return urlparse(u1).netloc.lower() == urlparse(u2).netloc.lower()
    except Exception:
        return False


def _norm(url: str) -> str:
    try:
        p = urlparse(url)
        return f"{p.scheme}://{p.netloc}{p.path.rstrip('/') or '/'}"
    except Exception:
        return url


# ---------------------------------------------------------------------------
# robots.txt + sitemap
# ---------------------------------------------------------------------------

async def _fetch_robots(base: str, client: httpx.AsyncClient) -> dict:
    """Returns {allowed_all, disallow_paths, sitemap_urls, raw, status}."""
    url = urljoin(base, "/robots.txt")
    try:
        r = await client.get(url)
    except Exception as e:
        return {"ok": False, "status": 0, "error": str(e)[:200],
                "sitemap_urls": [], "disallow_paths": [], "raw": ""}
    disallow = []
    sitemaps = []
    raw = r.text or "" if r.status_code < 400 else ""
    if raw:
        current_ua_matches = False
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if ":" not in line:
                continue
            key, _, val = line.partition(":")
            key = key.strip().lower()
            val = val.strip()
            if key == "user-agent":
                current_ua_matches = (val == "*" or "locallift" in val.lower())
            elif key == "disallow" and current_ua_matches and val:
                disallow.append(val)
            elif key == "sitemap":
                sitemaps.append(val)
    return {"ok": r.status_code < 400, "status": r.status_code, "raw": raw[:4000],
            "disallow_paths": disallow, "sitemap_urls": sitemaps, "url": url}


async def _parse_sitemap(url: str, client: httpx.AsyncClient,
                          out: list[str], depth: int = 0) -> None:
    if depth > 3 or len(out) > 500:
        return
    try:
        r = await client.get(url)
        if r.status_code >= 400 or not r.content:
            return
        # httpx `r.text` can include BOM / leading whitespace which breaks ET.
        # Use raw bytes + strip leading whitespace/BOM.
        raw = r.content
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            # Try decoded + lstripped
            try:
                text = raw.decode("utf-8", errors="ignore").lstrip("\ufeff \n\r\t")
                root = ET.fromstring(text)
            except ET.ParseError:
                # Last resort: regex-scan for <loc>...</loc>
                text = raw.decode("utf-8", errors="ignore")
                for m in re.finditer(r"<loc>\s*([^<\s][^<]*?)\s*</loc>", text,
                                       re.IGNORECASE):
                    loc = m.group(1).strip()
                    if loc.endswith(".xml") or "sitemap" in loc.lower():
                        await _parse_sitemap(loc, client, out, depth + 1)
                    elif loc.startswith("http") and loc not in out:
                        out.append(loc)
                return
        # Namespace-agnostic iter
        for elem in root.iter():
            local = elem.tag.split("}", 1)[-1].lower()
            if local == "loc" and elem.text:
                loc = elem.text.strip()
                if loc.endswith(".xml") or "sitemap" in loc.lower():
                    await _parse_sitemap(loc, client, out, depth + 1)
                elif loc.startswith("http"):
                    if loc not in out:
                        out.append(loc)
    except Exception as e:
        logger.debug("sitemap fetch failed for %s: %s", url, e)


# ---------------------------------------------------------------------------
# Page-priority scoring for crawl queue
# ---------------------------------------------------------------------------

PRIORITY_KEYWORDS = {
    "": 10,
    "home": 10,
    "index": 10,
    "service": 9, "services": 9,
    "product": 9, "products": 9,
    "location": 9, "locations": 9,
    "about": 8, "about-us": 8,
    "contact": 8, "contact-us": 8,
    "faq": 7, "faqs": 7,
    "blog": 6, "articles": 6, "news": 6,
    "team": 6, "staff": 6,
    "book": 8, "booking": 8, "appointment": 8,
    "pricing": 8, "prices": 8, "price": 8,
    "menu": 8,
    "gallery": 5, "portfolio": 5,
}


def _priority(url: str) -> int:
    try:
        path = urlparse(url).path.strip("/").lower()
    except Exception:
        return 3
    if not path:
        return 10
    first = path.split("/")[0]
    for k, w in PRIORITY_KEYWORDS.items():
        if k and k in first:
            return w
    depth = path.count("/") + 1
    return max(2, 6 - depth)


# ---------------------------------------------------------------------------
# Per-page extraction
# ---------------------------------------------------------------------------

CHALLENGE_TITLE_MARKERS = (
    "just a moment",
    "attention required",
    "access denied",
    "please enable cookies",
    "one moment please",
    "checking your browser",
)


def _is_challenge_page(title: Optional[str], html: str, status: int) -> bool:
    """Detect Cloudflare / bot-challenge / DDoS-protection interstitials — these
    should not be counted as real pages when detecting SEO issues."""
    if status in (403, 429, 503):
        # only treat as challenge if title hints at it or body is tiny
        if title:
            low = title.lower()
            if any(m in low for m in CHALLENGE_TITLE_MARKERS):
                return True
    if title:
        low = title.lower()
        if any(m in low for m in CHALLENGE_TITLE_MARKERS):
            return True
    # Ray ID / cf-chl script presence
    if "cf-chl" in html or "cf_chl_opt" in html or "__cf_bm" in html:
        # allow if the page also has a normal title with brand — else treat as
        # challenge only when body word_count is small (caller will decide).
        pass
    return False


def _parse_page(url: str, html: str, headers: dict, status: int,
                final_url: str) -> dict:
    soup = BeautifulSoup(html or "", "lxml") if html else BeautifulSoup("", "lxml")
    def _clean(s):
        return re.sub(r"\s+", " ", s).strip() if s else None
    title = _clean(soup.title.get_text()) if soup.title else None
    meta_desc = None
    md = soup.find("meta", attrs={"name": re.compile("^description$", re.I)})
    if md and md.get("content"):
        meta_desc = _clean(md["content"])
    canonical = None
    link = soup.find("link", rel=re.compile("canonical", re.I))
    if link and link.get("href"):
        canonical = link["href"]
    robots_meta = None
    rm = soup.find("meta", attrs={"name": re.compile("^robots$", re.I)})
    if rm and rm.get("content"):
        robots_meta = _clean(rm["content"])
    x_robots = headers.get("x-robots-tag") or headers.get("X-Robots-Tag")

    h1s = [_clean(h.get_text()) for h in soup.find_all("h1")]
    h1s = [h for h in h1s if h]
    h2s = [_clean(h.get_text()) for h in soup.find_all("h2")]
    h2s = [h for h in h2s if h][:20]
    h3s = [_clean(h.get_text()) for h in soup.find_all("h3")]
    h3s = [h for h in h3s if h][:30]

    # Structured data — MUST run BEFORE we decompose script tags below.
    structured_types: list[str] = []
    has_ld_json = False
    for tag in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        content = (tag.string or tag.get_text() or "").strip()
        if not content:
            continue
        has_ld_json = True
        try:
            data = json.loads(content)
        except Exception:
            try:
                data = json.loads(content.replace("&quot;", '"'))
            except Exception:
                continue
        entries = data if isinstance(data, list) else [data]
        # Unwrap @graph containers (Yoast / RankMath)
        expanded = []
        for e in entries:
            if isinstance(e, dict) and isinstance(e.get("@graph"), list):
                expanded.extend(e["@graph"])
            elif isinstance(e, dict):
                expanded.append(e)
        for e in expanded:
            if isinstance(e, dict):
                t = e.get("@type")
                if isinstance(t, str):
                    structured_types.append(t)
                elif isinstance(t, list):
                    structured_types.extend([x for x in t if isinstance(x, str)])
    for tag in soup.find_all(attrs={"itemtype": True}):
        it = tag.get("itemtype", "")
        if it:
            structured_types.append(it.rsplit("/", 1)[-1])
    structured_types = list(dict.fromkeys(structured_types))[:12]

    # word count of main text
    for s in soup(["script", "style", "noscript"]):
        s.decompose()
    body_text = _clean(soup.get_text(" ")) or ""
    word_count = len(re.findall(r"[A-Za-z\u0080-\uFFFF]+", body_text))

    internal_links: list[str] = []
    external_links: list[str] = []
    for a in soup.find_all("a", href=True):
        full = _abs(final_url, a["href"])
        if not full:
            continue
        if _same_origin(full, final_url):
            internal_links.append(full)
        else:
            external_links.append(full)

    images = soup.find_all("img")
    total_images = len(images)
    missing_alt = sum(1 for i in images if not (i.get("alt") or "").strip())

    has_viewport = bool(soup.find("meta", attrs={"name": re.compile("^viewport$", re.I)}))
    lang = None
    if soup.html and soup.html.get("lang"):
        lang = soup.html["lang"]

    is_challenge = _is_challenge_page(title, html or "", status)

    return {
        "url": url,
        "final_url": final_url,
        "status": status,
        "reachable": status < 400 and bool(html) and not is_challenge,
        "blocked_reason": ("Bot-challenge interstitial — not a real page"
                            if is_challenge else None),
        "title": title,
        "title_length": len(title) if title else 0,
        "meta_description": meta_desc,
        "meta_description_length": len(meta_desc) if meta_desc else 0,
        "canonical": canonical,
        "robots_meta": robots_meta,
        "x_robots_tag": x_robots,
        "h1_count": len(h1s),
        "h1": h1s[:3],
        "h2": h2s,
        "h3": h3s,
        "word_count": word_count,
        "internal_link_count": len(internal_links),
        "external_link_count": len(external_links),
        "internal_links_sample": list(dict.fromkeys(internal_links))[:30],
        "total_images": total_images,
        "images_missing_alt": missing_alt,
        "structured_data_types": structured_types,
        "has_schema": has_ld_json or bool(structured_types),
        "has_viewport": has_viewport,
        "lang": lang,
        "https": final_url.startswith("https://"),
        "indexable": _is_indexable(robots_meta, x_robots),
        "source": "LIVE_WEBSITE",
    }


def _is_indexable(robots_meta: Optional[str], x_robots: Optional[str]) -> bool:
    for src in (robots_meta, x_robots):
        if src and "noindex" in src.lower():
            return False
    return True


# ---------------------------------------------------------------------------
# Crawl orchestration
# ---------------------------------------------------------------------------

async def crawl_website(root_url: str, max_pages: int = 50,
                         on_progress=None) -> dict:
    """Real polite crawl. Returns {pages, robots, sitemap_urls, root_url}."""
    if not root_url.startswith(("http://", "https://")):
        root_url = "https://" + root_url
    root_url = root_url.rstrip("/") or root_url

    async with _client() as client:
        # 1. robots.txt
        robots = await _fetch_robots(root_url, client)
        # 2. sitemap
        sitemap_urls: list[str] = []
        for sm in robots.get("sitemap_urls") or []:
            await _parse_sitemap(sm, client, sitemap_urls)
        if not sitemap_urls:
            # try common paths
            for cand in ["/sitemap.xml", "/sitemap_index.xml", "/sitemap-index.xml"]:
                await _parse_sitemap(urljoin(root_url, cand), client, sitemap_urls)
        # dedupe + sort by priority
        seen: set = set()
        seeds: list[str] = []
        for u in [root_url] + sitemap_urls:
            n = _norm(u)
            if n in seen: continue
            if not _same_origin(n, root_url): continue
            seen.add(n)
            seeds.append(u)
        seeds.sort(key=lambda u: -_priority(u))

        if on_progress:
            await on_progress("Discovering website pages…", 15, {"seeds": len(seeds)})

        # 3. crawl
        pages: list[dict] = []
        visited: set = set()
        queue: list[str] = seeds[:max_pages * 3]  # buffer, we'll cap crawled
        sem = asyncio.Semaphore(5)

        async def _fetch_one(u: str) -> Optional[dict]:
            n = _norm(u)
            if n in visited:
                return None
            visited.add(n)
            try:
                async with sem:
                    r = await client.get(u)
                return _parse_page(u, r.text or "", dict(r.headers), r.status_code, str(r.url))
            except Exception as e:
                return {"url": u, "final_url": u, "status": 0,
                         "reachable": False, "error": str(e)[:200],
                         "source": "LIVE_WEBSITE"}

        # Fetch homepage first to seed link discovery
        home = await _fetch_one(root_url)
        if home:
            pages.append(home)
            for link in home.get("internal_links_sample", []):
                if link not in [q for q in queue]:
                    queue.append(link)
        queue = list(dict.fromkeys(queue))
        queue.sort(key=lambda u: -_priority(u))

        if on_progress:
            await on_progress("Crawling website…", 30,
                                {"queued": len(queue), "crawled": len(pages)})

        # Round-based crawl: fetch a batch, then extend queue with discovered links.
        while len(pages) < max_pages and queue:
            batch = []
            while queue and len(batch) < 6 and len(pages) + len(batch) < max_pages:
                nxt = queue.pop(0)
                if _norm(nxt) in visited:
                    continue
                batch.append(nxt)
            if not batch:
                break
            results = await asyncio.gather(*[_fetch_one(u) for u in batch])
            for res in results:
                if res:
                    pages.append(res)
                    for link in res.get("internal_links_sample", []):
                        if _norm(link) not in visited and link not in queue:
                            queue.append(link)
            if on_progress:
                pct = 30 + int(30 * min(1.0, len(pages) / max(1, max_pages)))
                await on_progress("Crawling website…", pct,
                                    {"crawled": len(pages), "queued": len(queue)})
            queue.sort(key=lambda u: -_priority(u))

        # 4. sample internal-link status verification (checks 4xx/5xx targets)
        # From homepage, sample up to 20 unique internal links + verify status.
        broken_links: list[dict] = []
        if home and home.get("internal_links_sample"):
            targets: list[str] = []
            for l in home["internal_links_sample"]:
                if _norm(l) not in visited:
                    targets.append(l)
                if len(targets) >= 20:
                    break
            if targets:
                async def _head(u):
                    try:
                        async with sem:
                            r = await client.head(u)
                            if r.status_code >= 400 or r.status_code == 405:
                                r = await client.get(u)
                        return {"url": u, "status": r.status_code}
                    except Exception:
                        return {"url": u, "status": 0}
                statuses = await asyncio.gather(*[_head(u) for u in targets])
                for s in statuses:
                    if s["status"] >= 400 or s["status"] == 0:
                        broken_links.append(s)

    return {"root_url": root_url, "robots": robots,
            "sitemap_urls": sitemap_urls[:200],
            "pages": pages, "broken_links": broken_links}


# ---------------------------------------------------------------------------
# Technical SEO — deterministic checks
# ---------------------------------------------------------------------------

def analyse_technical(crawl: dict) -> list[dict]:
    """Return list of issues (each with severity, affected_pages, category,
    can_ai_fix, fix_kind, impact)."""
    issues: list[dict] = []
    pages = crawl.get("pages", []) or []
    reachable = [p for p in pages if p.get("reachable")]
    total = len(pages)

    if total == 0:
        return [{
            "id": new_id("iss"),
            "category": "technical",
            "title": "Website could not be crawled",
            "severity": "high", "impact": "high",
            "affected_pages": [],
            "affected_count": 0,
            "why_matters": "No pages were reachable — customers cannot find or use the website.",
            "recommended_fix": "Verify DNS, hosting, and that the domain returns HTTP 200 on / and follows any redirect chain to a live page.",
            "can_ai_fix": False,
            "source": "LIVE_WEBSITE",
        }]

    def _add(cat, title, severity, urls, why, fix, can_ai_fix=False, fix_kind=None,
             page_data=None):
        if not urls:
            return
        impact = severity
        issues.append({
            "id": new_id("iss"),
            "category": cat,
            "title": title,
            "severity": severity,
            "impact": impact,
            "affected_pages": list(urls)[:50],
            "affected_count": len(urls),
            "why_matters": why,
            "recommended_fix": fix,
            "can_ai_fix": can_ai_fix,
            "fix_kind": fix_kind,
            "page_data": page_data or {},
            "source": "LIVE_WEBSITE",
        })

    # 4xx/5xx pages
    error_urls = [p["url"] for p in pages if 400 <= (p.get("status") or 0) < 600]
    _add("technical", "Pages returning HTTP errors", "high",
         error_urls,
         "Broken pages waste crawl budget and hurt user experience and rankings.",
         "Fix the pages or remove them from your sitemap and internal navigation.")

    # Broken internal links (checked)
    broken = crawl.get("broken_links") or []
    if broken:
        urls = [b["url"] for b in broken]
        _add("technical", "Broken internal links",
             "high" if len(broken) > 3 else "medium",
             urls,
             "Broken internal links create dead ends for users and search engines.",
             "Update the links to correct URLs or remove them from the homepage.")

    # Missing titles / duplicates
    missing_title = [p["url"] for p in reachable if not p.get("title")]
    _add("on_page", "Missing page title", "high",
         missing_title,
         "The <title> tag is the strongest single ranking signal and the label shown in search results.",
         "Add a unique, descriptive 30-65 character title to every page.",
         can_ai_fix=True, fix_kind="title")

    titles_map: dict[str, list[str]] = {}
    for p in reachable:
        t = (p.get("title") or "").strip().lower()
        if t:
            titles_map.setdefault(t, []).append(p["url"])
    dup_title_urls = [u for urls in titles_map.values() if len(urls) > 1 for u in urls]
    _add("on_page", "Duplicate page titles", "medium",
         dup_title_urls,
         "Duplicate titles compete with each other in search and dilute rankings.",
         "Rewrite each page title so it is unique and reflects that page's specific topic.",
         can_ai_fix=True, fix_kind="title")

    short_title = [p["url"] for p in reachable
                    if p.get("title") and 0 < len(p["title"]) < 20]
    _add("on_page", "Titles too short (<20 chars)", "medium",
         short_title,
         "Very short titles miss important keywords and give search engines less context.",
         "Expand titles to 30-65 chars including the primary topic and brand.",
         can_ai_fix=True, fix_kind="title")

    long_title = [p["url"] for p in reachable
                    if p.get("title") and len(p["title"]) > 70]
    _add("on_page", "Titles too long (>70 chars)", "low",
         long_title,
         "Long titles are truncated in Google results.",
         "Trim titles to 30-65 chars keeping the primary topic first.",
         can_ai_fix=True, fix_kind="title")

    # Meta description
    missing_desc = [p["url"] for p in reachable if not p.get("meta_description")]
    _add("on_page", "Missing meta description", "medium",
         missing_desc,
         "Meta descriptions drive click-through from search results.",
         "Add a 140-160 character meta description summarising the page's value.",
         can_ai_fix=True, fix_kind="meta_description")

    desc_map: dict[str, list[str]] = {}
    for p in reachable:
        d = (p.get("meta_description") or "").strip().lower()
        if d:
            desc_map.setdefault(d, []).append(p["url"])
    dup_desc_urls = [u for urls in desc_map.values() if len(urls) > 1 for u in urls]
    _add("on_page", "Duplicate meta descriptions", "medium",
         dup_desc_urls,
         "Duplicate descriptions make pages indistinguishable in search results.",
         "Write a unique meta description for every page.",
         can_ai_fix=True, fix_kind="meta_description")

    # H1
    no_h1 = [p["url"] for p in reachable if p.get("h1_count", 0) == 0]
    _add("on_page", "Missing H1 heading", "medium",
         no_h1,
         "H1 tells users and search engines what the page is about.",
         "Add a single, descriptive H1 to each page.",
         can_ai_fix=True, fix_kind="h1")
    multi_h1 = [p["url"] for p in reachable if p.get("h1_count", 0) > 1]
    _add("on_page", "Multiple H1 tags", "low",
         multi_h1,
         "Multiple H1s dilute the topical signal.",
         "Keep exactly one H1 per page; convert the rest to H2/H3.",
         can_ai_fix=True, fix_kind="h1")

    # Canonical missing on non-noindex
    no_canonical = [p["url"] for p in reachable
                     if not p.get("canonical") and p.get("indexable")]
    _add("technical", "Missing canonical tag",
         "low", no_canonical,
         "Missing canonical can cause duplicate-content confusion.",
         "Add a rel=canonical link pointing to the preferred URL for each page.")

    # HTTPS
    http_pages = [p["url"] for p in reachable if not p.get("https")]
    _add("technical", "Pages served over insecure HTTP", "high",
         http_pages,
         "Non-HTTPS pages are marked 'Not secure' in Chrome and rank lower.",
         "Force HTTPS site-wide with a 301 redirect from HTTP.")

    # Viewport / mobile readiness heuristic
    no_viewport = [p["url"] for p in reachable if not p.get("has_viewport")]
    _add("technical", "Missing mobile viewport meta", "medium",
         no_viewport,
         "Without a viewport tag pages do not render well on mobile — critical for local search.",
         'Add <meta name="viewport" content="width=device-width, initial-scale=1"> to every page.')

    # Structured data
    no_schema = [p["url"] for p in reachable if not p.get("has_schema")]
    _add("technical", "No structured data (JSON-LD)", "medium",
         no_schema,
         "Structured data unlocks rich results (reviews, FAQ, LocalBusiness) and AI/answer engines.",
         "Add LocalBusiness / Organization / FAQ JSON-LD to key pages.",
         can_ai_fix=True, fix_kind="schema")

    # Thin content
    thin = [p["url"] for p in reachable
             if 0 < p.get("word_count", 0) < 300 and p.get("indexable")]
    _add("content", "Thin content pages (<300 words)", "medium",
         thin,
         "Search engines and AI answer engines prefer substantive content.",
         "Expand thin pages with services, FAQs, testimonials, or unique local content.",
         can_ai_fix=True, fix_kind="page_copy")

    # Images missing alt
    imgs_pages = [p for p in reachable
                   if p.get("total_images", 0) > 0 and p.get("images_missing_alt", 0) > 0]
    urls_imgs = [p["url"] for p in imgs_pages]
    _add("on_page", "Images missing alt text", "low",
         urls_imgs,
         "Alt text improves accessibility and image SEO.",
         "Add descriptive alt text to every meaningful image.",
         can_ai_fix=True, fix_kind="alt_text")

    # Robots / sitemap — only fire "missing" when robots.txt didn't advertise one
    robots = crawl.get("robots") or {}
    if not robots.get("ok"):
        _add("technical", "robots.txt missing or unreachable",
             "medium", [crawl.get("root_url")],
             "Without robots.txt search engines assume permissive crawling but you can't guide priority.",
             "Publish a valid robots.txt with your Sitemap: directive.")
    sitemap_ok = bool(crawl.get("sitemap_urls"))
    if not sitemap_ok:
        # Also check whether robots.txt advertised a sitemap that we simply
        # couldn't parse — surface honestly with a different message rather
        # than falsely claiming missing.
        advertised = (robots.get("sitemap_urls") or []) if robots else []
        if advertised:
            _add("technical", "sitemap.xml advertised but could not be parsed",
                 "low", advertised,
                 "robots.txt references a sitemap that failed to parse — search engines may hit the same error.",
                 "Verify the sitemap is well-formed XML (no leading whitespace before <?xml, valid urlset).")
        else:
            _add("technical", "sitemap.xml missing",
                 "medium", [crawl.get("root_url")],
                 "A sitemap helps search engines discover pages faster.",
                 "Generate a sitemap.xml, submit it in Search Console, and reference it in robots.txt.")

    # Noindex on indexable-looking key pages (heuristic: only home)
    home_urls = [p["url"] for p in reachable
                  if urlparse(p["url"]).path in ("", "/") and not p.get("indexable")]
    _add("technical", "Homepage set to noindex", "critical",
         home_urls,
         "A noindex homepage removes the site from search.",
         "Remove the noindex directive from the homepage <meta name=robots>.")

    return issues


# ---------------------------------------------------------------------------
# Content / Local checks
# ---------------------------------------------------------------------------

def analyse_content_and_local(crawl: dict, business: dict,
                                profile: dict, memory: dict) -> list[dict]:
    issues: list[dict] = []
    pages = [p for p in crawl.get("pages", []) or [] if p.get("reachable")]

    def _add(cat, title, severity, urls, why, fix, can_ai_fix=False, fix_kind=None):
        issues.append({
            "id": new_id("iss"),
            "category": cat,
            "title": title,
            "severity": severity,
            "impact": severity,
            "affected_pages": list(urls)[:50],
            "affected_count": len(urls),
            "why_matters": why,
            "recommended_fix": fix,
            "can_ai_fix": can_ai_fix,
            "fix_kind": fix_kind,
            "source": "LIVE_WEBSITE",
        })

    if not pages:
        return issues

    # Content: mention of key services
    services = memory.get("services") or []
    if services:
        all_body = " ".join(f"{p.get('title','')} {' '.join(p.get('h2', []))} "
                             f"{' '.join(p.get('h3', []))}" for p in pages).lower()
        missing_services = [s for s in services if s.lower() not in all_body]
        if missing_services:
            _add("content", "Key services not mentioned in site content",
                 "medium", [p["url"] for p in pages[:5]],
                 "Search engines and AI answer engines can only recommend services they can see on your site.",
                 f"Add dedicated pages or clear headings for: {', '.join(missing_services[:5])}.",
                 can_ai_fix=True, fix_kind="page_copy")

    # Local: address + phone presence
    address = (profile.get("address") or business.get("address") or "").strip()
    phone = (profile.get("phone") or business.get("phone") or "").strip()
    if address:
        addr_low = address.lower()
        addr_ok_pages = 0
        for p in pages[:20]:
            body_hits = (p.get("title") or "") + " " + " ".join(p.get("h2", []))
            if addr_low[:20] in body_hits.lower():
                addr_ok_pages += 1
        if addr_ok_pages == 0:
            _add("local", "Business address not visible in page headings/titles",
                 "medium", [p["url"] for p in pages[:3]],
                 "Local intent + NAP consistency helps you show up for 'near me' searches.",
                 "Add your address to the footer, contact page, and LocalBusiness JSON-LD.",
                 can_ai_fix=True, fix_kind="local_content")
    if phone:
        phone_norm = re.sub(r"\D", "", phone)[-10:] if phone else ""
        found = False
        for p in pages[:20]:
            hay = (p.get("title") or "") + " " + " ".join(p.get("h2", [])) + \
                  " " + " ".join(p.get("h3", []))
            hay_norm = re.sub(r"\D", "", hay)
            if phone_norm and phone_norm in hay_norm:
                found = True; break
        if not found:
            _add("local", "Business phone number not surfaced in headings/titles",
                 "low", [p["url"] for p in pages[:3]],
                 "Prominent phone visibility drives calls from local searches.",
                 "Show the phone number in the header, footer, and Contact page.",
                 can_ai_fix=True, fix_kind="local_content")

    # LocalBusiness / Organization schema presence
    if not any("localbusiness" in (t or "").lower() or "organization" in (t or "").lower()
                for p in pages for t in (p.get("structured_data_types") or [])):
        _add("local", "No LocalBusiness / Organization schema",
             "high", [p["url"] for p in pages[:3]],
             "LocalBusiness schema is a strong signal for Google Business + AI answer engines.",
             "Add LocalBusiness or Organization JSON-LD with name, address, phone, hours, and website.",
             can_ai_fix=True, fix_kind="schema")

    # FAQ opportunity
    has_faq_page = any("faq" in (p.get("url") or "").lower() for p in pages)
    has_faq_schema = any("faqpage" in (t or "").lower() or "faq" in (t or "").lower()
                          for p in pages for t in (p.get("structured_data_types") or []))
    if not has_faq_page and not has_faq_schema:
        _add("content", "No FAQ content or FAQPage schema",
             "medium", [pages[0]["url"]],
             "FAQ content ranks well for long-tail queries and is heavily used by AI answer engines.",
             "Publish an FAQ page with 8-15 real customer questions and FAQPage JSON-LD.",
             can_ai_fix=True, fix_kind="faq")

    return issues


# ---------------------------------------------------------------------------
# Keyword Opportunities — deterministic terms + AI-suggested opportunities
# ---------------------------------------------------------------------------

STOPWORDS = set(("the a an of and or to for with in on at by from is are was were "
                  "be been being do does did have has had this that these those "
                  "your our their its it not you we they he she what which who "
                  "how why when where all any some other more most some just "
                  "get make take also into over about home page menu website").split())


def _keyword_terms(pages: list[dict]) -> list[dict]:
    """Extract top real keywords from titles/H1/H2 of reachable pages."""
    counter: dict[str, int] = {}
    for p in pages:
        text = " ".join(filter(None, [
            p.get("title") or "",
            *(p.get("h1") or []),
            *(p.get("h2") or [])[:4],
        ]))
        tokens = re.findall(r"[A-Za-z][A-Za-z0-9\-]{2,}", text.lower())
        # unigrams
        for t in tokens:
            if t in STOPWORDS or len(t) < 4:
                continue
            counter[t] = counter.get(t, 0) + 1
        # bigrams
        for i in range(len(tokens) - 1):
            a, b = tokens[i], tokens[i + 1]
            if a in STOPWORDS or b in STOPWORDS:
                continue
            bg = f"{a} {b}"
            if len(bg) < 8:
                continue
            counter[bg] = counter.get(bg, 0) + 1
    ranked = sorted(counter.items(), key=lambda kv: -kv[1])[:20]
    return [{"term": k, "count": v, "source": "LIVE_WEBSITE"} for k, v in ranked]


async def analyse_keywords(crawl: dict, business: dict, memory: dict) -> tuple[list[dict], list[dict]]:
    """Return (issues, keyword_opportunities). Keywords come from live crawled
    data + AI-suggested opportunities grounded in configured services and
    labelled AI_ANALYSIS."""
    issues: list[dict] = []
    pages = [p for p in crawl.get("pages", []) or [] if p.get("reachable")]
    live_terms = _keyword_terms(pages)

    services = memory.get("services") or []
    category = business.get("category", "") or ""
    city = (business.get("city") or (memory.get("locations", [{}])[0] or {}).get("city") or "").strip()

    # Suggested keyword opportunities from services × category × city
    suggested: list[dict] = []
    for s in services[:8]:
        variants = [
            f"{s.lower()}",
            f"best {s.lower()}",
            f"{s.lower()} near me",
        ]
        if city:
            variants.append(f"{s.lower()} in {city.lower()}")
        # Is this term already covered on-site?
        covered = any(s.lower() in t["term"] for t in live_terms)
        for v in variants:
            suggested.append({
                "term": v, "priority": "high" if not covered else "medium",
                "covered_on_site": covered,
                "reason": f"Configured service '{s}'" + (f" targeted at {city}" if city else ""),
                "source": "AI_ANALYSIS",
            })
        if not covered:
            issues.append({
                "id": new_id("iss"),
                "category": "keywords",
                "title": f"Service keyword not covered: {s}",
                "severity": "medium",
                "impact": "medium",
                "affected_pages": [pages[0]["url"]] if pages else [],
                "affected_count": 1,
                "why_matters": (f"'{s}' is a configured service but the site content "
                                "does not target it — you miss searches for this term."),
                "recommended_fix": (f"Create or expand a page targeting '{s}'"
                                    + (f" and '{s.lower()} in {city.lower()}'" if city else "")
                                    + " — include the phrase in the H1, an intro paragraph, and FAQ block."),
                "can_ai_fix": True,
                "fix_kind": "page_copy",
                "source": "AI_ANALYSIS",
            })

    # AI local-intent keyword pack — light, grounded in category+city, only when city set
    if city and category:
        chat = _chat(f"kw-{new_id('k')}", (
            f"Suggest 6 realistic local-intent search terms a person in "
            f"{city} might type into Google to find a business in the "
            f"{category} category. Return ONLY a JSON array of objects with "
            "keys 'term' (str) and 'intent' (informational | transactional | "
            "navigational). No prices, no rankings, no volumes."))
        try:
            resp = await chat.send_message(UserMessage(text=f"City: {city}\nCategory: {category}\nReturn ONLY JSON."))
            data = _extract_json(resp)
            if isinstance(data, list):
                for item in data[:6]:
                    if isinstance(item, dict) and item.get("term"):
                        suggested.append({
                            "term": item["term"].lower(),
                            "priority": "medium",
                            "reason": f"AI-suggested local-intent for {category} in {city}",
                            "intent": item.get("intent") or "informational",
                            "source": "AI_ANALYSIS",
                        })
        except Exception as e:
            logger.warning("keyword AI suggest failed: %s", e)

    return issues, {
        "live_terms": live_terms,
        "suggested_terms": suggested[:24],
        "source": "LIVE_WEBSITE + AI_ANALYSIS",
    }


# ---------------------------------------------------------------------------
# PageSpeed Insights (real API, keyless)
# ---------------------------------------------------------------------------

async def fetch_pagespeed(url: str) -> dict:
    """Real PSI API call. Returns honest 'unavailable' on any failure."""
    api = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"
    try:
        async with httpx.AsyncClient(timeout=25.0) as c:
            r = await c.get(api, params={"url": url, "strategy": "mobile",
                                          "category": ["performance", "seo"]})
        if r.status_code != 200:
            return {"available": False, "error": f"HTTP {r.status_code}",
                    "source": "PSI"}
        data = r.json() or {}
        lh = data.get("lighthouseResult") or {}
        cats = lh.get("categories") or {}
        audits = lh.get("audits") or {}
        def _num(a): return (audits.get(a) or {}).get("numericValue")
        def _dv(a): return (audits.get(a) or {}).get("displayValue")
        return {
            "available": True,
            "strategy": "mobile",
            "performance_score": int(round((cats.get("performance") or {}).get("score", 0) * 100)) if cats.get("performance") else None,
            "seo_score": int(round((cats.get("seo") or {}).get("score", 0) * 100)) if cats.get("seo") else None,
            "lcp_ms": _num("largest-contentful-paint"),
            "lcp_display": _dv("largest-contentful-paint"),
            "cls": _num("cumulative-layout-shift"),
            "cls_display": _dv("cumulative-layout-shift"),
            "tbt_ms": _num("total-blocking-time"),
            "tbt_display": _dv("total-blocking-time"),
            "fcp_display": _dv("first-contentful-paint"),
            "speed_index_display": _dv("speed-index"),
            "opportunities": [
                {"id": k, "title": v.get("title"),
                 "savings_ms": (v.get("details") or {}).get("overallSavingsMs"),
                 "display": v.get("displayValue")}
                for k, v in audits.items()
                if (v.get("details") or {}).get("overallSavingsMs", 0)
                and (v.get("details") or {}).get("overallSavingsMs", 0) > 200
            ][:6],
            "source": "PSI",
        }
    except Exception as e:
        return {"available": False, "error": str(e)[:200], "source": "PSI"}


# ---------------------------------------------------------------------------
# Rubric-based scoring — deterministic, fully explainable
# ---------------------------------------------------------------------------

def _rubric_check(passed: Optional[bool], weight: int, label: str,
                   detail: str = "") -> dict:
    # Strict: True → pass (earns weight); falsy but not None → fail (earns 0);
    # None → not_applicable (earns full weight as neutral).
    if passed is None:
        return {"label": label, "weight": weight, "outcome": "not_applicable",
                 "earned": weight, "detail": detail}
    passed = bool(passed)
    return {"label": label, "weight": weight,
             "outcome": "pass" if passed else "fail",
             "earned": weight if passed else 0,
             "detail": detail}


def compute_scores(crawl: dict, issues: list[dict], psi: dict,
                    business: dict, profile: dict) -> dict:
    pages = [p for p in crawl.get("pages", []) or [] if p.get("reachable")]
    total = len(pages) or 1
    by_cat: dict[str, list[dict]] = {}
    for i in issues:
        by_cat.setdefault(i["category"], []).append(i)

    def _has_no_issue_with(title_substr, cat=None):
        for i in issues:
            if cat and i["category"] != cat: continue
            if title_substr.lower() in i["title"].lower():
                return False
        return True

    # Website Health rubric (reachability + HTTPS + errors + viewport)
    reachable_pct = len(pages) / total
    website_checks = [
        _rubric_check(reachable_pct >= 0.9, 20, "≥90% of crawled pages returned HTTP 200",
                       f"{len(pages)}/{total} pages OK"),
        _rubric_check(all(p.get("https") for p in pages), 20, "All pages served over HTTPS",
                       f"{sum(1 for p in pages if p.get('https'))}/{total} HTTPS"),
        _rubric_check(all(p.get("has_viewport") for p in pages) if pages else None, 15,
                       "All pages have mobile viewport meta"),
        _rubric_check(not any(400 <= (p.get("status") or 0) < 600 for p in pages), 15,
                       "No pages returning 4xx / 5xx"),
        _rubric_check(bool(crawl.get("robots", {}).get("ok")), 10,
                       "robots.txt reachable"),
        _rubric_check(bool(crawl.get("sitemap_urls")), 10,
                       "sitemap.xml discovered"),
        _rubric_check(psi.get("available") and (psi.get("performance_score") or 0) >= 50
                       if psi.get("available") else None, 10,
                       "PageSpeed performance ≥ 50 (mobile)",
                       psi.get("error") or f"score={psi.get('performance_score')}"),
    ]
    # On-Page SEO rubric
    onpage_checks = [
        _rubric_check(_has_no_issue_with("missing page title"), 25, "No pages with missing titles"),
        _rubric_check(_has_no_issue_with("duplicate page titles"), 15, "No duplicate titles"),
        _rubric_check(_has_no_issue_with("missing meta description"), 20, "No pages with missing meta descriptions"),
        _rubric_check(_has_no_issue_with("duplicate meta descriptions"), 10, "No duplicate meta descriptions"),
        _rubric_check(_has_no_issue_with("missing h1"), 15, "Every page has an H1"),
        _rubric_check(_has_no_issue_with("multiple h1"), 5, "No pages have multiple H1s"),
        _rubric_check(_has_no_issue_with("images missing alt"), 10, "All images have alt text"),
    ]
    # Technical SEO rubric
    tech_checks = [
        _rubric_check(_has_no_issue_with("broken internal links"), 20, "No broken internal links"),
        _rubric_check(_has_no_issue_with("missing canonical"), 10, "All indexable pages have canonical"),
        _rubric_check(_has_no_issue_with("no structured data"), 20, "Structured data present on pages"),
        _rubric_check(_has_no_issue_with("robots.txt missing"), 10, "robots.txt present"),
        _rubric_check(_has_no_issue_with("sitemap.xml missing"), 10, "sitemap.xml present"),
        _rubric_check(_has_no_issue_with("homepage set to noindex"), 20, "Homepage is indexable"),
        _rubric_check(psi.get("available") and (psi.get("seo_score") or 0) >= 80
                       if psi.get("available") else None, 10,
                       "PSI SEO score ≥ 80",
                       f"score={psi.get('seo_score')}" if psi.get("available") else "unavailable"),
    ]
    # Content SEO rubric
    thin_count = sum(1 for p in pages if 0 < p.get("word_count", 0) < 300)
    content_checks = [
        _rubric_check(thin_count == 0 if pages else None, 25,
                       "No thin pages (<300 words)",
                       f"{thin_count} thin pages"),
        _rubric_check(_has_no_issue_with("key services not mentioned"), 25,
                       "All configured services surfaced in headings/titles"),
        _rubric_check(_has_no_issue_with("no faq content"), 20,
                       "FAQ content / FAQPage schema present"),
        _rubric_check(sum(p.get("word_count", 0) for p in pages) / max(1, total) >= 350
                       if pages else None, 20,
                       "Average page word count ≥ 350",
                       f"avg={round(sum(p.get('word_count',0) for p in pages)/max(1,total))}"),
        _rubric_check(len(pages) >= 5, 10,
                       "Site has ≥ 5 crawlable pages",
                       f"{len(pages)} pages"),
    ]
    # Local SEO rubric
    has_lb = any("localbusiness" in (t or "").lower() or "organization" in (t or "").lower()
                  for p in pages for t in (p.get("structured_data_types") or []))
    local_checks = [
        _rubric_check(has_lb, 30, "LocalBusiness/Organization JSON-LD present"),
        _rubric_check(bool(profile.get("address")), 25,
                       "Business address configured on profile"),
        _rubric_check(bool(profile.get("phone")), 20,
                       "Business phone configured on profile"),
        _rubric_check(_has_no_issue_with("business address not visible"), 15,
                       "Address surfaces in page content"),
        _rubric_check(_has_no_issue_with("business phone number not surfaced"), 10,
                       "Phone number surfaces in page content"),
    ]

    def _to_score(checks):
        total_w = sum(c["weight"] for c in checks)
        earned = sum(c["earned"] for c in checks)
        return int(round(100 * earned / max(1, total_w)))

    scores = {
        "website_health": {"score": _to_score(website_checks), "checks": website_checks},
        "technical_seo": {"score": _to_score(tech_checks), "checks": tech_checks},
        "on_page_seo": {"score": _to_score(onpage_checks), "checks": onpage_checks},
        "content_seo": {"score": _to_score(content_checks), "checks": content_checks},
        "local_seo": {"score": _to_score(local_checks), "checks": local_checks},
    }
    scores["overall_seo"] = {
        "score": int(round(sum(s["score"] for s in scores.values()) / len(scores))),
        "checks": [{"label": f"{k} score", "weight": 20, "outcome": "pass",
                    "earned": scores[k]["score"] * 0.2, "detail": ""}
                    for k in scores],
    }
    return scores


# ---------------------------------------------------------------------------
# AI narrative + priority actions
# ---------------------------------------------------------------------------

def _prioritise_actions(issues: list[dict], scores: dict) -> list[dict]:
    """Deterministic ordering by impact × affected_count × can_ai_fix boost."""
    weight = {"critical": 4, "high": 3, "medium": 2, "low": 1}
    def _score(i):
        w = weight.get(i.get("severity"), 1)
        n = min(20, i.get("affected_count", 0) or 1)
        ai = 1.2 if i.get("can_ai_fix") else 1.0
        return w * n * ai
    sorted_iss = sorted(issues, key=lambda i: -_score(i))
    top5 = sorted_iss[:5]
    # Attach "approval required" label deterministically. Complaints/handover/
    # sensitive edits always need review; SEO write-back needs human approval
    # because there is no live CMS in this environment.
    for i in top5:
        i["approval_required"] = True
    return top5


async def generate_summary_and_actions(business: dict, scores: dict,
                                         issues: list[dict],
                                         top5: list[dict]) -> dict:
    """AI writes narrative + per-action reason strings. Grounded in the rubric
    only — AI cannot invent metrics."""
    ctx = {
        "business_name": business.get("name"),
        "category": business.get("category"),
        "scores": {k: v["score"] for k, v in scores.items()},
        "issues_by_category": {
            c: sum(1 for i in issues if i["category"] == c)
            for c in ("technical", "on_page", "content", "local")
        },
        "top_actions": [
            {"title": i["title"], "severity": i["severity"],
             "category": i["category"], "affected": i["affected_count"]}
            for i in top5
        ],
    }
    system = (
        "You write a plain-language SEO summary + a `reason` line for each priority "
        "action based ONLY on the rubric data provided. NEVER invent metrics, "
        "traffic, rankings, or backlinks. Return JSON: "
        "{summary: str (2-4 sentences), actions: [{reason: str, difficulty: 'easy'|'medium'|'hard'}]}. "
        "The `actions` array must be exactly the same length as `top_actions` (in the same order)."
    )
    chat = _chat(f"seo-{new_id('n')}", system)
    try:
        resp = await chat.send_message(UserMessage(text=json.dumps(ctx)))
        data = _extract_json(resp)
    except Exception as e:
        logger.warning("seo narrative failed: %s", e)
        data = None

    summary = None
    action_meta: list[dict] = []
    if isinstance(data, dict):
        summary = data.get("summary")
        acts = data.get("actions") or []
        if isinstance(acts, list):
            action_meta = acts

    if not summary:
        parts = []
        parts.append(f"{business['name']} scored {scores['website_health']['score']}/100 on Website Health, "
                     f"{scores['technical_seo']['score']}/100 on Technical SEO, "
                     f"{scores['on_page_seo']['score']}/100 on On-Page SEO, "
                     f"{scores['content_seo']['score']}/100 on Content SEO, "
                     f"and {scores['local_seo']['score']}/100 on Local SEO.")
        if issues:
            parts.append(f"Found {len(issues)} improvement opportunities across the crawled pages.")
        summary = " ".join(parts)

    # Pair reasons with actions
    enriched = []
    for i, act in enumerate(top5):
        meta = action_meta[i] if i < len(action_meta) else {}
        enriched.append({
            **act,
            "reason": meta.get("reason") or act.get("why_matters", ""),
            "difficulty": meta.get("difficulty") or (
                "easy" if act.get("can_ai_fix") else "medium"),
        })
    return {"summary": summary, "actions": enriched}


# ---------------------------------------------------------------------------
# AI Fix generation (per fix_kind)
# ---------------------------------------------------------------------------

async def ai_seo_fix(issue: dict, sample_page: Optional[dict],
                      business: dict, memory: dict) -> dict:
    kind = issue.get("fix_kind") or "generic"
    services = ", ".join(memory.get("services", []) or []) or "(not configured)"
    tone = memory.get("tone", "Warm & Professional")
    current = ""
    if sample_page:
        if kind == "title": current = sample_page.get("title") or ""
        elif kind == "meta_description": current = sample_page.get("meta_description") or ""
        elif kind == "h1":
            current = (sample_page.get("h1") or [""])[0]
        elif kind == "schema":
            current = ", ".join(sample_page.get("structured_data_types") or []) or "(none)"

    system = (
        "You draft a specific SEO improvement grounded ONLY in the business "
        "name, category, services, and the current page data provided. "
        "NEVER invent contact details, prices, or claims. Return JSON: "
        "{proposed: str OR object, notes: str}. For 'schema' the proposed field "
        "must be a valid JSON-LD object as a string."
    )
    ctx = {
        "kind": kind,
        "business_name": business.get("name"),
        "category": business.get("category"),
        "services": services,
        "tone": tone,
        "current": current,
        "issue_title": issue.get("title"),
        "why_matters": issue.get("why_matters"),
        "sample_url": (sample_page or {}).get("url"),
    }
    hints = {
        "title": "Draft a 30-65 char page title including the primary topic and the business name.",
        "meta_description": "Draft a 140-160 char meta description with a warm call-to-action.",
        "h1": "Draft a clear, benefit-led H1 (max 70 chars).",
        "schema": "Draft LocalBusiness JSON-LD with name, category, address (leave placeholders if unknown), telephone, url.",
        "page_copy": "Draft 200-300 words of on-page copy covering the missing services + one call-to-action.",
        "alt_text": "Draft 3-6 short alt text suggestions covering typical image types on this page (hero, product, team).",
        "faq": "Draft 6 real customer FAQ Q&A pairs (30-60 words each) relevant to this business.",
        "local_content": "Draft a Contact-page paragraph (80-120 words) showcasing the business location + phone with a call-to-action.",
    }
    chat = _chat(f"seo-fix-{new_id('f')}", system)
    prompt = (f"Hint: {hints.get(kind, 'Improve the page for the described issue.')}\n\n"
              f"Context: {json.dumps(ctx)}\n\nReturn ONLY the JSON.")
    try:
        resp = await chat.send_message(UserMessage(text=prompt))
        data = _extract_json(resp)
        if isinstance(data, dict) and (data.get("proposed") is not None):
            return {"kind": kind, "current": current,
                    "proposed": data["proposed"],
                    "notes": data.get("notes", ""), "source": "AI_ANALYSIS"}
    except Exception as e:
        logger.warning("ai_seo_fix failed: %s", e)
    return {"kind": kind, "current": current,
            "proposed": f"[AI fix unavailable — please try again]",
            "notes": "AI service unreachable.", "source": "AI_ANALYSIS"}


# ---------------------------------------------------------------------------
# Scan orchestrator — full pipeline
# ---------------------------------------------------------------------------

STAGES = [
    "Discovering website pages…",
    "Crawling website…",
    "Checking technical SEO…",
    "Checking page speed…",
    "Analysing content…",
    "Checking structured data…",
    "Checking AEO…",
    "Analysing GEO…",
    "Checking competitors…",
    "Checking AI visibility…",
    "Generating AI recommendations…",
]


async def _save_scan_stage(scan_id: str, stage: str, progress: int,
                            extra: Optional[dict] = None) -> None:
    doc = {"stage": stage, "progress": progress,
           "updated_at": utcnow().isoformat()}
    if extra:
        doc["stage_meta"] = extra
    await db.seo_scans.update_one({"id": scan_id}, {"$set": doc})


async def start_scan(tenant_id: str, business_id: str, kind: str,
                      website_url: str) -> str:
    """Create a scan doc + launch the background job. Returns scan_id."""
    max_pages = 10 if kind == "quick" else 50
    now = utcnow()
    scan = {
        "id": new_id("scan"),
        "tenant_id": tenant_id,
        "business_id": business_id,
        "kind": kind,
        "status": "running",
        "stage": STAGES[0],
        "progress": 5,
        "stage_meta": {},
        "root_url": website_url,
        "max_pages": max_pages,
        "started_at": now.isoformat(),
        "finished_at": None,
        "error": None,
        "pages": [],
        "issues": [],
        "scores": {},
        "psi": {},
        "summary": None,
        "priority_actions": [],
        "created_at": now.isoformat(),
    }
    await db.seo_scans.insert_one(scan)
    asyncio.create_task(_run_scan_job(scan["id"], tenant_id, business_id,
                                        website_url, max_pages))
    return scan["id"]


async def _run_scan_job(scan_id: str, tenant_id: str, business_id: str,
                         website_url: str, max_pages: int) -> None:
    try:
        async def _prog(stage, pct, extra=None):
            await _save_scan_stage(scan_id, stage, pct, extra)

        await _prog(STAGES[0], 10)
        crawl = await crawl_website(website_url, max_pages=max_pages,
                                      on_progress=_prog)
        await _prog(STAGES[2], 60, {"pages": len(crawl.get("pages", []))})

        # Technical + on-page checks
        biz = await db.businesses.find_one(
            {"tenant_id": tenant_id, "id": business_id}, {"_id": 0}) or {}
        profile = await db.business_profiles.find_one(
            {"business_id": business_id}, {"_id": 0}) or {}
        memory = await db.ai_memories.find_one(
            {"business_id": business_id}, {"_id": 0}) or {}

        issues = analyse_technical(crawl)
        await _prog(STAGES[3], 55)
        psi = await fetch_pagespeed(website_url)
        await _prog(STAGES[4], 62)
        issues.extend(analyse_content_and_local(crawl, biz, profile, memory))
        kw_issues, keywords = await analyse_keywords(crawl, biz, memory)
        issues.extend(kw_issues)
        await _prog(STAGES[5], 68)

        # ---- Phase 8 additions
        from visibility import (
            analyse_aeo, build_questions_block, collect_external_signals,
            analyse_geo, run_visibility_probes, ai_visibility_score_from_probes,
            compute_digital_visibility,
        )
        await _prog(STAGES[6], 72)
        aeo_issues, aeo_scores = analyse_aeo(crawl, biz, profile, memory)
        issues.extend(aeo_issues)
        questions = await build_questions_block(biz, memory, crawl)

        await _prog(STAGES[7], 78)
        external = await collect_external_signals(biz, profile)
        geo_issues, geo_scores = analyse_geo(crawl, biz, profile, memory,
                                              aeo_scores, external)
        issues.extend(geo_issues)

        await _prog(STAGES[8], 84)
        # Competitor lookup: user-defined first, else auto-suggested top-3
        comp_docs = await db.competitors.find(
            {"tenant_id": tenant_id, "business_id": business_id},
            {"_id": 0}).to_list(20)
        competitors = comp_docs[:5]
        if not competitors:
            from visibility import suggest_competitors
            competitors = await suggest_competitors(biz, memory, count=5)

        await _prog(STAGES[9], 90)
        # AI visibility probes — 3 queries derived from top questions
        top_qs = [q["question"] for q in questions if q.get("priority") == "high"][:3]
        if not top_qs:
            top_qs = [q["question"] for q in questions][:3]
        comp_names = [c.get("name") for c in competitors if c.get("name")]
        probes = await run_visibility_probes(biz, top_qs, comp_names)
        ai_visibility_score = ai_visibility_score_from_probes(probes, biz.get("name", ""))

        await _prog(STAGES[10], 95)

        # Merge scores from phases 7 + 8
        scores = compute_scores(crawl, issues, psi, biz, profile)
        kw_covered = sum(1 for t in keywords["suggested_terms"] if t.get("covered_on_site"))
        kw_total = max(1, len(keywords["suggested_terms"]))
        scores["keyword_opportunities"] = {
            "score": int(round(100 * kw_covered / kw_total)) if keywords["suggested_terms"] else 0,
            "checks": [
                {"label": "Configured services covered as on-site keywords",
                 "weight": 60, "outcome": "pass" if kw_covered == kw_total else ("fail" if kw_covered == 0 else "partial"),
                 "earned": 60 * kw_covered / kw_total, "detail": f"{kw_covered}/{kw_total} covered"},
                {"label": "AI-suggested local-intent keywords generated",
                 "weight": 40, "outcome": "pass" if keywords["suggested_terms"] else "fail",
                 "earned": 40 if keywords["suggested_terms"] else 0,
                 "detail": f"{len(keywords['suggested_terms'])} terms · source AI_ANALYSIS"},
            ],
        }
        # Attach AEO + GEO scores
        scores.update(aeo_scores)
        scores.update(geo_scores)
        # AI-visibility score
        valid_probes = [p for p in probes if not p.get("error")]
        errored_probes = [p for p in probes if p.get("error")]
        scores["ai_visibility"] = {
            "score": ai_visibility_score,
            "checks": [
                {"label": f"'{p['query'][:60]}' — {p['engine_label']}",
                 "weight": 100 // max(1, len(valid_probes)) if valid_probes else 100,
                 "outcome": "pass" if p.get("business_mentioned") else "fail",
                 "earned": (100 // max(1, len(valid_probes))) if p.get("business_mentioned") else 0,
                 "detail": ("mentioned by AI" if p.get("business_mentioned")
                             else "not mentioned in AI answer")}
                for p in valid_probes
            ] + [
                {"label": f"'{p['query'][:60]}' — {p['engine_label']} (engine unavailable)",
                 "weight": 0, "outcome": "not_applicable", "earned": 0,
                 "detail": f"excluded from score — {p.get('error', 'error')[:80]}"}
                for p in errored_probes
            ] or [{"label": "No AI-visibility probes run", "weight": 100,
                    "outcome": "not_applicable", "earned": 0, "detail": ""}],
        }
        # Composite Overall Digital Visibility
        scores["digital_visibility_overall"] = compute_digital_visibility(
            scores, ai_visibility_score)

        top5 = _prioritise_actions(issues, scores)
        narrative = await generate_summary_and_actions(biz, scores, issues, top5)

        await db.seo_scans.update_one(
            {"id": scan_id},
            {"$set": {
                "status": "completed",
                "stage": "Complete",
                "progress": 100,
                "finished_at": utcnow().isoformat(),
                "pages": crawl.get("pages", []),
                "sitemap_urls": crawl.get("sitemap_urls", []),
                "robots": crawl.get("robots", {}),
                "broken_links": crawl.get("broken_links", []),
                "issues": issues,
                "scores": scores,
                "psi": psi,
                "keywords": keywords,
                "questions": questions,
                "external_signals": external,
                "competitors_seed": competitors,  # what was queried against
                "ai_visibility_probes": probes,
                "ai_visibility_disclaimer": ("AI VISIBILITY TEST — directional "
                                              "snapshot, not a permanent ranking."),
                "summary": narrative["summary"],
                "priority_actions": narrative["actions"],
            }},
        )
    except Exception as e:
        logger.exception("scan job failed")
        await db.seo_scans.update_one(
            {"id": scan_id},
            {"$set": {"status": "failed", "error": str(e)[:300],
                      "finished_at": utcnow().isoformat()}},
        )


async def list_scans(tenant_id: str, business_id: str) -> list[dict]:
    return await db.seo_scans.find(
        {"tenant_id": tenant_id, "business_id": business_id},
        {"_id": 0, "pages": 0}   # keep list light
    ).sort("started_at", -1).limit(20).to_list(20)


async def get_scan(tenant_id: str, business_id: str, scan_id: str) -> Optional[dict]:
    return await db.seo_scans.find_one(
        {"tenant_id": tenant_id, "business_id": business_id, "id": scan_id},
        {"_id": 0})


async def latest_scan(tenant_id: str, business_id: str) -> Optional[dict]:
    return await db.seo_scans.find_one(
        {"tenant_id": tenant_id, "business_id": business_id,
         "status": "completed"}, {"_id": 0},
        sort=[("started_at", -1)])


def diff_scans(latest: dict, prev: dict) -> dict:
    if not prev:
        return {"has_previous": False}
    def _key(i): return f"{i.get('category')}::{i.get('title')}"
    latest_ids = {_key(i) for i in latest.get("issues", [])}
    prev_ids = {_key(i) for i in prev.get("issues", [])}
    fixed = list(prev_ids - latest_ids)
    new_problems = list(latest_ids - prev_ids)
    l_scores = latest.get("scores") or {}
    p_scores = prev.get("scores") or {}
    delta = {}
    for k in l_scores:
        if k in p_scores:
            delta[k] = l_scores[k]["score"] - p_scores[k]["score"]
    return {
        "has_previous": True,
        "prev_scan_id": prev.get("id"),
        "prev_started_at": prev.get("started_at"),
        "fixed": fixed[:20],
        "new_problems": new_problems[:20],
        "score_delta": delta,
        "improved": [k for k, v in delta.items() if v > 0],
        "declined": [k for k, v in delta.items() if v < 0],
    }
