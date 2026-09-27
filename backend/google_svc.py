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

import logging
import os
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
GA4_ACCOUNTS_URL = "https://analyticsadmin.googleapis.com/v1beta/accounts"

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
            "verification_error": doc.get("verification_error"),
            "honesty_label": ("LIVE GOOGLE DATA — connected" if doc.get("status") == "connected"
                               else "Not connected — connect to see your real Google data"),
        }
    return out


def build_auth_url(tenant_id: str, business_id: str, provider: str,
                    redirect_uri: str) -> str:
    if provider not in SCOPES:
        raise ValueError("unknown provider")
    if not is_configured():
        raise ValueError("google_oauth_not_configured")
    state = f"{tenant_id}:{business_id}:{provider}"
    params = {
        "client_id": GOOGLE_OAUTH_CLIENT_ID,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPES[provider],
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
    }
    return f"{AUTH_URL}?{urlencode(params)}"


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
            return {"ok": False, "error": "no_access_token", "body": tok}
    except Exception as e:
        return {"ok": False, "error": f"network:{e}"}
    now = utcnow()
    doc = {
        "tenant_id": tenant_id,
        "business_id": business_id,
        "provider": provider,
        "access_token_encrypted": encrypt_token(access_token),
        "refresh_token_encrypted": encrypt_token(refresh_token) if refresh_token else "",
        "access_token_last4": access_token[-4:] if access_token else "",
        "expires_at": (utcnow().timestamp() + int(expires_in)) if expires_in else None,
        "status": "connected",
        "mode": "live",
        "connected_at": now.isoformat(),
        "verified_at": None,
        "verification_error": None,
        "updated_at": now.isoformat(),
    }
    await db.google_connections.update_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
        {"$set": doc, "$setOnInsert": {"id": new_id("goog"),
                                        "created_at": now.isoformat()}},
        upsert=True,
    )
    # Immediately verify + populate account label
    await verify_connection(tenant_id, business_id, provider)
    return {"ok": True}


async def _load_token(tenant_id: str, business_id: str,
                       provider: str) -> Optional[str]:
    doc = await db.google_connections.find_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
        {"_id": 0})
    if not doc or not doc.get("access_token_encrypted"):
        return None
    try:
        return decrypt_token(doc["access_token_encrypted"])
    except Exception:
        return None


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
    label = None
    if provider == "gsc":
        entries = data.get("siteEntry", [])
        label = entries[0].get("siteUrl") if entries else "GSC (no verified sites)"
    else:
        accs = data.get("accounts", [])
        label = accs[0].get("displayName") if accs else "GA4 (no accounts)"
    await db.google_connections.update_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
        {"$set": {"status": "connected", "mode": "live",
                  "verified_at": utcnow().isoformat(),
                  "verification_error": None,
                  "account_label": label,
                  "updated_at": utcnow().isoformat()}},
    )
    return {"ok": True, "account_label": label, "raw_summary": {
        "gsc_sites": len(data.get("siteEntry", [])) if provider == "gsc" else None,
        "ga4_accounts": len(data.get("accounts", [])) if provider == "ga4" else None,
    }}


async def disconnect(tenant_id: str, business_id: str,
                      provider: str) -> dict:
    await db.google_connections.update_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
        {"$set": {"status": "not_connected", "mode": "not_connected",
                  "access_token_encrypted": "", "refresh_token_encrypted": "",
                  "access_token_last4": "", "verified_at": None,
                  "verification_error": None, "account_label": None,
                  "updated_at": utcnow().isoformat()}},
    )
    return await get_status_public(tenant_id, business_id)
