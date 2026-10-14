"""Offline tests for live Instagram comments (sync, webhook, live actions).

The Instagram Graph API is replaced by a recorder; the database is
mongomock-motor. Run from backend/:

    python -m pytest tests/test_instagram_comments.py -n 0 -q
"""
import asyncio
import os
import sys

import pytest
from cryptography.fernet import Fernet

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "ig_test")
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("WHATSAPP_ENC_SECRET", "test-secret")
KEY = Fernet.generate_key().decode()
os.environ["TOKEN_ENCRYPTION_KEY"] = KEY
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mongomock_motor import AsyncMongoMockClient  # noqa: E402

import ai_service  # noqa: E402
import comments  # noqa: E402
import db as db_module  # noqa: E402
import instagram_comments as IC  # noqa: E402
import instagram_oauth  # noqa: E402
from db import CommentModeration  # noqa: E402

T, B = "ten_ig", "biz_ig"


def run(coro):
    return asyncio.run(coro)


class Graph:
    """Records calls and answers like graph.instagram.com."""

    def __init__(self):
        self.calls = []

    async def __call__(self, method, path, token, *, params=None, data=None):
        self.calls.append((method, path, dict(params or {}), dict(data or {})))
        assert token == "tok-live"
        if path == "me":
            return {"user_id": "17841400000", "id": "app_scoped_1"}
        if path == "me/media":
            return {"data": [
                {"id": "m1", "caption": "New smile makeover", "permalink": "https://instagram.com/p/m1",
                 "comments_count": 3},
                {"id": "m2", "caption": "No comments here", "comments_count": 0},
            ]}
        if path == "m1/comments":
            return {"data": [
                {"id": "c1", "text": "Do you open on Sundays?", "username": "riya",
                 "timestamp": "2026-10-01T09:12:45+0000"},
                {"id": "c2", "text": "click here to earn $$$", "username": "spam_bot"},
                {"id": "c3", "text": "I hope you shut down", "username": "troll", "hidden": False},
            ]}
        if path.endswith("/replies"):
            return {"id": "reply_1"}
        return {"success": True}


async def classify(text, category):
    low = text.lower()
    if "$$$" in low:
        return {"classification": "Spam", "sentiment": "neutral", "confidence": 0.9}
    if "shut down" in low:
        return {"classification": "Hate-harassment", "sentiment": "negative", "confidence": 0.9}
    return {"classification": "Question", "sentiment": "neutral", "confidence": 0.8}


@pytest.fixture()
def env(monkeypatch):
    mock = AsyncMongoMockClient()["ig_test"]
    for mod in (db_module, ai_service, comments, IC, instagram_oauth):
        monkeypatch.setattr(mod, "db", mock)
    graph = Graph()
    monkeypatch.setattr(IC, "_call", graph)
    monkeypatch.setattr(comments, "classify_comment", classify)

    async def setup():
        await mock.businesses.insert_one({"id": B, "tenant_id": T, "name": "Bright Smile",
                                          "category": "Dentist"})
        await mock.instagram_accounts.insert_one({
            "tenant_id": T, "business_id": B, "account_id": "17841400000", "username": "brightsmile",
            "status": "connected",
            "token_ciphertext": Fernet(KEY.encode()).encrypt(b"tok-live").decode()})
        await mock.connections.insert_one({"tenant_id": T, "business_id": B, "provider": "instagram",
                                           "status": "connected", "mode": "live"})
        await mock.comment_moderation.insert_one(
            {**CommentModeration(tenant_id=T, business_id=B).to_mongo(), "live_auto": True})
    run(setup())
    return mock, graph


def test_sync_stores_classifies_and_moderates(env):
    mock, graph = env
    r = run(IC.sync_comments(T, B))
    assert r["status"] == "synced" and r["posts"] == 2 and r["comments"] == 3 and r["new"] == 3
    # Posts with no comments are not fetched.
    assert not any(c[1] == "m2/comments" for c in graph.calls)
    rows = {c["ig_comment_id"]: c for c in run(mock.ig_comments.find({}, {"_id": 0}).to_list(10))}
    assert rows["c1"]["source"] == "instagram" and rows["c1"]["author"] == "riya"
    assert rows["c1"]["permalink"] == "https://instagram.com/p/m1"
    assert rows["c1"]["post_caption"] == "New smile makeover"
    assert rows["c1"]["status"] == "visible" and rows["c1"]["classification"] == "Question"
    # Spam rule (auto_hide) hid it on Instagram.
    assert rows["c2"]["status"] == "hidden"
    assert ("POST", "c2", {"hide": "true"}, {}) in graph.calls
    # Hate rule is auto_delete by default, but live comments are only hidden.
    assert rows["c3"]["status"] == "hidden"
    assert not any(c[0] == "DELETE" for c in graph.calls)
    acct = run(mock.instagram_accounts.find_one({}, {"_id": 0}))
    assert acct["app_scoped_id"] == "app_scoped_1"  # ids backfilled for older connections
    # A second sync adds nothing new.
    assert run(IC.sync_comments(T, B))["new"] == 0
    assert run(mock.ig_comments.count_documents({})) == 3


