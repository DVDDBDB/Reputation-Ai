"""AI Business Audit — 12 section scores + issues + prioritised action plan.

Uses the confirmed BusinessProfile: fetches the website (real), scores basic
technical signals rule-based; then asks the LLM to produce per-section scores +
detailed issues for GBP / Maps / social / AEO / GEO / AI Search / Content.
Every generated data point carries a provenance label per the honesty rules.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

from llm_client import LlmChat, UserMessage

from db import Audit, AuditIssue, db, new_id, utcnow
from discovery import _fetch_meta, _extract_json



SECTIONS = [
    "website", "seo", "gbp", "gmaps", "aeo", "geo", "ai_search",
    "instagram", "facebook", "linkedin", "reviews", "content",
]

SECTION_LABELS = {
    "website": "Website",
    "seo": "SEO",
    "gbp": "Google Business",
    "gmaps": "Google Maps",
    "aeo": "AEO (Answer Engine Optimisation)",
    "geo": "GEO (Generative Engine Optimisation)",
    "ai_search": "AI Search (ChatGPT, Gemini, Perplexity)",
    "instagram": "Instagram",
    "facebook": "Facebook",
    "linkedin": "LinkedIn",
    "reviews": "Reviews",
    "content": "Content",
}


def _chat(session_id: str, system: str) -> LlmChat:
    return LlmChat(session_id=session_id,
                   system_message=system)


def _safe_score(v) -> int:
    try:
        return max(0, min(100, int(float(v))))
    except (TypeError, ValueError):
        return 40


ISSUE_TEXT_FIELDS = ("title", "what_good", "what_missing", "what_incorrect", "why_matters",
                     "recommended_correction", "current_value", "fix_field")


def _clean_issue(issue, section: str, status: str):
    """Coerce one AI-produced issue into a valid AuditIssue payload (or drop it)."""
    if not isinstance(issue, dict):
        return None
    out = {k: v for k, v in issue.items() if v is not None}
    for k in ISSUE_TEXT_FIELDS:
        if k in out and not isinstance(out[k], str):
            out[k] = str(out[k])
    if not out.get("title"):
        return None
    if out.get("severity") not in ("low", "medium", "high", "critical"):
        out["severity"] = "medium"
    if out.get("fix_target") not in ("memory", "business", "copy_paste"):
        out["fix_target"] = "copy_paste"
    # Only fields the app knows how to write may be targeted by an auto-fix.
    allowed = {"memory": {"brand_voice", "tone", "review_response_style"},
               "business": {"description", "phone", "address", "website", "name", "category"}}
    if out["fix_target"] in allowed and out.get("fix_field") not in allowed[out["fix_target"]]:
        out["fix_target"] = "copy_paste"
    out["ai_fixable"] = bool(out.get("ai_fixable"))
    out["section"] = section
    out.setdefault("status", status)
    return out


def _status_from_score(s: int) -> str:
    if s >= 75:
        return "Good"
    if s >= 45:
        return "Needs Improvement"
    return "Critical"


def _score_website_rule_based(meta: dict) -> tuple[int, list[dict]]:
    """Deterministic scoring based on real signals from the fetched HTML."""
    if not meta or not meta.get("reachable"):
        return 15, [{
            "section": "website", "title": "Website not reachable",
            "severity": "high", "status": "Critical",
            "what_missing": "The website URL provided does not respond or errored.",
            "why_matters": "Customers land on a broken site and leave.",
            "recommended_correction": "Verify the domain, DNS, and hosting. Or update the website URL on your profile.",
            "ai_fixable": False, "fix_target": "copy_paste",
            "provenance": "Live Connected Data",
        }]
    score = 100
    issues: list[dict] = []
    if not meta.get("title") or len(meta.get("title", "")) < 15:
        score -= 12
        issues.append({
            "section": "website", "title": "Weak or missing page title",
            "severity": "medium", "status": "Needs Improvement",
            "what_missing": "Title tag is missing or too short (<15 chars).",
            "current_value": meta.get("title") or "",
            "why_matters": "The title is the biggest single SEO signal and is what shows in Google results.",
            "recommended_correction": "Write a 50-60 character title that includes the business name + city + primary service.",
            "ai_fixable": True, "fix_target": "copy_paste", "fix_field": "title",
            "provenance": "Live Connected Data",
        })
    if not meta.get("description") or len(meta.get("description", "")) < 60:
        score -= 12
        issues.append({
            "section": "seo", "title": "Missing or weak meta description",
            "severity": "medium", "status": "Needs Improvement",
            "what_missing": "Meta description absent or under 60 characters.",
            "current_value": meta.get("description") or "",
            "why_matters": "Meta description drives click-through from Google.",
            "recommended_correction": "Write a 140-160 character summary highlighting your service + location + call to action.",
            "ai_fixable": True, "fix_target": "copy_paste", "fix_field": "meta_description",
            "provenance": "Live Connected Data",
        })
    if not meta.get("has_viewport"):
        score -= 10
        issues.append({
            "section": "website", "title": "Mobile viewport not set",
            "severity": "high", "status": "Critical",
            "what_missing": "No <meta name=\"viewport\"> tag detected.",
            "why_matters": "The site won't render correctly on phones, hurting SEO and conversions.",
            "recommended_correction": "Add: <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">.",
            "ai_fixable": False, "fix_target": "copy_paste",
            "provenance": "Live Connected Data",
        })
    if not meta.get("has_schema"):
        score -= 8
        issues.append({
            "section": "aeo", "title": "No JSON-LD structured data",
            "severity": "medium", "status": "Needs Improvement",
            "what_missing": "No <script type=\"application/ld+json\"> schema markup found.",
            "why_matters": "Schema markup is essential for AI search visibility (ChatGPT, Gemini, Perplexity, Google AI Overviews).",
            "recommended_correction": "Add LocalBusiness schema with name, address, phone, hours, and reviews.",
            "ai_fixable": True, "fix_target": "copy_paste", "fix_field": "schema",
            "provenance": "Live Connected Data",
        })
    if meta.get("html_length", 0) < 2000:
        score -= 8
        issues.append({
            "section": "content", "title": "Very light homepage content",
            "severity": "medium", "status": "Needs Improvement",
            "what_missing": f"Only {meta.get('html_length', 0)} bytes of HTML on the homepage.",
            "why_matters": "Thin content ranks poorly and gives AI search engines nothing to cite.",
            "recommended_correction": "Add a 200-400 word introduction, service highlights, and a location paragraph.",
            "ai_fixable": True, "fix_target": "copy_paste", "fix_field": "homepage_copy",
            "provenance": "Live Connected Data",
        })
    return max(5, score), issues


async def _ai_score_and_issues(profile: dict, business: dict, memory: dict,
                               website_meta: dict) -> dict:
    """Ask the LLM for scores + issues on non-website sections."""
    system = (
        "You are an AI business audit engine. Return ONLY a JSON object with "
        "the following exact shape:\n"
        "{ 'sections': { <section_key>: { 'score': int 0-100, 'status': 'Good'|'Needs Improvement'|'Critical', "
        "'issues': [ { 'title': str, 'severity': 'low'|'medium'|'high'|'critical', "
        "'what_good': str, 'what_missing': str, 'what_incorrect': str, "
        "'why_matters': str, 'recommended_correction': str, 'ai_fixable': bool, "
        "'fix_target': 'memory'|'business'|'copy_paste', 'fix_field': str|null, "
        "'current_value': str, 'provenance': 'Publicly Discovered Data'|'AI Analysis' } ] } } }\n"
        "Sections must include EXACTLY: seo, gbp, gmaps, aeo, geo, ai_search, "
        "instagram, facebook, linkedin, reviews, content. Give each 0-3 "
        "issues (fewer if the section is truly Good). Base scores on the "
        "concrete data provided. Where data is not provided (e.g. no "
        "Instagram handle), score that section low with a Critical issue "
        "explaining what's missing. Provenance MUST be 'AI Analysis' for any "
        "field you did not directly observe (e.g. GBP details, since no live "
        "connector is available yet). Do NOT invent specific numbers of "
        "followers or reviews you didn't see. When 'observed_presence' contains "
        "metrics (rating, review_count, followers, failed checks), base the gbp, "
        "gmaps, reviews, instagram, facebook and linkedin scores on them and use "
        "provenance 'Publicly Discovered Data' for issues drawn from them."
    )
    ctx = {
        "business": {"name": business["name"], "category": business.get("category")},
        "profile": {
            "website": profile.get("website"),
            "phone": profile.get("phone"),
            "address": profile.get("address"),
            "description": profile.get("description"),
            "hours": profile.get("hours"),
            "instagram": profile.get("instagram"),
            "facebook": profile.get("facebook"),
            "linkedin": profile.get("linkedin"),
            "google_business": profile.get("google_business"),
        },
        "memory": {
            "brand_voice": memory.get("brand_voice"),
            "tone": memory.get("tone"),
            "services": memory.get("services", []),
            "approved_claims": memory.get("approved_claims", []),
        },
        "observed_presence": profile.get("presence_facts") or {},
        "website_meta": {
            "reachable": website_meta.get("reachable"),
            "title": website_meta.get("title"),
            "description": website_meta.get("description"),
            "has_schema": website_meta.get("has_schema"),
            "has_viewport": website_meta.get("has_viewport"),
        },
    }
    chat = _chat(f"audit-{new_id('a')}", system)
    try:
        resp = await chat.send_message(UserMessage(text=json.dumps(ctx)))
        data = _extract_json(resp)
        if isinstance(data, dict) and "sections" in data:
            return data["sections"]
    except Exception:
        pass

    # Deterministic fallback
    fallback = {}
    for s in ("seo", "gbp", "gmaps", "aeo", "geo", "ai_search",
              "instagram", "facebook", "linkedin", "reviews", "content"):
        present = False
        if s == "instagram":
            present = bool(profile.get("instagram"))
        elif s == "facebook":
            present = bool(profile.get("facebook"))
        elif s == "linkedin":
            present = bool(profile.get("linkedin"))
        elif s == "content":
            present = bool(website_meta.get("reachable") and website_meta.get("html_length", 0) > 2000)
        score = 65 if present else 30
        fallback[s] = {
            "score": score,
            "status": _status_from_score(score),
            "issues": [] if present else [{
                "title": f"{SECTION_LABELS.get(s, s)} needs setup",
                "severity": "medium",
                "what_missing": f"No {SECTION_LABELS.get(s, s).lower()} data connected or provided.",
                "why_matters": "Missing signal reduces discoverability and AI search visibility.",
                "recommended_correction": f"Add or claim your {SECTION_LABELS.get(s, s)} profile and link it here.",
                "ai_fixable": False,
                "fix_target": "copy_paste",
                "provenance": "AI Analysis",
            }],
        }
    return fallback


def _build_action_plan(issues: list[dict]) -> list[dict]:
    plan: list[dict] = []
    severity_rank = {"critical": 4, "high": 3, "medium": 2, "low": 1}
    sorted_issues = sorted(issues, key=lambda i: -severity_rank.get(i.get("severity", "medium"), 2))
    for iss in sorted_issues[:8]:
        impact = "High" if iss.get("severity") in ("critical", "high") else "Medium"
        plan.append({
            "issue_id": iss["id"],
            "title": iss["title"],
            "section": iss["section"],
            "impact": impact,
            "action_kind": "fix_with_ai" if iss.get("ai_fixable") else "review",
            "action_label": "Fix with AI" if iss.get("ai_fixable") else "Review",
            "provenance": iss.get("provenance", "AI Analysis"),
        })
    return plan


async def run_audit(tenant_id: str, business_id: str) -> dict:
    business = await db.businesses.find_one({"tenant_id": tenant_id, "id": business_id}, {"_id": 0})
    profile = await db.business_profiles.find_one({"business_id": business_id}, {"_id": 0}) or {}
    memory = await db.ai_memories.find_one({"business_id": business_id}, {"_id": 0}) or {}
    # Businesses created via discovery keep their approved handles on the
    # business document — fall back to those so the audit never runs empty.
    for pkey, bkey in (("website", "website_url"), ("phone", "phone"), ("address", "address"),
                       ("description", "business_description"), ("instagram", "instagram_url"),
                       ("facebook", "facebook_url"), ("linkedin", "linkedin_url"),
                       ("google_business", "google_business_url")):
        if not profile.get(pkey) and business.get(bkey):
            profile[pkey] = business[bkey]
    # Finished analyses, or the one currently running its final audit step.
    presence = await db.presence_analyses.find_one(
        {"tenant_id": tenant_id, "business_id": business_id,
         "$or": [{"status": "done"}, {"status": "running", "stage": "audit"}]},
        {"_id": 0, "platforms": 1, "consistency": 1}, sort=[("created_at", -1)])
    if presence:
        profile["presence_facts"] = {
            p: {"status": r.get("status"), "source": r.get("source"), "score": r.get("score"),
                "metrics": {k: v for k, v in (r.get("metrics") or {}).items()
                            if k not in ("recent_reviews", "hours", "socials_linked")},
                "failed_checks": [c["label"] for c in r.get("checks") or [] if c["status"] == "fail"]}
            for p, r in (presence.get("platforms") or {}).items() if isinstance(r, dict)}

    website = profile.get("website")
    website_meta: dict = {}
    if website:
        website_meta = await _fetch_meta(website)

    website_score, website_issues_raw = _score_website_rule_based(website_meta)
    ai_sections = await _ai_score_and_issues(profile, business, memory, website_meta)

    # Assemble section scores + issues
    section_scores = {"website": {"score": website_score, "status": _status_from_score(website_score)}}
    all_issues: list[dict] = []
    for raw in website_issues_raw:
        issue = AuditIssue(**raw).to_mongo()
        all_issues.append(issue)

    for sec in ("seo", "gbp", "gmaps", "aeo", "geo", "ai_search",
                "instagram", "facebook", "linkedin", "reviews", "content"):
        sec_data = ai_sections.get(sec) if isinstance(ai_sections, dict) else None
        if not isinstance(sec_data, dict):
            sec_data = {"score": 40, "status": "Needs Improvement", "issues": []}
        score = _safe_score(sec_data.get("score"))
        status = sec_data.get("status")
        if status not in ("Good", "Needs Improvement", "Critical"):
            status = _status_from_score(score)
        section_scores[sec] = {"score": score, "status": status}
        for issue in sec_data.get("issues") or []:
            clean = _clean_issue(issue, sec, status)
            if clean:
                all_issues.append(AuditIssue(**clean).to_mongo())

    overall = int(sum(s["score"] for s in section_scores.values()) / len(section_scores))
    action_plan = _build_action_plan(all_issues)

    provenance_summary: dict = {}
    for iss in all_issues:
        p = iss.get("provenance", "AI Analysis")
        provenance_summary[p] = provenance_summary.get(p, 0) + 1

    audit_doc = Audit(
        tenant_id=tenant_id,
        business_id=business_id,
        overall_score=overall,
        section_scores=section_scores,
        issues=all_issues,
        action_plan=action_plan,
        website_meta=website_meta,
        provenance_summary=provenance_summary,
    )
    doc = audit_doc.to_mongo()
    await db.audits.insert_one(doc)
    doc.pop("_id", None)
    return doc


async def generate_fix(audit_doc: dict, issue_id: str, business: dict,
                       profile: dict, memory: dict) -> dict:
    """Generate AI proposed value for a given issue."""
    issue = next((i for i in audit_doc["issues"] if i["id"] == issue_id), None)
    if not issue:
        return {"error": "issue_not_found"}

    system = (
        "You generate a single concrete correction for a business-audit issue. "
        "Return ONLY JSON: {proposed_value: str, notes: str}. proposed_value is "
        "the exact new text (max 240 chars for meta description, 60 chars for "
        "titles, 150 chars for social bios, 400 chars for long-form). Do not "
        "invent specific facts (e.g., don't claim they've been in business X "
        "years unless the memory says so). Use only the business memory "
        "provided."
    )
    ctx = {
        "business": {"name": business["name"], "category": business.get("category")},
        "profile": {k: profile.get(k) for k in
                    ("website", "phone", "address", "description", "hours")},
        "memory": memory,
        "issue": {
            "section": issue["section"], "title": issue["title"],
            "what_missing": issue.get("what_missing"),
            "what_incorrect": issue.get("what_incorrect"),
            "recommended_correction": issue.get("recommended_correction"),
            "current_value": issue.get("current_value", ""),
            "fix_field": issue.get("fix_field"),
        },
    }
    chat = _chat(f"fix-{new_id('f')}", system)
    try:
        resp = await chat.send_message(UserMessage(text=json.dumps(ctx)))
        data = _extract_json(resp)
        if isinstance(data, dict) and "proposed_value" in data:
            return {"proposed_value": data["proposed_value"],
                    "notes": data.get("notes", ""),
                    "current_value": issue.get("current_value", ""),
                    "fix_target": issue.get("fix_target", "copy_paste"),
                    "fix_field": issue.get("fix_field"),
                    "provenance": "AI Recommendation"}
    except Exception:
        pass
    # Fallback
    return {"proposed_value": issue.get("recommended_correction",
                                        "Update this field."),
            "notes": "",
            "current_value": issue.get("current_value", ""),
            "fix_target": issue.get("fix_target", "copy_paste"),
            "fix_field": issue.get("fix_field"),
            "provenance": "AI Recommendation"}
