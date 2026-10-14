"""Phase 7 — Google Search Console + Google Analytics connection service.

Honest architecture:
- Real Google OAuth 2.0 flow endpoints (auth URL builder + code exchange).
- If GOOGLE_OAUTH_CLIENT_ID / SECRET are NOT set in env, the endpoints honestly
  return `configured=False` with setup instructions — no fake connected state.
- On real success, tokens are encrypted at rest (Fernet, same key as WhatsApp)
  and only masked last-4 is returned to the frontend.
- Verify calls hit the real googleapis endpoints; only 200 flips status to
  `connected`.
"""
from __future__ import annotations

import hashlib
import logging
import os
import secrets
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlencode

import httpx

from db import db, new_id, utcnow
from whatsapp import encrypt_token, decrypt_token, mask_token

logger = logging.getLogger("locallift.google")

GOOGLE_OAUTH_CLIENT_ID = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "")
GOOGLE_OAUTH_CLIENT_SECRET = os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "")

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
GSC_SITES_URL = "https://searchconsole.googleapis.com/webmasters/v3/sites"
GA4_ACCOUNTS_URL = "https://analyticsadmin.googleapis.com/v1beta/accountSummaries"
GSC_QUERY_URL = "https://searchconsole.googleapis.com/webmasters/v3/sites/{site}/searchAnalytics/query"
GA4_REPORT_URL = "https://analyticsdata.googleapis.com/v1beta/{prop}:runReport"

SCOPES = {
    "gsc": "https://www.googleapis.com/auth/webmasters.readonly",
    "ga4": "https://www.googleapis.com/auth/analytics.readonly",
}


def is_configured() -> bool:
    return bool(GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET)


async def get_status_public(tenant_id: str, business_id: str) -> dict:
    """Return honest connection status for both GSC and GA4."""
    out = {"configured": is_configured(), "gsc": {}, "ga4": {}}
    for provider in ("gsc", "ga4"):
        doc = await db.google_connections.find_one(
            {"tenant_id": tenant_id, "business_id": business_id,
             "provider": provider}, {"_id": 0})
        if not doc:
            out[provider] = {
                "status": "not_connected",
                "mode": "not_connected",
                "honesty_label": ("Not connected — connect to see your real "
                                   "Google data" if is_configured()
                                   else "Google OAuth not configured on this server"),
                "connected_at": None,
                "account_label": None,
                "verified_at": None,
                "verification_error": None,
            }
            continue
        out[provider] = {
            "status": doc.get("status", "not_connected"),
            "mode": doc.get("mode", "not_connected"),
            "connected_at": doc.get("connected_at"),
            "verified_at": doc.get("verified_at"),
            "account_label": doc.get("account_label"),
            "access_token_masked": doc.get("access_token_last4") and (
                "••••••••" + doc["access_token_last4"]),
            "site_url": doc.get("site_url"),
            "property_id": doc.get("property_id"),
            "sites": doc.get("sites") or [],
            "properties": doc.get("properties") or [],
            "verification_error": doc.get("verification_error"),
            "honesty_label": ("LIVE GOOGLE DATA — connected" if doc.get("status") == "connected"
                               else "Not connected — connect to see your real Google data"),
        }
    return out


STATE_TTL_MIN = 10


