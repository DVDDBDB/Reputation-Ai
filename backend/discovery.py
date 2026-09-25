"""Real multi-source business discovery pipeline (Phase 5 hardened).

Sources aggregated (all real, no paid keys):
1. OpenStreetMap Nominatim  - local business POIs (website, phone, address)
2. Wikipedia + Wikidata     - brand-level facts (official website, social claims)
3. Direct social probes     - HTTP-verified handle slugs (429 → honest partial)
4. Web search (DDG/Bing)    - additional layer, cookie-primed, UA-rotated

Cross-source agreement boosts confidence. Honest not_found only when EVERY
source produces nothing.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Optional
from urllib.parse import urlparse

from search import (
    web_search, fetch_page, parse_page, probe_url, classify_url,
    nominatim_search, wikipedia_lookup, wikidata_entity,
    probe_social_handle, generate_slugs,
    SOCIAL_HOSTS, SOCIAL_TEMPLATES,
)

logger = logging.getLogger("locallift.discovery")

FIELDS = ("website", "instagram", "facebook", "linkedin",
          "google_business", "phone", "address", "category",
          "description", "logo")

CONF_HIGH = "HIGH"
CONF_MEDIUM = "MEDIUM"
CONF_LOW = "LOW"


# ---------------------------------------------------------------------------
# Compat shims (audit.py imports these)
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
    import re, json
    if not text:
        return None
    m = re.search(r"\[[\s\S]*\]|\{[\s\S]*\}", text)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _domain_root(url: str) -> str:
    try:
        parts = urlparse(url).netloc.lower().replace("www.", "").split(".")
        if len(parts) >= 2:
            return parts[-2]
    except Exception:
        pass
    return ""


def _name_match_score(name: str, text: str) -> float:
    if not name or not text:
        return 0.0
    tokens = [t for t in re.findall(r"[a-z0-9]+", name.lower()) if len(t) >= 3]
    if not tokens:
        return 0.0
    text_lc = text.lower()
    hits = sum(1 for t in tokens if t in text_lc)
    return hits / len(tokens)


def _is_search_junk(url: str) -> bool:
    junk = ("yelp.com", "tripadvisor.com", "yellowpages.com", "bbb.org",
            "manta.com", "mapquest.com", "opentable.com", "wikipedia.org",
            "reddit.com", "quora.com", "youtube.com", "pinterest.com")
    host = urlparse(url).netloc.lower()
    return any(host == d or host.endswith("." + d) for d in junk)


def _url_looks_like_google_business(url: str) -> bool:
    return any(x in url for x in
               ["google.com/maps/place", "maps.app.goo.gl",
                "goo.gl/maps", "g.page/"])


def _fld(value, confidence, reason, source_url=None):
    return {"value": value,
            "confidence": confidence if value else None,
            "reason": reason if value else "No real data found across all sources.",
            "source_url": source_url,
            "status": "discovered" if value else "not_found"}


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------

async def discover_business(name: str, city: Optional[str] = None) -> dict:
    """Real multi-source discovery. Returns candidates + per-field aggregated data."""
    name = (name or "").strip()
    city = (city or "").strip() or None
    out: dict = {
        "query": name,
        "city": city,
        "sources_used": [],
        "candidates": [],
        "primary_index": None,
        "fields": {},
        "status": "ok",
    }
    if not name:
        out["status"] = "not_found"
        return out

    base_query = f"{name} {city}".strip() if city else name

    # Run all 4 source layers in parallel.
    nominatim_task = nominatim_search(name, city, limit=5)
    wiki_task = wikipedia_lookup(name)
    web_task = web_search(f"{base_query} official website", limit=8)

    nominatim, wiki, web_hits = await asyncio.gather(
        nominatim_task, wiki_task, web_task, return_exceptions=False
    )

    wikidata_facts: dict = {}
    if wiki and wiki.get("wikidata_qid"):
        wikidata_facts = await wikidata_entity(wiki["wikidata_qid"])

    if nominatim:
        out["sources_used"].append("nominatim")
    if wiki:
        out["sources_used"].append("wikipedia")
    if wikidata_facts:
        out["sources_used"].append("wikidata")
    if web_hits:
        out["sources_used"].append("web_search")

    # ---- Evidence accumulators (value → list of {source, confidence, reason})
    evidence: dict[str, list[dict]] = {f: [] for f in FIELDS}

    # ---- Layer 1: Nominatim (POIs)
    for row in nominatim[:5]:
        if row.get("website"):
            evidence["website"].append({
                "value": row["website"].rstrip("/"),
                "source": "nominatim", "confidence": CONF_MEDIUM,
                "reason": "Website listed in OpenStreetMap POI record"})
        if row.get("phone"):
            evidence["phone"].append({
                "value": row["phone"], "source": "nominatim",
                "confidence": CONF_HIGH,
                "reason": "Phone listed in OpenStreetMap POI"})
        if row.get("display_name"):
            evidence["address"].append({
                "value": row["display_name"], "source": "nominatim",
                "confidence": CONF_HIGH,
                "reason": "Address from OpenStreetMap POI"})
        for k in ("instagram", "facebook", "twitter"):
            if row.get(k):
                evidence[k if k in evidence else "instagram"].append({
                    "value": row[k], "source": "nominatim",
                    "confidence": CONF_MEDIUM,
                    "reason": f"{k.title()} listed in OSM contact tags"})
        if row.get("category"):
            evidence["category"].append({
                "value": row["category"].replace("_", " ").title(),
                "source": "nominatim", "confidence": CONF_LOW,
                "reason": "Inferred from OSM POI class"})

    # ---- Layer 2: Wikidata
    if wikidata_facts.get("website"):
        evidence["website"].append({
            "value": wikidata_facts["website"].rstrip("/"),
            "source": "wikidata", "confidence": CONF_HIGH,
            "reason": "Official website claim in Wikidata"})
    for k in ("instagram", "facebook", "linkedin", "twitter"):
        v = wikidata_facts.get(k)
        if v:
            evidence[k if k in evidence else "instagram"].append({
                "value": v, "source": "wikidata", "confidence": CONF_HIGH,
                "reason": f"{k.title()} handle claim in Wikidata"})
    if wiki and wiki.get("extract"):
        evidence["description"].append({
            "value": wiki["extract"][:400], "source": "wikipedia",
            "confidence": CONF_MEDIUM,
            "reason": "Wikipedia summary"})
    if wikidata_facts.get("logo"):
        evidence["logo"].append({
            "value": wikidata_facts["logo"], "source": "wikidata",
            "confidence": CONF_MEDIUM,
            "reason": "Logo file from Wikidata"})

    # ---- Layer 3: Web search - pick candidate official site + fetch
    website_candidates = []
    for h in web_hits:
        if _is_search_junk(h["url"]) or classify_url(h["url"]):
            continue
        website_candidates.append(h)
        if len(website_candidates) >= 3:
            break

    # Fetch top web candidate + any nominatim/wikidata website to extract socials/GBP
    fetch_urls: list[str] = []
    for h in website_candidates[:2]:
        fetch_urls.append(h["url"])
    for e in evidence["website"][:2]:
        if e["value"] not in fetch_urls:
            fetch_urls.append(e["value"])

    fetched: list[tuple[str, dict]] = []
    if fetch_urls:
        pages = await asyncio.gather(*[fetch_page(u) for u in fetch_urls])
        for u, page in zip(fetch_urls, pages):
            if page["ok"]:
                parsed = parse_page(page["html"], page["final_url"])
                fetched.append((page["final_url"], parsed))

    # Add web-search evidence for website
    for h in website_candidates:
        if any(e["value"] == h["url"].rstrip("/") for e in evidence["website"]):
            continue
        title_score = _name_match_score(name, h.get("title", ""))
        dom_score = _name_match_score(name, _domain_root(h["url"]))
        s = max(title_score, dom_score * 1.1)
        conf = CONF_HIGH if s >= 0.6 else (CONF_MEDIUM if s >= 0.3 else CONF_LOW)
        evidence["website"].append({
            "value": h["url"].rstrip("/"), "source": "web_search",
            "confidence": conf,
            "reason": f"Web search title/domain match ({round(s,2)})"})

    # Extract socials/phone/address/GBP/description from fetched pages
    for final_url, parsed in fetched:
        for k, v in (parsed.get("socials") or {}).items():
            if k in evidence:
                evidence[k].append({
                    "value": v, "source": "official_site",
                    "confidence": CONF_HIGH,
                    "reason": "Linked from official website (highest trust)"})
        if parsed.get("phone"):
            evidence["phone"].append({
                "value": parsed["phone"], "source": "official_site",
                "confidence": CONF_HIGH,
                "reason": "Phone on official website (tel: or schema)"})
        if parsed.get("address"):
            evidence["address"].append({
                "value": parsed["address"], "source": "official_site",
                "confidence": CONF_HIGH,
                "reason": "Address on official website (JSON-LD schema)"})
        if parsed.get("description"):
            evidence["description"].append({
                "value": parsed["description"][:400], "source": "official_site",
                "confidence": CONF_HIGH,
                "reason": "Meta description on official website"})
        if parsed.get("google_maps"):
            evidence["google_business"].append({
                "value": parsed["google_maps"], "source": "official_site",
                "confidence": CONF_HIGH,
                "reason": "Google Maps link on official website"})

    # ---- Layer 4: Direct handle probing for missing socials
    # HONESTY CONTRACT: Only allow speculative (429 / reachable_unverified) probes
    # when the business is corroborated by at least one primary source
    # (nominatim / wikipedia / wikidata). Otherwise a slug derived from the query
    # name will always score 1.0 and produce fabricated URLs for nonsense inputs.
    primary_corroborated = bool(nominatim) or bool(wiki) or bool(wikidata_facts)
    have_socials = set()
    for k in ("instagram", "facebook", "linkedin", "twitter"):
        if any(evidence[k]) if k in evidence else False:
            have_socials.add(k)
    slugs = generate_slugs(name)
    probe_tasks = []
    for kind in ("instagram", "facebook", "linkedin"):
        if kind in have_socials:
            continue
        for slug in slugs[:2]:  # top-2 slugs only
            probe_tasks.append((kind, slug, probe_social_handle(kind, slug)))
    if probe_tasks:
        results = await asyncio.gather(*[t[2] for t in probe_tasks])
        for (kind, slug, _), res in zip(probe_tasks, results):
            if not res.get("url"):
                continue
            state = res.get("state")
            if state == "verified":
                # HTTP-verified with name match — safe to surface unconditionally.
                evidence[kind].append({
                    "value": res["url"], "source": "handle_probe",
                    "confidence": CONF_HIGH,
                    "reason": f"Handle {slug} HTTP-verified and name matched on page",
                    "speculative": False})
            elif state == "rate_limited":
                # Platform returned 429 — cannot verify identity. ONLY surface if a
                # primary source already corroborates the business exists.
                if primary_corroborated and _name_match_score(name, slug) >= 0.8:
                    evidence[kind].append({
                        "value": res["url"], "source": "handle_probe",
                        "confidence": CONF_MEDIUM,
                        "reason": f"Handle {slug} strongly matches name; "
                                  f"platform returned 429 so exact identity unverified",
                        "speculative": True})
            elif state == "reachable_unverified":
                if primary_corroborated and _name_match_score(name, slug) >= 0.8:
                    evidence[kind].append({
                        "value": res["url"], "source": "handle_probe",
                        "confidence": CONF_LOW,
                        "reason": f"Handle {slug} exists but page content did not "
                                  "confirm identity — please verify",
                        "speculative": True})

    # ---- Search for Google Business if still missing
    if not evidence["google_business"]:
        gbp_hits = await web_search(f"{base_query} google maps", limit=6)
        for h in gbp_hits:
            if _url_looks_like_google_business(h["url"]):
                evidence["google_business"].append({
                    "value": h["url"], "source": "web_search",
                    "confidence": CONF_MEDIUM,
                    "reason": "Google Maps link from web search"})
                break

    # ---- Aggregate: pick best value per field (cross-source agreement boost)
    fields: dict = {}
    for f in FIELDS:
        best = _aggregate_field(evidence[f], name)
        if best:
            fields[f] = _fld(best["value"], best["confidence"], best["reason"],
                              best.get("value"))
        else:
            fields[f] = _fld(None, None, "", None)

    # If nothing found anywhere → not_found (honest).
    # HONESTY CONTRACT: purely speculative 429/reachable_unverified probes do NOT
    # count as "found" — they may exist even for nonsense inputs.
    def _field_is_real(f: str) -> bool:
        v = fields[f].get("value")
        if not v:
            return False
        for e in evidence[f]:
            if str(e.get("value")).rstrip("/").lower() == str(v).rstrip("/").lower():
                if not e.get("speculative"):
                    return True
        return False

    any_real_field = any(_field_is_real(f) for f in FIELDS)
    if not any_real_field:
        out["status"] = "not_found"
        # Drop speculative-only field values so the frontend never surfaces
        # fabricated URLs when the business could not be corroborated.
        for f in FIELDS:
            if fields[f].get("value") and not _field_is_real(f):
                fields[f] = _fld(None, None, "", None)

    # Build candidate list (Nominatim rows as candidates + best web result)
    candidates: list[dict] = []
    for row in nominatim[:3]:
        candidates.append({
            "rank": len(candidates),
            "source": "nominatim",
            "url": row.get("website") or "",
            "website": row.get("website"),
            "headline": row.get("name") or row.get("display_name", "")[:80],
            "snippet": row.get("display_name", ""),
            "phone": row.get("phone"),
            "address": row.get("display_name"),
            "socials": {k: row.get(k) for k in ("instagram", "facebook", "twitter") if row.get(k)},
            "confidence": CONF_HIGH,
            "reasons": ["Verified POI in OpenStreetMap"],
        })
    if wiki and (wikidata_facts.get("website") or wiki.get("url")):
        candidates.append({
            "rank": len(candidates),
            "source": "wikipedia",
            "url": wikidata_facts.get("website") or wiki.get("url"),
            "website": wikidata_facts.get("website"),
            "headline": wiki.get("title"),
            "snippet": wiki.get("extract", "")[:200],
            "socials": {k: wikidata_facts.get(k) for k in
                        ("instagram", "facebook", "linkedin", "twitter")
                        if wikidata_facts.get(k)},
            "confidence": CONF_HIGH,
            "reasons": ["Wikipedia + Wikidata official claims"],
        })
    # top web-search candidate as third option
    for h in website_candidates[:2]:
        if not any(c.get("url") == h["url"] for c in candidates):
            candidates.append({
                "rank": len(candidates),
                "source": "web_search",
                "url": h["url"],
                "website": h["url"],
                "headline": h.get("title"),
                "snippet": h.get("snippet"),
                "socials": {},
                "confidence": CONF_MEDIUM,
                "reasons": ["Top web-search hit"],
            })

    out["candidates"] = candidates
    out["primary_index"] = 0 if candidates else None
    # If multiple distinct websites at HIGH, flag as ambiguous
    high_websites = {c["website"].rstrip("/") for c in candidates
                     if c.get("website") and c.get("confidence") == CONF_HIGH}
    if len(high_websites) >= 2:
        out["primary_index"] = None
    out["fields"] = fields
    return out


def _aggregate_field(evs: list[dict], name: str) -> Optional[dict]:
    if not evs:
        return None
    # Group by normalised value
    groups: dict[str, list[dict]] = {}
    for e in evs:
        key = str(e["value"]).rstrip("/").lower()
        groups.setdefault(key, []).append(e)

    RANK = {CONF_HIGH: 3, CONF_MEDIUM: 2, CONF_LOW: 1}
    best = None
    best_score = -1
    for key, items in groups.items():
        score = sum(RANK.get(i["confidence"], 0) for i in items)
        if len(items) >= 2:
            score += 3  # multi-source agreement bonus
        if score > best_score:
            best_score = score
            best = items

    if not best:
        return None

    # Pick the strongest item + aggregate reasons
    best.sort(key=lambda i: -RANK.get(i["confidence"], 0))
    top = best[0]
    sources = sorted({i["source"] for i in best})
    reason = top["reason"]
    if len(sources) > 1:
        reason = f"Confirmed across {len(sources)} sources ({', '.join(sources)}) — {top['reason']}"
        confidence = CONF_HIGH
    else:
        confidence = top["confidence"]
    return {"value": top["value"], "confidence": confidence,
            "reason": reason}


# ---------------------------------------------------------------------------
# Refine + verify (unchanged from Phase 5 v1, minor cleanup)
# ---------------------------------------------------------------------------

async def refine_field(name: str, city: Optional[str], field: str,
                       exclude_urls: Optional[list[str]] = None,
                       feedback: Optional[str] = None) -> dict:
    exclude = set(exclude_urls or [])
    if field == "website":
        q = f"{name} {city or ''} official website".strip()
        if feedback: q += f" {feedback}"
        hits = await web_search(q, limit=10)
        options = []
        for h in hits:
            if h["url"] in exclude: continue
            if _is_search_junk(h["url"]) or classify_url(h["url"]): continue
            h["name_match"] = round(max(
                _name_match_score(name, h.get("title", "")),
                _name_match_score(name, _domain_root(h["url"]))), 2)
            options.append(h)
            if len(options) >= 5: break
        options.sort(key=lambda x: -x["name_match"])
        return {"field": field, "options": options,
                "status": "ok" if options else "not_found"}

    if field in ("instagram", "facebook", "linkedin"):
        q = f"{name} {city or ''} {field}".strip()
        if feedback: q += f" {feedback}"
        hits = await web_search(q, limit=10)
        hosts = SOCIAL_HOSTS.get(field, ())
        options = []
        for h in hits:
            if h["url"] in exclude: continue
            host = urlparse(h["url"]).netloc.lower()
            if not any(host == p or host.endswith("." + p) for p in hosts): continue
            h["name_match"] = round(_name_match_score(
                name, h["url"] + " " + h.get("title", "")), 2)
            options.append(h)
            if len(options) >= 5: break
        # Also try direct probe of top slugs
        for slug in generate_slugs(name)[:2]:
            candidate = SOCIAL_TEMPLATES[field].format(slug=slug).rstrip("/")
            if candidate not in exclude and not any(o["url"].rstrip("/") == candidate for o in options):
                p = await probe_social_handle(field, slug)
                if p.get("state") in ("verified", "rate_limited", "reachable_unverified"):
                    options.append({"url": candidate,
                                    "title": f"Direct probe: {slug}",
                                    "snippet": f"HTTP {p['status']} · {p['state']}",
                                    "name_match": round(_name_match_score(name, slug), 2)})
        options.sort(key=lambda x: -x.get("name_match", 0))
        return {"field": field, "options": options,
                "status": "ok" if options else "not_found"}

    if field == "google_business":
        hits = await web_search(f"{name} {city or ''} google maps".strip(), limit=10)
        options = [h for h in hits
                    if _url_looks_like_google_business(h["url"])
                    and h["url"] not in exclude]
        return {"field": field, "options": options[:5],
                "status": "ok" if options else "not_found"}

    return {"field": field, "options": [], "status": "unsupported_refine"}


async def verify_url(url: str, field: str, name: str) -> dict:
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    probe = await probe_url(url)
    result = {"url": url, "field": field, "ok": probe["ok"],
              "status": probe["status"], "final_url": probe.get("final_url", url)}
    if field in SOCIAL_HOSTS:
        host = urlparse(probe.get("final_url", url)).netloc.lower()
        hosts = SOCIAL_HOSTS[field]
        result["host_matches"] = any(host == p or host.endswith("." + p) for p in hosts)
    if field == "google_business":
        result["host_matches"] = _url_looks_like_google_business(
            probe.get("final_url", url))
    if field == "website" and probe["ok"]:
        page = await fetch_page(url)
        parsed = parse_page(page.get("html", ""), page.get("final_url", url))
        result["name_match"] = round(_name_match_score(
            name, (parsed.get("title", "") or "") + " "
            + (parsed.get("schema_name", "") or "")), 2)
        result["title"] = parsed.get("title")
        result["extracted"] = {
            "phone": parsed.get("phone"),
            "address": parsed.get("address"),
            "socials": parsed.get("socials", {}),
            "description": parsed.get("description"),
        }
    return result