def test_live_comments_not_moderated_unless_opted_in(env):
    mock, graph = env
    run(mock.comment_moderation.update_many({}, {"$set": {"live_auto": False}}))
    run(IC.sync_comments(T, B))
    rows = run(mock.ig_comments.find({}, {"_id": 0}).to_list(10))
    assert all(r["status"] == "visible" for r in rows)
    assert not any(c[0] == "POST" for c in graph.calls)


def test_live_reply_hide_delete_route_to_instagram(env):
    mock, graph = env
    run(IC.sync_comments(T, B))
    c1 = run(mock.ig_comments.find_one({"ig_comment_id": "c1"}, {"_id": 0}))
    r = run(comments.ig.reply_comment(c1["id"], "Yes, 10am to 2pm on Sundays."))
    assert r == {"status": "published", "demo": False, "label": IC.LIVE_LABEL}
    assert ("POST", "c1/replies", {}, {"message": "Yes, 10am to 2pm on Sundays."}) in graph.calls
    graph.calls.clear()
    run(comments.ig.delete_comment(c1["id"]))
    assert graph.calls == [("DELETE", "c1", {}, {})]
    after = run(mock.ig_comments.find_one({"id": c1["id"]}, {"_id": 0}))
    assert after["status"] == "deleted" and after["published_reply"].startswith("Yes")


def test_sample_comments_never_call_instagram(env):
    mock, graph = env
    run(mock.ig_comments.insert_one({"id": "igc_demo", "tenant_id": T, "business_id": B,
                                     "author": "x", "text": "hi", "status": "visible"}))
    r = run(comments.ig.hide_comment("igc_demo"))
    assert r["demo"] is True and graph.calls == []


def test_webhook_comment_is_stored_and_own_reply_ignored(env):
    mock, graph = env
    payload = {"object": "instagram", "entry": [{
        "id": "17841400000", "time": 1760000000,
        "changes": [{"field": "comments", "value": {
            "id": "c9", "text": "Is whitening available?", "from": {"id": "999", "username": "meera"},
            "media": {"id": "m1", "media_product_type": "FEED"}}}]}]}
    assert run(instagram_oauth.ingest_verified_webhook(payload)) == 1
    row = run(mock.ig_comments.find_one({"ig_comment_id": "c9"}, {"_id": 0}))
    assert row["author"] == "meera" and row["source"] == "instagram"
    event = run(mock.instagram_webhook_events.find_one({}, {"_id": 0}))
    assert event["status"] == "processed"
    echo = {"entry": [{"id": "17841400000", "changes": [{"field": "comments", "value": {
        "id": "c10", "text": "Thanks!", "from": {"id": "17841400000", "username": "brightsmile"}}}]}]}
    run(instagram_oauth.ingest_verified_webhook(echo))
    assert run(mock.ig_comments.find_one({"ig_comment_id": "c10"})) is None


def test_disconnected_account_cannot_sync(env):
    mock, _ = env
    run(mock.instagram_accounts.update_many({}, {"$set": {"status": "disconnected"}}))
    with pytest.raises(Exception) as exc:
        run(IC.sync_comments(T, B))
    assert getattr(exc.value, "status_code", None) == 409


def test_expired_token_is_reported():
    import httpx
    resp = httpx.Response(400, json={"error": {"message": "Session expired", "code": 190}})
    assert IC._graph_error(resp).status_code == 401
    assert IC._parse_ts("2026-10-01T09:12:45+0000").utcoffset().total_seconds() == 0


def _signed(payload, secret):
    import base64
    import hashlib
    import hmac
    import json as _json
    body = base64.urlsafe_b64encode(_json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(sig).decode().rstrip("=") + "." + body


def test_signed_request_and_data_deletion(env, monkeypatch):
    mock, graph = env
    monkeypatch.setenv("INSTAGRAM_APP_SECRET", "app-secret")
    run(IC.sync_comments(T, B))
    good = _signed({"algorithm": "HMAC-SHA256", "user_id": "17841400000"}, "app-secret")
    assert instagram_oauth.parse_signed_request(good)["user_id"] == "17841400000"
    assert instagram_oauth.parse_signed_request(_signed({"algorithm": "HMAC-SHA256", "user_id": "1"}, "wrong")) is None
    assert instagram_oauth.parse_signed_request("garbage") is None
    code = run(instagram_oauth.delete_user_data("17841400000"))
    assert len(code) == 16
    assert run(mock.instagram_accounts.count_documents({})) == 0
    assert run(mock.ig_comments.count_documents({"account_id": "17841400000"})) == 0
    conn = run(mock.connections.find_one({"provider": "instagram"}, {"_id": 0}))
    assert conn["status"] == "not_connected"