def _hash(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


async def create_auth_url(tenant_id: str, business_id: str, provider: str,
                          redirect_uri: str, user_id: Optional[str] = None) -> str:
    """Google consent URL with a single-use random state (CSRF protection)."""
    if provider not in SCOPES:
        raise ValueError("unknown provider")
    if not is_configured():
        raise ValueError("google_oauth_not_configured")
    if not redirect_uri.startswith(("https://", "http://localhost", "http://127.0.0.1")):
        raise ValueError("redirect_uri must use https")
    state = secrets.token_urlsafe(32)
    await db.google_oauth_states.insert_one({
        "state_hash": _hash(state), "tenant_id": tenant_id, "business_id": business_id,
        "provider": provider, "redirect_uri": redirect_uri, "user_id": user_id,
        "expires_at": utcnow() + timedelta(minutes=STATE_TTL_MIN)})  # TTL index cleans up
    params = {
        "client_id": GOOGLE_OAUTH_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPES[provider],
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return f"{AUTH_URL}?{urlencode(params)}"


async def consume_state(tenant_id: str, business_id: str, state: str) -> Optional[dict]:
    """Pop a state issued for this tenant + business; None if unknown/expired."""
    if not state or len(state) > 256:
        return None
    rec = await db.google_oauth_states.find_one_and_delete({"state_hash": _hash(state)})
    if not rec or rec.get("tenant_id") != tenant_id or rec.get("business_id") != business_id:
        return None
    exp = rec.get("expires_at")
    if isinstance(exp, str):
        exp = datetime.fromisoformat(exp)
    if isinstance(exp, datetime) and exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)  # Mongo returns naive UTC
    if not isinstance(exp, datetime) or exp < utcnow():
        return None
    return rec


async def exchange_code(tenant_id: str, business_id: str, provider: str,
                         code: str, redirect_uri: str) -> dict:
    if not is_configured():
        return {"ok": False, "error": "google_oauth_not_configured"}
    try:
        async with httpx.AsyncClient(timeout=15.0) as c:
            r = await c.post(TOKEN_URL, data={
                "code": code,
                "client_id": GOOGLE_OAUTH_CLIENT_ID,
                "client_secret": GOOGLE_OAUTH_CLIENT_SECRET,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            })
        if r.status_code != 200:
            return {"ok": False, "error": f"token_exchange_http_{r.status_code}",
                    "body": r.text[:200]}
        tok = r.json() or {}
        access_token = tok.get("access_token", "")
        refresh_token = tok.get("refresh_token", "")
        expires_in = tok.get("expires_in", 0)
        if not access_token:
            return {"ok": False, "error": "no_access_token"}
    except Exception as e:
        return {"ok": False, "error": f"network:{e}"}
    now = utcnow()
    doc = {
        "tenant_id": tenant_id,
        "business_id": business_id,
        "provider": provider,
        "access_token_encrypted": encrypt_token(access_token),
        "access_token_last4": access_token[-4:] if access_token else "",
        "expires_at": (utcnow().timestamp() + int(expires_in)) if expires_in else None,
        "status": "connected",
        "mode": "live",
        "connected_at": now.isoformat(),
        "verified_at": None,
        "verification_error": None,
        "updated_at": now.isoformat(),
    }
    if refresh_token:  # Google only sends it on first consent; keep the old one otherwise
        doc["refresh_token_encrypted"] = encrypt_token(refresh_token)
    await db.google_connections.update_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
        {"$set": doc, "$setOnInsert": {"id": new_id("goog"),
                                        "created_at": now.isoformat()}},
        upsert=True,
    )
    # Verify straight away (also fills the site / property list). If Google
    # refuses — e.g. the API isn't enabled — say so instead of claiming success.
    check = await verify_connection(tenant_id, business_id, provider)
    if not check.get("ok"):
        return {"ok": False, "error": check.get("error") or "verification_failed"}
    return {"ok": True}


