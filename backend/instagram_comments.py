"""Live Instagram comments through the Instagram API with Instagram Login.

Used when a business has connected Instagram through OAuth (instagram_oauth.py).
Comments arrive two ways: "Sync now" pulls recent posts and their comments,
and the verified webhook pushes new comments as they are written. Both land in
the same ig_comments collection as the demo comments, tagged source="instagram"
so replies, hides and deletes go to Instagram instead of the demo connector.

Graph endpoints (host graph.instagram.com):
  GET    /me/media?fields=id,caption,permalink,timestamp,comments_count
  GET    /{media-id}/comments?fields=id,text,timestamp,username,from,hidden
  POST   /{comment-id}/replies   message=<text>
  POST   /{comment-id}?hide=true|false
  DELETE /{comment-id}
Permissions: instagram_business_basic, instagram_business_manage_comments.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from db import IgComment, db, utcnow

log = logging.getLogger("locallift.instagram")

GRAPH_URL = "https://graph.instagram.com"
LIVE_LABEL = "Done on Instagram"
TIMEOUT = 15


def _fernet() -> Fernet:
    key = os.getenv("TOKEN_ENCRYPTION_KEY", "")
    if not key:
        raise HTTPException(503, "instagram_oauth_not_configured")
    try:
        return Fernet(key.encode())
    except (ValueError, TypeError) as exc:
        raise HTTPException(503, "invalid_token_encryption_key") from exc


def _aware(value) -> Optional[datetime]:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, datetime) and value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value if isinstance(value, datetime) else None


def _parse_ts(value) -> datetime:
    # Instagram sends e.g. "2026-10-01T09:12:45+0000".
    if isinstance(value, str) and len(value) > 5 and value[-5] in "+-" and value[-3] != ":":
        value = value[:-2] + ":" + value[-2:]
    return _aware(value) or utcnow()


async def live_account(tenant_id: str, business_id: str) -> Optional[dict]:
    """The connected Instagram account for a business, with a usable token."""
    acct = await db.instagram_accounts.find_one(
        {"tenant_id": tenant_id, "business_id": business_id, "status": "connected"},
        {"_id": 0})
    if not acct or not acct.get("token_ciphertext"):
        return None
    try:
        acct["token"] = _fernet().decrypt(acct["token_ciphertext"].encode()).decode()
    except InvalidToken:
        log.warning("instagram token could not be decrypted for %s", business_id)
        return None
    await _maybe_refresh(acct)
    if "app_scoped_id" not in acct:
        await _backfill_ids(acct)
    return acct


async def backfill_all() -> int:
    """Run once at startup: upgrade every connection saved before v2."""
    rows = await db.instagram_accounts.find(
        {"status": "connected", "app_scoped_id": {"$exists": False}},
        {"_id": 0, "tenant_id": 1, "business_id": 1}).to_list(500)
    fixed = 0
    for r in rows:
        try:
            fixed += int(bool(await live_account(r["tenant_id"], r["business_id"])))
        except Exception as exc:  # never block startup
            log.warning("instagram id backfill failed for %s: %s", r["business_id"], exc)
    return fixed


async def _backfill_ids(acct: dict) -> None:
    """Accounts connected before v2 stored the app-scoped id only; webhooks use
    the professional account id (user_id). Look it up once and store both."""
    try:
        me = await _call("GET", "me", acct["token"], params={"fields": "user_id,id"})
    except HTTPException:
        return
    user_id, scoped = str(me.get("user_id") or ""), str(me.get("id") or "")
    if not user_id:
        return
    await db.instagram_accounts.update_one(
        {"tenant_id": acct["tenant_id"], "business_id": acct["business_id"],
         "account_id": acct["account_id"]},
        {"$set": {"account_id": user_id, "app_scoped_id": scoped, "updated_at": utcnow()}})
    await db.ig_comments.update_many(
        {"tenant_id": acct["tenant_id"], "business_id": acct["business_id"],
         "account_id": acct["account_id"]}, {"$set": {"account_id": user_id}})
    acct["account_id"], acct["app_scoped_id"] = user_id, scoped


def _graph_error(resp: httpx.Response) -> HTTPException:
    try:
        err = resp.json().get("error") or {}
    except ValueError:
        err = {}
    msg = err.get("message") or f"HTTP {resp.status_code}"
    if err.get("code") == 190:
        return HTTPException(401, "instagram_token_expired")
    return HTTPException(502, f"Instagram rejected the request: {msg[:200]}")


async def _call(method: str, path: str, token: str, *, params=None, data=None) -> dict:
    params = {**(params or {}), "access_token": token}
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        try:
            resp = await client.request(method, f"{GRAPH_URL}/{path.lstrip('/')}",
                                        params=params, data=data)
        except httpx.HTTPError as exc:
            raise HTTPException(502, "Instagram could not be reached. Try again shortly.") from exc
    if resp.status_code >= 400:
        raise _graph_error(resp)
    try:
        return resp.json() if resp.content else {}
    except ValueError:
        return {}


async def _maybe_refresh(acct: dict) -> None:
    """Long-lived tokens last 60 days; refresh when fewer than 7 remain."""
    expires = _aware(acct.get("expires_at"))
    if not expires or expires - utcnow() > timedelta(days=7):
        return
    try:
        data = await _call("GET", "refresh_access_token", acct["token"],
                           params={"grant_type": "ig_refresh_token"})
    except HTTPException:
        return
    if data.get("access_token"):
        acct["token"] = data["access_token"]
        await db.instagram_accounts.update_one(
            {"tenant_id": acct["tenant_id"], "business_id": acct["business_id"],
             "account_id": acct["account_id"]},
            {"$set": {"token_ciphertext": _fernet().encrypt(acct["token"].encode()).decode(),
                      "expires_at": utcnow() + timedelta(seconds=int(data.get("expires_in", 5184000))),
                      "updated_at": utcnow()}})


async def _upsert_comment(acct: dict, *, ig_id: str, text: str, username: str,
                          timestamp=None, media_id: str = "", caption: str = "",
                          permalink: Optional[str] = None, hidden: bool = False) -> bool:
    """Store one Instagram comment; returns True if it was new."""
    from comments import apply_moderation_rule, classify_comment

    tenant_id, business_id = acct["tenant_id"], acct["business_id"]
    existing = await db.ig_comments.find_one(
        {"tenant_id": tenant_id, "business_id": business_id, "ig_comment_id": ig_id},
        {"_id": 0, "id": 1, "status": 1})
    if existing:
        update = {"text": text}
        if hidden and existing.get("status") == "visible":
            update["status"] = "hidden"
        await db.ig_comments.update_one({"id": existing["id"]}, {"$set": update})
        return False
    biz = await db.businesses.find_one({"id": business_id}, {"_id": 0, "category": 1}) or {}
    cls = await classify_comment(text, biz.get("category") or "local business")
    doc = IgComment(
        tenant_id=tenant_id, business_id=business_id,
        post_id=media_id or "unknown", post_caption=(caption or "")[:200],
        author=username or "instagram user", text=text,
        created_at=_parse_ts(timestamp),
        classification=cls["classification"], sentiment=cls["sentiment"],
        confidence=cls["confidence"], analysed=True,
        status="hidden" if hidden else "visible",
    ).to_mongo()
    doc.update({"source": "instagram", "ig_comment_id": ig_id,
                "account_id": acct["account_id"], "permalink": permalink})
    try:
        await db.ig_comments.insert_one(doc)
    except DuplicateKeyError:
        return False  # a webhook and a sync stored it at the same moment
    if not hidden:
        mod = await db.comment_moderation.find_one({"business_id": business_id}, {"_id": 0})
        if mod and mod.get("live_auto"):  # opt-in: Comments → "Apply rules automatically"
            try:
                await apply_moderation_rule(doc, mod, tenant_id, business_id)
            except HTTPException as exc:
                log.warning("auto-moderation failed for %s: %s", ig_id, exc.detail)
    return True


async def sync_comments(tenant_id: str, business_id: str,
                        media_limit: int = 12, per_media: int = 50) -> dict:
    acct = await live_account(tenant_id, business_id)
    if not acct:
        raise HTTPException(409, "instagram_not_connected")
    media = await _call("GET", "me/media", acct["token"], params={
        "fields": "id,caption,permalink,timestamp,comments_count", "limit": media_limit})
    posts = [m for m in media.get("data") or [] if isinstance(m, dict) and m.get("id")]
    items = []
    for post in posts:
        if not post.get("comments_count"):
            continue
        data = await _call("GET", f"{post['id']}/comments", acct["token"], params={
            "fields": "id,text,timestamp,username,from,hidden", "limit": per_media})
        for c in data.get("data") or []:
            if isinstance(c, dict) and c.get("id"):
                items.append((post, c))

    # Classify a few at a time so a first sync of many comments stays quick.
    gate = asyncio.Semaphore(5)

    async def store(post, c):
        async with gate:
            username = c.get("username") or (c.get("from") or {}).get("username") or ""
            return await _upsert_comment(
                acct, ig_id=str(c["id"]), text=str(c.get("text") or ""), username=username,
                timestamp=c.get("timestamp"), media_id=post["id"],
                caption=post.get("caption") or "", permalink=post.get("permalink"),
                hidden=bool(c.get("hidden")))

    results = await asyncio.gather(*(store(p, c) for p, c in items))
    total, new = len(items), sum(1 for r in results if r)
    now = utcnow().isoformat()
    await db.connections.update_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": "instagram"},
        {"$set": {"last_sync_at": now}})
    return {"status": "synced", "posts": len(posts), "comments": total, "new": new,
            "last_sync_at": now, "account": acct.get("username")}


async def ingest_webhook_comment(acct: dict, value: dict) -> bool:
    """Handle one `comments` webhook change for a connected account."""
    if not isinstance(value, dict) or not value.get("id"):
        return False
    # Ignore the business's own replies echoing back.
    sender = value.get("from") or {}
    own_ids = {str(acct.get("account_id") or ""), str(acct.get("app_scoped_id") or "")} - {""}
    if str(sender.get("id", "")) in own_ids:
        return False
    full = await live_account(acct["tenant_id"], acct["business_id"]) or acct
    return await _upsert_comment(
        full, ig_id=str(value["id"]), text=str(value.get("text") or ""),
        username=sender.get("username") or "",
        media_id=str((value.get("media") or {}).get("id") or ""))


# ---- actions on live comments ---------------------------------------------

async def _acct_for(comment: dict) -> dict:
    acct = await live_account(comment["tenant_id"], comment["business_id"])
    if not acct:
        raise HTTPException(409, "Instagram is no longer connected for this business. "
                                 "Reconnect it in Settings → Integrations.")
    return acct


async def reply(comment: dict, text: str) -> dict:
    acct = await _acct_for(comment)
    res = await _call("POST", f"{comment['ig_comment_id']}/replies", acct["token"],
                      data={"message": text})
    await db.ig_comments.update_one(
        {"id": comment["id"]},
        {"$set": {"reply_status": "published", "published_reply": text, "reply_draft": text,
                  "ig_reply_id": res.get("id"), "demo_action_note": None}})
    return {"status": "published", "demo": False, "label": LIVE_LABEL}


async def set_hidden(comment: dict, hidden: bool = True) -> dict:
    acct = await _acct_for(comment)
    await _call("POST", comment["ig_comment_id"], acct["token"],
                params={"hide": "true" if hidden else "false"})
    status = "hidden" if hidden else "visible"
    await db.ig_comments.update_one({"id": comment["id"]},
                                    {"$set": {"status": status, "demo_action_note": None}})
    return {"status": status, "demo": False, "label": LIVE_LABEL}


async def delete(comment: dict) -> dict:
    acct = await _acct_for(comment)
    await _call("DELETE", comment["ig_comment_id"], acct["token"])
    await db.ig_comments.update_one({"id": comment["id"]},
                                    {"$set": {"status": "deleted", "demo_action_note": None}})
    return {"status": "deleted", "demo": False, "label": LIVE_LABEL}
