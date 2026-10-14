"""Offline tests for the Google Search Console / Analytics service.

    python -m pytest tests/test_google_svc.py -n 0 -q
"""
import asyncio
import os
import sys

import pytest

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "google_test")
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("WHATSAPP_ENC_SECRET", "test-secret")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mongomock_motor import AsyncMongoMockClient  # noqa: E402

import google_svc as G  # noqa: E402

T, B = "ten_g", "biz_g"


def run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def mock(monkeypatch):
    db = AsyncMongoMockClient()["google_test"]
    monkeypatch.setattr(G, "db", db)
    monkeypatch.setattr(G, "GOOGLE_OAUTH_CLIENT_ID", "cid")
    monkeypatch.setattr(G, "GOOGLE_OAUTH_CLIENT_SECRET", "secret")
    return db


def test_state_is_random_single_use_and_bound_to_business(mock):
    url = run(G.create_auth_url(T, B, "gsc", "https://app.example.com/seo"))
    assert "state=" in url and f"{T}%3A{B}" not in url  # no guessable tenant:business state
    state = url.split("state=")[1].split("&")[0]
    assert run(G.consume_state(T, "other_biz", state)) is None  # wrong business
    url = run(G.create_auth_url(T, B, "ga4", "https://app.example.com/seo"))
    state = url.split("state=")[1].split("&")[0]
    rec = run(G.consume_state(T, B, state))
    assert rec["provider"] == "ga4" and rec["redirect_uri"] == "https://app.example.com/seo"
    assert run(G.consume_state(T, B, state)) is None  # already used


def test_redirect_must_be_https(mock):
    with pytest.raises(ValueError):
        run(G.create_auth_url(T, B, "gsc", "http://app.example.com/seo"))


def test_match_site_prefers_domain_property():
    sites = ["https://other.com/", "https://www.skdental.in/", "sc-domain:skdental.in"]
    assert G.match_site(sites, "https://skdental.in/contact") == "sc-domain:skdental.in"
    assert G.match_site(["https://www.skdental.in/"], "skdental.in") == "https://www.skdental.in/"
    assert G.match_site(sites, "") is None


def test_insights_parse_google_responses(mock, monkeypatch):
    run(mock.google_connections.insert_many([
        {"tenant_id": T, "business_id": B, "provider": "gsc", "status": "connected",
         "site_url": "sc-domain:skdental.in"},
        {"tenant_id": T, "business_id": B, "provider": "ga4", "status": "connected",
         "property_id": "properties/123", "account_label": "SK Dental"},
    ]))

    async def token(*a):
        return "tok"

    async def post(url, tok, body):
        if "searchAnalytics" in url:
            assert "sc-domain%3Askdental.in" in url
            dims = body.get("dimensions")
            if not dims:
                return {"rows": [{"clicks": 120, "impressions": 4000, "ctr": 0.03, "position": 8.44}]}
            return {"rows": [{"keys": ["dentist satellite ahmedabad"], "clicks": 40,
                              "impressions": 900, "ctr": 0.044, "position": 3.2}]}
        if body.get("dimensions"):
            return {"rows": [{"dimensionValues": [{"value": "Organic Search"}],
                              "metricValues": [{"value": "300"}]}]}
        return {"rows": [{"metricValues": [{"value": "512"}, {"value": "400"}, {"value": "0.61"}]}]}

    monkeypatch.setattr(G, "_load_token", token)
    monkeypatch.setattr(G, "_post", post)
    gsc = run(G.gsc_insights(T, B))
    assert gsc["clicks"] == 120 and gsc["ctr"] == 3.0 and gsc["position"] == 8.4
    assert gsc["top_queries"][0]["key"] == "dentist satellite ahmedabad"
    ga4 = run(G.ga4_insights(T, B))
    assert ga4["sessions"] == 512 and ga4["users"] == 400 and ga4["engagement_rate"] == 61.0
    assert ga4["channels"] == [{"channel": "Organic Search", "sessions": 300}]


def test_insights_absent_when_not_connected(mock):
    assert run(G.gsc_insights(T, B)) is None and run(G.ga4_insights(T, B)) is None