async def _load_token(tenant_id: str, business_id: str,
                       provider: str) -> Optional[str]:
    """A usable access token, refreshed with the stored refresh token when
    it has expired (Google access tokens last one hour)."""
    doc = await db.google_connections.find_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
        {"_id": 0})
    if not doc or not doc.get("access_token_encrypted"):
        return None
    try:
        token = decrypt_token(doc["access_token_encrypted"])
    except Exception:
        return None
    exp = doc.get("expires_at")
    if not exp or exp - utcnow().timestamp() > 60 or not doc.get("refresh_token_encrypted"):
        return token
    try:
        refresh = decrypt_token(doc["refresh_token_encrypted"])
        async with httpx.AsyncClient(timeout=15.0) as c:
            r = await c.post(TOKEN_URL, data={
                "client_id": GOOGLE_OAUTH_CLIENT_ID,
                "client_secret": GOOGLE_OAUTH_CLIENT_SECRET,
                "refresh_token": refresh, "grant_type": "refresh_token"})
        if r.status_code != 200:
            await db.google_connections.update_one(
                {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
                {"$set": {"status": "error",
                          "verification_error": "Google access expired — connect again.",
                          "updated_at": utcnow().isoformat()}})
            return None
        tok = r.json() or {}
        token = tok.get("access_token") or token
        await db.google_connections.update_one(
            {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
            {"$set": {"access_token_encrypted": encrypt_token(token),
                      "access_token_last4": token[-4:],
                      "expires_at": utcnow().timestamp() + int(tok.get("expires_in", 3600)),
                      "updated_at": utcnow().isoformat()}})
    except Exception as e:  # network trouble: try the old token
        logger.warning("google token refresh failed: %s", e)
    return token


async def verify_connection(tenant_id: str, business_id: str,
                             provider: str) -> dict:
    if provider not in SCOPES:
        return {"ok": False, "error": "unknown_provider"}
    token = await _load_token(tenant_id, business_id, provider)
    if not token:
        return {"ok": False, "error": "not_connected"}
    url = GSC_SITES_URL if provider == "gsc" else GA4_ACCOUNTS_URL
    try:
        async with httpx.AsyncClient(timeout=15.0) as c:
            r = await c.get(url, headers={"Authorization": f"Bearer {token}"})
    except Exception as e:
        await db.google_connections.update_one(
            {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
            {"$set": {"verification_error": f"network:{e}",
                      "updated_at": utcnow().isoformat()}},
        )
        return {"ok": False, "error": f"network:{e}"}
    if r.status_code != 200:
        try:
            body = r.json()
        except Exception:
            body = {"raw": (r.text or "")[:400]}
        err = f"HTTP {r.status_code}"
        if isinstance(body, dict) and body.get("error"):
            e = body["error"]
            err = f"{e.get('status', '')}: {e.get('message', err)}"
        await db.google_connections.update_one(
            {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
            {"$set": {"status": "error", "verification_error": err,
                      "updated_at": utcnow().isoformat()}},
        )
        return {"ok": False, "http_status": r.status_code, "error": err, "body": body}
    data = r.json() or {}
    doc = await db.google_connections.find_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
        {"_id": 0, "site_url": 1, "property_id": 1}) or {}
    update: dict = {}
    if provider == "gsc":
        sites = [e.get("siteUrl") for e in data.get("siteEntry", [])
                 if e.get("siteUrl") and e.get("permissionLevel") != "siteUnverifiedUser"]
        update["sites"] = sites[:50]
        chosen = doc.get("site_url") if doc.get("site_url") in sites else None
        if not chosen and sites:
            biz = await db.businesses.find_one({"id": business_id}, {"_id": 0, "website_url": 1}) or {}
            chosen = match_site(sites, biz.get("website_url") or "") or sites[0]
        update["site_url"] = chosen
        label = chosen or "No verified Search Console sites"
    else:
        props = []
        for acc in data.get("accountSummaries", []):
            for p in acc.get("propertySummaries", []) or []:
                if p.get("property"):
                    props.append({"id": p["property"], "name": p.get("displayName") or p["property"],
                                  "account": acc.get("displayName") or ""})
        update["properties"] = props[:50]
        ids = [p["id"] for p in props]
        chosen = doc.get("property_id") if doc.get("property_id") in ids else (ids[0] if ids else None)
        update["property_id"] = chosen
        label = next((p["name"] for p in props if p["id"] == chosen), None) or "No GA4 properties"
    await db.google_connections.update_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
        {"$set": {"status": "connected", "mode": "live",
                  "verified_at": utcnow().isoformat(),
                  "verification_error": None,
                  "account_label": label,
                  "updated_at": utcnow().isoformat(), **update}},
    )
    return {"ok": True, "account_label": label, "raw_summary": {
        "gsc_sites": len(update.get("sites", [])) if provider == "gsc" else None,
        "ga4_properties": len(update.get("properties", [])) if provider == "ga4" else None,
    }}


def _host(url: str) -> str:
    from urllib.parse import urlparse
    url = (url or "").strip().lower()
    if url.startswith("sc-domain:"):
        return url.split(":", 1)[1]
    if "://" not in url:
        url = "https://" + url
    host = urlparse(url).hostname or ""
    return host[4:] if host.startswith("www.") else host


def match_site(sites: list, website: str) -> Optional[str]:
    """The Search Console property that covers the business website."""
    want = _host(website)
    if not want:
        return None
    for s in sites:  # a domain property covers every subdomain and protocol
        if s.startswith("sc-domain:") and (want == _host(s) or want.endswith("." + _host(s))):
            return s
    for s in sites:
        if _host(s) == want:
            return s
    return None


async def select_source(tenant_id: str, business_id: str, provider: str, value: str) -> dict:
    """Pick which Search Console site or GA4 property this business reports on."""
    doc = await db.google_connections.find_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
        {"_id": 0}) or {}
    if provider == "gsc":
        if value not in (doc.get("sites") or []):
            raise ValueError("That site isn't in your Search Console account.")
        update = {"site_url": value, "account_label": value}
    elif provider == "ga4":
        prop = next((p for p in doc.get("properties") or [] if p["id"] == value), None)
        if not prop:
            raise ValueError("That property isn't in your Google Analytics account.")
        update = {"property_id": value, "account_label": prop["name"]}
    else:
        raise ValueError("unknown provider")
    await db.google_connections.update_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
        {"$set": {**update, "updated_at": utcnow().isoformat()}})
    return await get_status_public(tenant_id, business_id)


