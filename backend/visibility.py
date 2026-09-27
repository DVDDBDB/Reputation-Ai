"""Phase 8 — AEO / GEO / AI-Search Visibility / Competitor analysis.

Reuses the Phase 7 crawl pipeline and rubric-scoring pattern. Honesty rules:
- Deterministic rubrics compute all scores; AI writes explanations only.
- Every result carries a `source` label: LIVE_WEBSITE / AI_ANALYSIS /
  AI_VISIBILITY_TEST / PUBLIC_WEB_DATA / ESTIMATED_INFERRED.
- AI-visibility results explicitly labelled "directional snapshot, not a
  permanent ranking".
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
from emergentintegrations.llm.chat import LlmChat, UserMessage

from db import db, new_id, utcnow
import search as ph5_search
import seo_engine as seo

logger = logging.getLogger("locallift.visibility")

EMERGENT_LLM_KEY = os.environ["EMERGENT_LLM_KEY"]

AI_ENGINES = [
    {"key": "openai_gpt", "provider": "openai", "model": "gpt-5.4",
     "label": "GPT (OpenAI)"},
    {"key": "gemini_flash", "provider": "gemini", "model": "gemini-2.5-flash",
     "label": "Gemini 2.5 Flash (Google)"},
]

AI_VISIBILITY_DISCLAIMER = (
    "AI VISIBILITY TEST — directional snapshot, not a permanent ranking. "
    "AI engines change answers between prompts, sessions, and versions."
)


def _chat(session_id: str, system: str, provider="openai", model="gpt-5.4") -> LlmChat:
    return LlmChat(api_key=EMERGENT_LLM_KEY, session_id=session_id,
                   system_message=system).with_model(provider, model)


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


# ===========================================================================
# AEO — Answer Engine Optimisation
# ===========================================================================

def _norm_phone(s: Optional[str]) -> str:
    return re.sub(r"\D", "", s or "")[-10:]


def _norm_name(s: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", "", (s or "").lower())


def analyse_aeo(crawl: dict, business: dict, profile: dict,
                 memory: dict) -> tuple[list[dict], dict]:
    """Return (issues, scores). Scores has 6 AEO rubrics."""
    issues: list[dict] = []
    pages = [p for p in crawl.get("pages", []) or [] if p.get("reachable")]
    total = max(1, len(pages))

    def _check(passed, weight, label, detail=""):
        # Normalise: True → pass (earns weight); False/falsy value → fail (earns 0);
        # None → not_applicable (earns full weight as neutral).
        if passed is None:
            return {"label": label, "weight": weight, "outcome": "not_applicable",
                     "earned": weight, "detail": detail}
        passed = bool(passed)
        return {"label": label, "weight": weight,
                 "outcome": "pass" if passed else "fail",
                 "earned": weight if passed else 0,
                 "detail": detail}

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

    # --- Signals from real crawl
    question_headings = 0
    question_pages: set[str] = set()
    for p in pages:
        for h in (p.get("h1") or []) + (p.get("h2") or []) + (p.get("h3") or []):
            if h and "?" in h:
                question_headings += 1
                question_pages.add(p["url"])
                break

    # FAQ page/schema
    faq_urls = [p["url"] for p in pages if "faq" in (p.get("url") or "").lower()]
    faq_schema_urls = [p["url"] for p in pages
                        if any("faq" in (t or "").lower()
                                for t in (p.get("structured_data_types") or []))]
    has_faq = bool(faq_urls or faq_schema_urls)

    # Entity clarity: business name in title / H1 across pages
    biz_name = _norm_name(business.get("name"))
    name_in_title = sum(1 for p in pages if biz_name in _norm_name(p.get("title") or ""))
    name_in_h1 = sum(1 for p in pages
                      if any(biz_name in _norm_name(h) for h in (p.get("h1") or [])))

    # NAP consistency: profile phone/address vs crawled content
    profile_phone = _norm_phone(profile.get("phone") or business.get("phone"))
    phone_present_pages = 0
    if profile_phone:
        for p in pages:
            hay = re.sub(r"\D", "", " ".join(filter(None, [
                p.get("title"), " ".join(p.get("h1") or []),
                " ".join(p.get("h2") or []), " ".join(p.get("h3") or [])])))
            if profile_phone in hay:
                phone_present_pages += 1

    profile_addr = (profile.get("address") or business.get("address") or "").strip().lower()
    addr_present_pages = 0
    if profile_addr:
        street = profile_addr.split(",")[0].strip()[:24]
        for p in pages:
            hay = " ".join(filter(None, [p.get("title"),
                                          " ".join(p.get("h1") or []),
                                          " ".join(p.get("h2") or []),
                                          " ".join(p.get("h3") or [])])).lower()
            if street and street in hay:
                addr_present_pages += 1

    # Structured data depth (types present across pages)
    types_present: set[str] = set()
    for p in pages:
        for t in (p.get("structured_data_types") or []):
            types_present.add((t or "").lower())
    has_org = any("organization" in t or "localbusiness" in t for t in types_present)
    has_service = any("service" in t for t in types_present)
    has_faq_schema = any("faq" in t for t in types_present)

    # Authority: about + team / credentials pages
    about_urls = [p["url"] for p in pages
                    if any(k in (p.get("url") or "").lower()
                            for k in ("about", "team", "staff", "our-story"))]
    has_authority_page = bool(about_urls)

    # Concise answer paragraphs (heuristic: page word count > 200 with H2/H3 questions)
    concise_pages = [p["url"] for p in pages
                      if p.get("word_count", 0) >= 200
                      and any("?" in (h or "") for h in (p.get("h2") or []) + (p.get("h3") or []))]

    # ---- Issues (only fire when evidence supports it)
    if not has_faq:
        _add("aeo", "No FAQ page or FAQPage schema", "high",
             [pages[0]["url"]] if pages else [],
             "AI answer engines heavily prefer Q&A format content.",
             "Publish an /faq page + FAQPage JSON-LD covering 8-15 real questions.",
             can_ai_fix=True, fix_kind="faq")
    if question_headings < 3:
        _add("aeo", "Few question-format headings on the site", "medium",
             [p["url"] for p in pages[:5]],
             "Question-format headings (What / How / Why / Do you…?) are the format AI engines cite.",
             "Convert 5-10 service-page subheadings into direct customer questions.",
             can_ai_fix=True, fix_kind="page_copy")
    if not has_org:
        _add("aeo", "No Organization / LocalBusiness JSON-LD", "high",
             [p["url"] for p in pages[:3]],
             "Entity schema is the strongest signal telling AI engines who you are.",
             "Add Organization or LocalBusiness JSON-LD with name, url, address, phone, sameAs.",
             can_ai_fix=True, fix_kind="schema")
    if not has_service:
        _add("aeo", "No Service schema on offering pages", "medium",
             [p["url"] for p in pages[:3]],
             "Service schema helps AI engines match your offerings to customer questions.",
             "Add Service JSON-LD to each service page with name/description/provider.",
             can_ai_fix=True, fix_kind="schema")
    if biz_name and name_in_title < total * 0.5:
        _add("aeo", "Business name missing from many page titles", "medium",
             [p["url"] for p in pages if biz_name not in _norm_name(p.get("title") or "")][:20],
             "Consistent entity naming strengthens the AI's association between the page and the business.",
             f"Append '{business.get('name')}' to titles where missing.",
             can_ai_fix=True, fix_kind="title")
    if profile_phone and phone_present_pages == 0:
        _add("aeo", "Phone number not present on any crawled page",
             "medium", [p["url"] for p in pages[:3]],
             "NAP consistency across web + profile helps AI engines trust the entity.",
             "Show the phone number in the site header/footer/contact page.",
             can_ai_fix=True, fix_kind="local_content")
    if profile_addr and addr_present_pages == 0:
        _add("aeo", "Business address not surfaced on any crawled page",
             "medium", [p["url"] for p in pages[:3]],
             "Address consistency across web + Company Profile boosts local trust for AI engines.",
             "Add the full address to the footer + contact page + LocalBusiness JSON-LD.")
    if not has_authority_page:
        _add("aeo", "No About / Team / Credentials page found",
             "medium", [pages[0]["url"]] if pages else [],
             "About + team pages provide the expertise signals AI engines look for.",
             "Add an /about page with founding story, team, and credentials.",
             can_ai_fix=True, fix_kind="page_copy")

    # ---- Rubric scores
    def _check_score(passed, weight, label, detail=""):
        # DEPRECATED shim kept for readability; delegate to the strict version.
        return _check(passed, weight, label, detail)

    answer_readiness = [
        _check(has_faq, 40, "FAQ page or FAQPage schema present"),
        _check(question_headings >= 3, 30,
                "≥3 question-format headings across site",
                f"{question_headings} question headings"),
        _check(len(concise_pages) >= 1, 20,
                "≥1 page with question heading + substantive body",
                f"{len(concise_pages)} pages qualify"),
        _check(bool(memory.get("approved_claims")), 10,
                "Approved claims configured in AI memory"),
    ]
    entity_clarity = [
        _check(biz_name and name_in_title >= total * 0.5, 40,
                "Business name in ≥50% of page titles",
                f"{name_in_title}/{total} pages"),
        _check(name_in_h1 >= 1, 30, "Business name in an H1 on ≥1 page",
                f"{name_in_h1} H1 occurrences"),
        _check(bool(memory.get("services")), 30,
                "Services list configured in Company Profile"),
    ]
    structured_data = [
        _check(has_org, 40, "Organization/LocalBusiness JSON-LD detected"),
        _check(has_faq_schema, 25, "FAQPage schema detected"),
        _check(has_service, 20, "Service schema detected"),
        _check(len(types_present) >= 3, 15,
                "≥3 distinct schema types present",
                f"{len(types_present)} types: {', '.join(list(types_present)[:6])}"),
    ]
    authority = [
        _check(has_authority_page, 40, "About / Team / Credentials page exists"),
        _check(sum(p.get("word_count", 0) for p in pages) / total >= 350
                if pages else None, 30,
                "Average page depth ≥ 350 words",
                f"avg={round(sum(p.get('word_count',0) for p in pages)/max(1,total))}"),
        _check(bool(memory.get("phone_numbers")), 15,
                "Contact phone configured in Company Profile"),
        _check(len(pages) >= 5, 15, "Site has ≥5 crawlable pages",
                f"{len(pages)} pages"),
    ]
    question_coverage = [
        _check(len(question_pages) >= 3, 50,
                "≥3 pages have question-format headings",
                f"{len(question_pages)} pages"),
        _check(question_headings >= 10, 30,
                "≥10 question headings site-wide",
                f"{question_headings} found"),
        _check(has_faq, 20, "FAQ hub page present"),
    ]
    citation_readiness = [
        _check(has_org, 35, "Entity schema present (Organization/LocalBusiness)"),
        _check(profile_phone and phone_present_pages >= 1, 25,
                "Phone visible on ≥1 crawled page",
                f"{phone_present_pages} pages"),
        _check(profile_addr and addr_present_pages >= 1, 25,
                "Address visible on ≥1 crawled page",
                f"{addr_present_pages} pages"),
        _check(len(concise_pages) >= 1, 15,
                "≥1 page with citable Q&A structure"),
    ]

    def _score(checks):
        tw = sum(c["weight"] for c in checks) or 1
        return int(round(100 * sum(c["earned"] for c in checks) / tw))

    scores = {
        "aeo_answer_readiness": {"score": _score(answer_readiness), "checks": answer_readiness},
        "aeo_entity_clarity": {"score": _score(entity_clarity), "checks": entity_clarity},
        "aeo_structured_data": {"score": _score(structured_data), "checks": structured_data},
        "aeo_authority": {"score": _score(authority), "checks": authority},
        "aeo_question_coverage": {"score": _score(question_coverage), "checks": question_coverage},
        "aeo_citation_readiness": {"score": _score(citation_readiness), "checks": citation_readiness},
    }
    scores["aeo_overall"] = {
        "score": int(round(sum(s["score"] for s in scores.values()) / len(scores))),
        "checks": [{"label": f"{k} score", "weight": 100 // len(scores), "outcome": "pass",
                     "earned": scores[k]["score"] / len(scores), "detail": ""}
                    for k in scores],
    }
    return issues, scores


# ===========================================================================
# AI Question Discovery + coverage
# ===========================================================================

async def discover_questions(business: dict, memory: dict,
                              crawl: dict, count: int = 12) -> list[dict]:
    """LLM generates realistic customer questions grounded in business
    metadata + crawled content."""
    services = ", ".join(memory.get("services") or []) or "(not configured)"
    category = business.get("category", "")
    city = (memory.get("locations", [{}])[0] or {}).get("city") or ""
    system = (
        "You generate a realistic list of customer questions someone would ask "
        "an AI assistant like ChatGPT/Gemini when researching a business in the "
        "given category. Return ONLY a JSON array of "
        f"{count} objects: {{question: str, intent: 'informational'|'transactional'|"
        "'navigational', priority: 'high'|'medium'|'low'}}. Mix questions about "
        "services, pricing intent, hours, location, safety, insurance, comparisons. "
        "Do not include the business name in every question."
    )
    ctx = (f"Business: {business.get('name')}\nCategory: {category}\n"
           f"Services: {services}\nCity: {city}\n"
           f"Return ONLY the JSON array of {count} objects.")
    try:
        resp = await _chat(f"qdisc-{new_id('q')}", system).send_message(UserMessage(text=ctx))
        data = _extract_json(resp)
        if isinstance(data, list):
            out = []
            for i, item in enumerate(data[:count]):
                if isinstance(item, dict) and item.get("question"):
                    out.append({
                        "id": new_id("qn"),
                        "question": item["question"].strip(),
                        "intent": item.get("intent", "informational"),
                        "priority": item.get("priority", "medium"),
                        "source": "AI_ANALYSIS",
                    })
            if out:
                return out
    except Exception as e:
        logger.warning("question discovery failed: %s", e)
    # Deterministic fallback
    base = []
    for s in (memory.get("services") or [])[:6]:
        base.append({"id": new_id("qn"), "question": f"How much does {s} cost?",
                      "intent": "transactional", "priority": "high",
                      "source": "AI_ANALYSIS"})
        base.append({"id": new_id("qn"),
                      "question": f"Where can I get {s}" + (f" in {city}?" if city else "?"),
                      "intent": "navigational", "priority": "medium",
                      "source": "AI_ANALYSIS"})
    return base[:count]


def _question_keywords(q: str) -> list[str]:
    tokens = re.findall(r"[A-Za-z][A-Za-z0-9\-]{2,}", q.lower())
    stop = {"the", "a", "an", "of", "and", "or", "to", "for", "with",
             "in", "on", "at", "by", "is", "are", "do", "does", "how",
             "what", "why", "when", "where", "which", "who", "that",
             "this", "your", "our", "my", "me", "we", "you", "can", "should"}
    return [t for t in tokens if t not in stop and len(t) >= 3][:6]


def assess_question_coverage(question: dict, pages: list[dict]) -> dict:
    """Deterministic: match question keywords against page headings/titles.
    Return {status: strong|partial|missing, evidence_url, evidence_text}."""
    keywords = _question_keywords(question["question"])
    if not keywords:
        return {"status": "missing", "evidence_url": None, "evidence_text": None,
                 "matched_keywords": [], "source": "LIVE_WEBSITE"}
    best_url = None
    best_hits = 0
    best_text = None
    for p in pages:
        hay_parts = [p.get("title") or "",
                      *(p.get("h1") or []), *(p.get("h2") or []),
                      *(p.get("h3") or [])]
        hay = " ".join(hay_parts).lower()
        hits = sum(1 for k in keywords if k in hay)
        if hits > best_hits:
            best_hits = hits
            best_url = p["url"]
            for part in hay_parts:
                if any(k in part.lower() for k in keywords):
                    best_text = part[:180]
                    break
    coverage_ratio = best_hits / max(1, len(keywords))
    if coverage_ratio >= 0.6:
        status = "strong"
    elif coverage_ratio >= 0.3:
        status = "partial"
    else:
        status = "missing"
    return {"status": status, "evidence_url": best_url,
             "evidence_text": best_text,
             "matched_keywords": [k for k in keywords
                                    if best_text and k in (best_text or "").lower()],
             "match_ratio": round(coverage_ratio, 2),
             "source": "LIVE_WEBSITE"}


async def build_questions_block(business: dict, memory: dict,
                                 crawl: dict) -> list[dict]:
    questions = await discover_questions(business, memory, crawl, count=12)
    pages = [p for p in crawl.get("pages", []) or [] if p.get("reachable")]
    for q in questions:
        q["coverage"] = assess_question_coverage(q, pages)
    return questions


async def ai_answer_content(question: dict, business: dict,
                              memory: dict) -> dict:
    """Generate an FAQ-style answer for a specific question grounded in
    company data."""
    services = ", ".join(memory.get("services") or []) or "(not configured)"
    tone = memory.get("tone", "Warm & Professional")
    system = (
        f"You draft a customer-facing FAQ answer for {business.get('name')} "
        f"({business.get('category')}). Tone: {tone}. Ground strictly in "
        "provided facts; if unknown, say we'll confirm — never invent prices, "
        "staff, or claims. Return JSON: {question, answer (60-120 words), "
        "suggested_heading}."
    )
    prompt = (f"Question: {question['question']}\nServices: {services}\n"
              f"Approved claims: {', '.join(memory.get('approved_claims', []) or []) or '(none)'}")
    try:
        resp = await _chat(f"ans-{new_id('a')}", system).send_message(UserMessage(text=prompt))
        data = _extract_json(resp)
        if isinstance(data, dict) and data.get("answer"):
            return {"question": data.get("question") or question["question"],
                    "answer": data["answer"],
                    "suggested_heading": data.get("suggested_heading")
                                            or question["question"],
                    "source": "AI_ANALYSIS"}
    except Exception as e:
        logger.warning("ai_answer failed: %s", e)
    return {"question": question["question"],
             "answer": "[AI answer unavailable — please retry.]",
             "suggested_heading": question["question"],
             "source": "AI_ANALYSIS"}


# ===========================================================================
# GEO / AI-Search readiness
# ===========================================================================

async def collect_external_signals(business: dict,
                                    profile: dict) -> dict:
    """Real external-citation lookups via Phase 5 sources: Nominatim,
    Wikipedia, Wikidata."""
    city = ((memory := profile) and profile.get("city")) or business.get("city") or ""
    tasks = [
        ph5_search.nominatim_search(business.get("name", ""), city),
        ph5_search.wikipedia_lookup(business.get("name", "")),
        ph5_search.wikidata_entity(business.get("name", "")),
    ]
    try:
        nom, wiki, wd = await asyncio.gather(*tasks, return_exceptions=True)
    except Exception:
        nom, wiki, wd = [], None, None

    def _safe(v, default):
        return default if isinstance(v, Exception) else v

    nom = _safe(nom, [])
    wiki = _safe(wiki, None)
    wd = _safe(wd, None)

    return {
        "nominatim": {"present": bool(nom), "count": len(nom) if isinstance(nom, list) else 0,
                       "top": (nom or [])[:1] if isinstance(nom, list) else [],
                       "source": "PUBLIC_WEB_DATA"},
        "wikipedia": {"present": bool(wiki), "url": (wiki or {}).get("url"),
                       "source": "PUBLIC_WEB_DATA"},
        "wikidata": {"present": bool(wd), "id": (wd or {}).get("id"),
                       "socials": (wd or {}).get("socials", {}),
                       "source": "PUBLIC_WEB_DATA"},
    }


def analyse_geo(crawl: dict, business: dict, profile: dict,
                 memory: dict, aeo_scores: dict,
                 external: dict) -> tuple[list[dict], dict]:
    issues: list[dict] = []
    pages = [p for p in crawl.get("pages", []) or [] if p.get("reachable")]
    total = max(1, len(pages))

    def _check(passed, weight, label, detail=""):
        # Strict version — mirrors analyse_aeo._check semantics.
        if passed is None:
            return {"label": label, "weight": weight, "outcome": "not_applicable",
                     "earned": weight, "detail": detail}
        passed = bool(passed)
        return {"label": label, "weight": weight,
                 "outcome": "pass" if passed else "fail",
                 "earned": weight if passed else 0,
                 "detail": detail}

    # Entity strength: schema + external presence
    types_present = set()
    for p in pages:
        for t in (p.get("structured_data_types") or []):
            types_present.add((t or "").lower())
    has_org = any("organization" in t or "localbusiness" in t for t in types_present)

    ext_signals = sum(1 for e in ("nominatim", "wikipedia", "wikidata")
                       if external.get(e, {}).get("present"))

    entity_strength = [
        _check(has_org, 40, "Organization/LocalBusiness schema present"),
        _check(ext_signals >= 1, 30,
                "≥1 external citation (Nominatim / Wikipedia / Wikidata)",
                f"{ext_signals} sources found"),
        _check(bool(business.get("website_url") or profile.get("website")), 15,
                "Website URL configured"),
        _check(bool(memory.get("services")), 15,
                "Services list configured"),
    ]

    # Topical coverage
    services = memory.get("services") or []
    covered = 0
    if services:
        body_all = " ".join(f"{p.get('title','')} {' '.join(p.get('h1') or [])} "
                             f"{' '.join(p.get('h2') or [])}" for p in pages).lower()
        for s in services:
            if s.lower() in body_all:
                covered += 1
    topical_coverage = [
        _check(services and covered == len(services), 40,
                "All configured services surface in site content",
                f"{covered}/{len(services)} covered"),
        _check(sum(p.get("word_count", 0) for p in pages) / total >= 350
                if pages else None, 30,
                "Average page depth ≥ 350 words",
                f"avg={round(sum(p.get('word_count',0) for p in pages)/max(1,total))}"),
        _check(len(pages) >= 5, 30,
                "≥5 crawlable pages providing topic surface",
                f"{len(pages)} pages"),
    ]

    external_citations = [
        _check(external.get("nominatim", {}).get("present"), 35,
                "OpenStreetMap (Nominatim) listing present"),
        _check(external.get("wikipedia", {}).get("present"), 30,
                "Wikipedia article present",
                external.get("wikipedia", {}).get("url") or ""),
        _check(external.get("wikidata", {}).get("present"), 35,
                "Wikidata entity present",
                external.get("wikidata", {}).get("id") or ""),
    ]

    # Business consistency: profile phone/address ↔ crawl
    profile_phone = _norm_phone(profile.get("phone") or business.get("phone"))
    phone_pages = 0
    if profile_phone:
        for p in pages:
            hay = re.sub(r"\D", "", " ".join(filter(None, [p.get("title"),
                                                             " ".join(p.get("h1") or []),
                                                             " ".join(p.get("h2") or []),
                                                             " ".join(p.get("h3") or [])])))
            if profile_phone in hay:
                phone_pages += 1
    profile_addr = (profile.get("address") or business.get("address") or "").strip().lower()
    addr_pages = 0
    if profile_addr:
        street = profile_addr.split(",")[0].strip()[:24]
        for p in pages:
            hay = " ".join(filter(None, [p.get("title"),
                                          " ".join(p.get("h1") or []),
                                          " ".join(p.get("h2") or []),
                                          " ".join(p.get("h3") or [])])).lower()
            if street and street in hay:
                addr_pages += 1
    business_consistency = [
        _check(profile_phone and phone_pages >= 1, 40,
                "Phone visible on ≥1 crawled page",
                f"{phone_pages} pages"),
        _check(profile_addr and addr_pages >= 1, 40,
                "Address visible on ≥1 crawled page",
                f"{addr_pages} pages"),
        _check(bool(profile.get("website")), 20,
                "Website URL captured in Company Profile"),
    ]

    # Authority
    about_urls = [p["url"] for p in pages
                    if any(k in (p.get("url") or "").lower()
                            for k in ("about", "team", "staff"))]
    authority = [
        _check(bool(about_urls), 35, "About / Team page present"),
        _check(ext_signals >= 2, 30,
                "≥2 external signals corroborate the entity",
                f"{ext_signals}/3 sources"),
        _check(len(pages) >= 8, 20,
                "≥8 crawled pages indicate substantive presence",
                f"{len(pages)} pages"),
        _check(sum(p.get("word_count", 0) for p in pages) >= 2000
                if pages else None, 15,
                "Site content ≥ 2000 words total",
                f"{sum(p.get('word_count',0) for p in pages)} words"),
    ]

    # AI answer readiness — mirror AEO overall
    ai_readiness_val = (aeo_scores.get("aeo_overall", {}) or {}).get("score", 0)
    ai_readiness_checks = [
        _check(ai_readiness_val >= 70, 60,
                "AEO overall score ≥ 70",
                f"aeo_overall={ai_readiness_val}"),
        _check(ai_readiness_val >= 40, 40,
                "AEO overall score ≥ 40 (baseline answer-readiness)",
                f"aeo_overall={ai_readiness_val}"),
    ]

    # Issues from findings
    if ext_signals == 0:
        issues.append({
            "id": new_id("iss"), "category": "geo",
            "title": "No external citations found (Wikipedia / Wikidata / Nominatim)",
            "severity": "high", "impact": "high",
            "affected_pages": [], "affected_count": 0,
            "why_matters": "External corroboration is a key signal for AI answer engines.",
            "recommended_fix": ("Add the business to OpenStreetMap, create a "
                                 "Wikipedia stub (if notable), and register a "
                                 "Wikidata item. Ensure all list identical NAP data."),
            "can_ai_fix": False, "source": "PUBLIC_WEB_DATA",
        })
    if not has_org:
        issues.append({
            "id": new_id("iss"), "category": "geo",
            "title": "Missing Organization/LocalBusiness schema (entity strength)",
            "severity": "high", "impact": "high",
            "affected_pages": [p["url"] for p in pages[:3]],
            "affected_count": min(3, len(pages)),
            "why_matters": "Entity schema is the single strongest structured signal.",
            "recommended_fix": "Add Organization JSON-LD with sameAs pointing to your social profiles.",
            "can_ai_fix": True, "fix_kind": "schema", "source": "LIVE_WEBSITE",
        })

    def _score(checks):
        tw = sum(c["weight"] for c in checks) or 1
        return int(round(100 * sum(c["earned"] for c in checks) / tw))

    scores = {
        "geo_entity_strength": {"score": _score(entity_strength), "checks": entity_strength},
        "geo_authority": {"score": _score(authority), "checks": authority},
        "geo_topical_coverage": {"score": _score(topical_coverage), "checks": topical_coverage},
        "geo_external_citations": {"score": _score(external_citations), "checks": external_citations},
        "geo_business_consistency": {"score": _score(business_consistency), "checks": business_consistency},
        "geo_ai_answer_readiness": {"score": _score(ai_readiness_checks), "checks": ai_readiness_checks},
    }
    scores["geo_overall"] = {
        "score": int(round(sum(s["score"] for s in scores.values()) / len(scores))),
        "checks": [{"label": k, "weight": 100 // len(scores), "outcome": "pass",
                     "earned": scores[k]["score"] / len(scores), "detail": ""}
                    for k in scores],
    }
    return issues, scores


# ===========================================================================
# AI Visibility Probes
# ===========================================================================

async def _probe_one(engine: dict, query: str, business_name: str,
                       competitor_names: list[str]) -> dict:
    system = (
        "You are answering a real user's search query. Respond factually "
        "in 3-5 sentences and, if applicable, mention 2-4 businesses by "
        "name that would satisfy the query. If unsure, say so honestly."
    )
    try:
        resp = await _chat(f"vis-{new_id('v')}", system,
                             provider=engine["provider"],
                             model=engine["model"]).send_message(
            UserMessage(text=query))
        text = (resp or "").strip()
    except Exception as e:
        return {"engine_key": engine["key"], "engine_label": engine["label"],
                "query": query, "response_text": "",
                "error": str(e)[:200],
                "business_mentioned": False,
                "competitors_mentioned": [],
                "checked_at": utcnow().isoformat(),
                "source": "AI_VISIBILITY_TEST",
                "disclaimer": AI_VISIBILITY_DISCLAIMER}
    low = text.lower()
    b_mention = _norm_name(business_name) in _norm_name(text)
    comp_hits = [c for c in competitor_names
                 if c and _norm_name(c) in _norm_name(text)]
    return {
        "engine_key": engine["key"],
        "engine_label": engine["label"],
        "query": query,
        "response_text": text[:1200],
        "business_mentioned": b_mention,
        "competitors_mentioned": comp_hits,
        "checked_at": utcnow().isoformat(),
        "source": "AI_VISIBILITY_TEST",
        "disclaimer": AI_VISIBILITY_DISCLAIMER,
    }


async def run_visibility_probes(business: dict, queries: list[str],
                                  competitor_names: list[str],
                                  engines: Optional[list[dict]] = None) -> list[dict]:
    engines = engines or AI_ENGINES
    out: list[dict] = []
    for q in queries:
        tasks = [_probe_one(e, q, business.get("name", ""), competitor_names)
                  for e in engines]
        results = await asyncio.gather(*tasks)
        out.extend(results)
    return out


# ===========================================================================
# Competitor analysis
# ===========================================================================

async def suggest_competitors(business: dict, memory: dict,
                                count: int = 5) -> list[dict]:
    city = (memory.get("locations", [{}])[0] or {}).get("city") or business.get("city") or ""
    system = (
        "Suggest realistic local competitors for the given business. Return "
        "ONLY a JSON array of objects with keys 'name' and 'reason' (short). "
        "Do not include the business itself. Prefer businesses that could "
        "plausibly appear in the same local search."
    )
    ctx = (f"Business: {business.get('name')}\nCategory: {business.get('category')}\n"
           f"City: {city}\nCount: {count}")
    try:
        resp = await _chat(f"cmp-{new_id('c')}", system).send_message(UserMessage(text=ctx))
        data = _extract_json(resp)
        if isinstance(data, list):
            return [{"id": new_id("cmp"), "name": x["name"],
                      "reason": x.get("reason", ""), "source": "AI_ANALYSIS",
                      "auto_suggested": True}
                     for x in data[:count] if isinstance(x, dict) and x.get("name")]
    except Exception as e:
        logger.warning("suggest_competitors failed: %s", e)
    return []


async def analyse_competitor(comp: dict) -> dict:
    """Fetch competitor homepage + shallow crawl + external signals."""
    website = comp.get("website")
    result: dict = {"id": comp.get("id"), "name": comp["name"],
                     "website": website, "source": "LIVE_WEBSITE"}
    if website:
        try:
            crawl = await seo.crawl_website(website, max_pages=5)
            reachable = [p for p in crawl.get("pages", []) if p.get("reachable")]
            if reachable:
                home = reachable[0]
                result["homepage"] = {
                    "url": home.get("final_url"),
                    "title": home.get("title"),
                    "meta_description": home.get("meta_description"),
                    "word_count": home.get("word_count"),
                    "h1_count": home.get("h1_count"),
                    "has_schema": home.get("has_schema"),
                    "structured_data_types": home.get("structured_data_types"),
                    "has_viewport": home.get("has_viewport"),
                    "https": home.get("https"),
                }
                result["pages_crawled"] = len(reachable)
                result["total_words"] = sum(p.get("word_count", 0) for p in reachable)
                result["schemas_present"] = list({t for p in reachable
                                                    for t in (p.get("structured_data_types") or [])})
                result["has_faq"] = any("faq" in (p.get("url") or "").lower()
                                         for p in reachable)
            result["sitemap_urls_count"] = len(crawl.get("sitemap_urls") or [])
        except Exception as e:
            result["error"] = str(e)[:200]
    # External signals
    try:
        nom = await ph5_search.nominatim_search(comp["name"], "")
        wiki = await ph5_search.wikipedia_lookup(comp["name"])
        wd = await ph5_search.wikidata_entity(comp["name"])
        result["external_signals"] = {
            "nominatim_count": len(nom or []) if isinstance(nom, list) else 0,
            "wikipedia_present": bool(wiki),
            "wikidata_present": bool(wd),
        }
    except Exception:
        result["external_signals"] = {"error": "lookup_failed"}
    return result


async def build_competitor_comparison(business_analysis: dict,
                                        competitors_analysis: list[dict]) -> dict:
    """AI writes the narrative — grounded in the measured data only."""
    ctx = {
        "business": {
            "name": business_analysis.get("name"),
            "pages_crawled": business_analysis.get("pages_crawled"),
            "total_words": business_analysis.get("total_words"),
            "schemas": business_analysis.get("schemas_present"),
            "has_faq": business_analysis.get("has_faq"),
            "external": business_analysis.get("external_signals"),
        },
        "competitors": [
            {"name": c.get("name"),
             "pages_crawled": c.get("pages_crawled"),
             "total_words": c.get("total_words"),
             "schemas": c.get("schemas_present"),
             "has_faq": c.get("has_faq"),
             "external": c.get("external_signals")}
            for c in competitors_analysis
        ],
    }
    system = (
        "You compare a business vs competitors using ONLY the measured data "
        "provided. NEVER invent metrics. Return JSON: "
        "{doing_better: [str,...] (what competitors do better), "
        "recommendations: [str,...] (what actions can improve our visibility)}."
    )
    try:
        resp = await _chat(f"cmpn-{new_id('n')}", system).send_message(UserMessage(text=json.dumps(ctx)))
        data = _extract_json(resp)
        if isinstance(data, dict):
            return {
                "doing_better": data.get("doing_better", []),
                "recommendations": data.get("recommendations", []),
                "source": "AI_ANALYSIS",
            }
    except Exception as e:
        logger.warning("competitor narrative failed: %s", e)
    return {"doing_better": [], "recommendations": [], "source": "AI_ANALYSIS"}


# ===========================================================================
# Overall Digital Visibility composite score
# ===========================================================================

DIGITAL_VISIBILITY_WEIGHTS = {
    "website_health": 8,
    "technical_seo": 10,
    "on_page_seo": 10,
    "content_seo": 10,
    "local_seo": 10,
    "keyword_opportunities": 5,
    "aeo_overall": 15,
    "geo_overall": 15,
    "ai_visibility": 12,
    "psi_headline": 5,
}


def compute_digital_visibility(scores: dict, ai_visibility_score: int) -> dict:
    checks = []
    total_w = 0
    earned = 0
    for k, w in DIGITAL_VISIBILITY_WEIGHTS.items():
        if k == "ai_visibility":
            val = ai_visibility_score
        elif k == "psi_headline":
            val = scores.get("website_health", {}).get("score", 0)
        else:
            val = scores.get(k, {}).get("score", 0)
        pass_ = val >= 60
        checks.append({
            "label": f"{k} score contribution",
            "weight": w, "outcome": "pass" if pass_ else "fail",
            "earned": round(w * val / 100, 2),
            "detail": f"score={val}"})
        total_w += w
        earned += w * val / 100
    return {"score": int(round(100 * earned / total_w)),
             "checks": checks}


def ai_visibility_score_from_probes(probes: list[dict],
                                     business_name: str) -> int:
    """Score = % of probes where business_mentioned. Probes with an `error`
    field (engine unavailable) are EXCLUDED from the denominator — a failed
    engine must not be penalised as 'not mentioned'."""
    valid = [p for p in (probes or []) if not p.get("error")]
    if not valid:
        return 0
    mentioned = sum(1 for p in valid if p.get("business_mentioned"))
    return int(round(100 * mentioned / len(valid)))