async def _post(url: str, token: str, body: dict) -> dict:
    async with httpx.AsyncClient(timeout=20.0) as c:
        r = await c.post(url, json=body, headers={"Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        try:
            msg = (r.json().get("error") or {}).get("message")
        except Exception:
            msg = None
        raise RuntimeError(msg or f"HTTP {r.status_code}")
    return r.json() or {}


async def gsc_insights(tenant_id: str, business_id: str, days: int = 28) -> Optional[dict]:
    doc = await db.google_connections.find_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": "gsc",
         "status": "connected"}, {"_id": 0})
    if not doc:
        return None
    site = doc.get("site_url")
    if not site:
        return {"error": "No verified site in this Search Console account."}
    token = await _load_token(tenant_id, business_id, "gsc")
    if not token:
        return {"error": "Google access expired — connect Search Console again."}
    end = date.today() - timedelta(days=2)  # Search Console data lags ~2 days
    start = end - timedelta(days=days - 1)
    from urllib.parse import quote
    url = GSC_QUERY_URL.format(site=quote(site, safe=""))
    base = {"startDate": start.isoformat(), "endDate": end.isoformat()}
    try:
        totals = await _post(url, token, base)
        queries = await _post(url, token, {**base, "dimensions": ["query"], "rowLimit": 10})
        pages = await _post(url, token, {**base, "dimensions": ["page"], "rowLimit": 5})
    except Exception as e:
        return {"error": f"Search Console: {e}", "site_url": site}

    def rows(d):
        return [{"key": (r.get("keys") or [""])[0], "clicks": r.get("clicks", 0),
                 "impressions": r.get("impressions", 0),
                 "ctr": round(r.get("ctr", 0) * 100, 1),
                 "position": round(r.get("position", 0), 1)} for r in d.get("rows", [])]
    t = (totals.get("rows") or [{}])[0]
    return {"site_url": site, "start": base["startDate"], "end": base["endDate"],
            "clicks": t.get("clicks", 0), "impressions": t.get("impressions", 0),
            "ctr": round(t.get("ctr", 0) * 100, 1), "position": round(t.get("position", 0), 1),
            "top_queries": rows(queries), "top_pages": rows(pages)}


async def ga4_insights(tenant_id: str, business_id: str, days: int = 28) -> Optional[dict]:
    doc = await db.google_connections.find_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": "ga4",
         "status": "connected"}, {"_id": 0})
    if not doc:
        return None
    prop = doc.get("property_id")
    if not prop:
        return {"error": "No GA4 property in this Google Analytics account."}
    token = await _load_token(tenant_id, business_id, "ga4")
    if not token:
        return {"error": "Google access expired — connect Google Analytics again."}
    rng = [{"startDate": f"{days}daysAgo", "endDate": "yesterday"}]
    metrics = [{"name": "sessions"}, {"name": "totalUsers"}, {"name": "engagementRate"}]
    url = GA4_REPORT_URL.format(prop=prop)
    try:
        totals = await _post(url, token, {"dateRanges": rng, "metrics": metrics})
        channels = await _post(url, token, {
            "dateRanges": rng, "metrics": [{"name": "sessions"}],
            "dimensions": [{"name": "sessionDefaultChannelGroup"}],
            "orderBys": [{"metric": {"metricName": "sessions"}, "desc": True}], "limit": 6})
    except Exception as e:
        return {"error": f"Google Analytics: {e}", "property_id": prop}

    def num(row, i):
        try:
            return float(row["metricValues"][i]["value"])
        except (KeyError, IndexError, ValueError, TypeError):
            return 0.0
    t = (totals.get("rows") or [{}])[0]
    return {"property_id": prop, "property_name": doc.get("account_label"), "days": days,
            "sessions": int(num(t, 0)), "users": int(num(t, 1)),
            "engagement_rate": round(num(t, 2) * 100, 1),
            "channels": [{"channel": (r.get("dimensionValues") or [{}])[0].get("value", ""),
                          "sessions": int(num(r, 0))} for r in channels.get("rows", [])]}


async def disconnect(tenant_id: str, business_id: str,
                      provider: str) -> dict:
    await db.google_connections.update_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
        {"$set": {"status": "not_connected", "mode": "not_connected",
                  "access_token_encrypted": "", "refresh_token_encrypted": "",
                  "access_token_last4": "", "verified_at": None,
                  "verification_error": None, "account_label": None,
                  "sites": [], "properties": [], "site_url": None, "property_id": None,
                  "updated_at": utcnow().isoformat()}},
    )
    return await get_status_public(tenant_id, business_id)
