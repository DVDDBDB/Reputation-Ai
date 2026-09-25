"""Phase 3 tests — Review Reply Protocol, IG Comments, Integrations per company."""
import os
import time
import pytest
import requests

BASE = os.environ.get("REACT_APP_BACKEND_URL", "https://reputation-ai-8.preview.emergentagent.com").rstrip("/")
API = f"{BASE}/api"


# ---------- Auth helpers ----------
@pytest.fixture(scope="module")
def dental_ctx():
    r = requests.post(f"{API}/auth/login",
                      json={"email": "owner@brightsmile.demo", "password": "Demo!2026"},
                      timeout=30)
    assert r.status_code == 200, r.text
    j = r.json()
    tok = j.get("session_token") or j.get("token")
    h = {"Authorization": f"Bearer {tok}"}
    br = requests.get(f"{API}/businesses", headers=h, timeout=30).json()
    biz = br["businesses"] if isinstance(br, dict) else br
    dental = next((b for b in biz if "Bright Smile" in b.get("name", "")), biz[0])
    return {"headers": h, "token": tok, "business_id": dental["id"], "businesses": biz}


@pytest.fixture(scope="module")
def bistro_ctx():
    r = requests.post(f"{API}/auth/login",
                      json={"email": "owner@bistro22.demo", "password": "Demo!2026"},
                      timeout=30)
    assert r.status_code == 200, r.text
    j = r.json()
    tok = j.get("session_token") or j.get("token")
    h = {"Authorization": f"Bearer {tok}"}
    br = requests.get(f"{API}/businesses", headers=h, timeout=30).json()
    biz = br["businesses"] if isinstance(br, dict) else br
    return {"headers": h, "token": tok, "business_id": biz[0]["id"]}


# ---------- REGRESSION Phase 1+2 ----------
def test_regression_login_and_kpis(dental_ctx):
    r = requests.get(f"{API}/businesses/{dental_ctx['business_id']}/kpis",
                     headers=dental_ctx["headers"], timeout=30)
    assert r.status_code == 200, r.text


def test_regression_cross_tenant_blocked(dental_ctx, bistro_ctx):
    r = requests.get(f"{API}/businesses/{dental_ctx['business_id']}/reviews",
                     headers=bistro_ctx["headers"], timeout=30)
    assert r.status_code in (403, 404)


# ---------- Phase 3: Review Protocol ----------
def test_get_review_protocol_defaults(dental_ctx):
    biz = dental_ctx["business_id"]
    r = requests.get(f"{API}/businesses/{biz}/review-protocol",
                     headers=dental_ctx["headers"], timeout=60)
    assert r.status_code == 200, r.text
    p = r.json()["protocol"]
    for k in ["tone", "reply_length", "contact_phone", "escalation_rules",
              "autopost_ratings", "approval_required_ratings", "per_rating_playbook",
              "user_prohibited_words", "user_high_risk_keywords", "confirmed_by_user"]:
        assert k in p, f"Missing key {k} in protocol {list(p.keys())}"
    assert p["confirmed_by_user"] is False
    # per_rating_playbook has keys 1..5
    prp = p["per_rating_playbook"]
    for r_key in ["1", "2", "3", "4", "5"]:
        assert r_key in prp or int(r_key) in prp, f"missing rating {r_key} in {list(prp.keys())}"


def test_put_review_protocol_persists(dental_ctx):
    biz = dental_ctx["business_id"]
    patch = {"tone": "Formal", "reply_length": "short",
             "user_prohibited_words": ["guaranteed"]}
    r = requests.put(f"{API}/businesses/{biz}/review-protocol",
                     headers=dental_ctx["headers"], json=patch, timeout=30)
    assert r.status_code == 200, r.text
    p = r.json()["protocol"]
    assert p["tone"] == "Formal"
    assert p["reply_length"] == "short"
    assert "guaranteed" in p["user_prohibited_words"]

    # verify GET returns persisted state
    r2 = requests.get(f"{API}/businesses/{biz}/review-protocol",
                      headers=dental_ctx["headers"], timeout=30)
    p2 = r2.json()["protocol"]
    assert p2["tone"] == "Formal" and p2["reply_length"] == "short"


def test_protocol_user_high_risk_forces_approval(dental_ctx):
    biz = dental_ctx["business_id"]
    # Get a non-risky review; pick a keyword from its text and add as high-risk
    rr = requests.get(f"{API}/businesses/{biz}/reviews",
                     headers=dental_ctx["headers"], timeout=30).json()
    revs = rr["reviews"] if isinstance(rr, dict) else rr
    # pick a 4-5 star review with text
    target = next((x for x in revs
                   if x.get("rating", 0) >= 4 and (x.get("text") or "").split()), None)
    if not target:
        pytest.skip("No suitable review available")
    words = [w.strip(".,!?;:\"'").lower() for w in target["text"].split()
             if len(w) > 5 and w.isalpha()]
    if not words:
        pytest.skip("No usable keyword in review text")
    keyword = words[0]
    requests.put(f"{API}/businesses/{biz}/review-protocol",
                 headers=dental_ctx["headers"],
                 json={"user_high_risk_keywords": [keyword]}, timeout=30)
    rid = target["id"]
    r = requests.post(f"{API}/reviews/{rid}/generate_reply",
                      headers=dental_ctx["headers"], json={}, timeout=60)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j.get("status") == "pending_approval"
    reasons = j.get("reasons") or []
    joined = " ".join(str(x) for x in reasons).lower()
    assert "user_high_risk" in joined or "refund" in joined, f"reasons: {reasons}"


def test_regenerate_protocol(dental_ctx):
    biz = dental_ctx["business_id"]
    r = requests.post(f"{API}/businesses/{biz}/review-protocol/regenerate",
                      headers=dental_ctx["headers"], timeout=60)
    assert r.status_code == 200, r.text
    assert "tone" in r.json()["protocol"]


# ---------- Phase 3: IG Comments ----------
def test_ig_comments_seeded(dental_ctx):
    biz = dental_ctx["business_id"]
    r = requests.get(f"{API}/businesses/{biz}/ig-comments",
                     headers=dental_ctx["headers"], timeout=30)
    assert r.status_code == 200, r.text
    body = r.json()
    comments = body["comments"]
    assert len(comments) >= 25, f"Expected ~30 seeded comments, got {len(comments)}"
    for c in comments[:5]:
        assert "classification" in c
        assert "sentiment" in c
        assert "confidence" in c
    classes = {c["classification"] for c in comments}
    assert len(classes) >= 4, f"Expected multiple classes, got {classes}"


def test_comment_action_hide(dental_ctx):
    biz = dental_ctx["business_id"]
    comments = requests.get(f"{API}/businesses/{biz}/ig-comments",
                            headers=dental_ctx["headers"], timeout=30).json()["comments"]
    target = comments[0]
    r = requests.post(f"{API}/ig-comments/{target['id']}/action",
                      headers=dental_ctx["headers"], json={"action": "hide"}, timeout=30)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j.get("demo") is True
    assert "Demo action" in (j.get("label") or "")


def test_comment_generate_reply_creates_approval(dental_ctx):
    biz = dental_ctx["business_id"]
    # Ensure Question class has reply=approval
    mod = requests.get(f"{API}/businesses/{biz}/comment-moderation",
                       headers=dental_ctx["headers"], timeout=30).json()
    rules = mod["moderation"].get("rules", {})
    rules["Question"] = {"reply": "approval", "moderation": "ignore"}
    requests.put(f"{API}/businesses/{biz}/comment-moderation",
                 headers=dental_ctx["headers"], json={"rules": rules}, timeout=30)

    comments = requests.get(f"{API}/businesses/{biz}/ig-comments",
                            headers=dental_ctx["headers"], timeout=30).json()["comments"]
    q = next((c for c in comments if c["classification"] == "Question"), None)
    if not q:
        pytest.skip("No Question comment seeded")
    r = requests.post(f"{API}/ig-comments/{q['id']}/generate_reply",
                      headers=dental_ctx["headers"], timeout=60)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j.get("status") == "pending_approval", f"got {j}"
    aid = j["approval_id"]

    ar = requests.get(f"{API}/businesses/{biz}/approvals?status=pending",
                      headers=dental_ctx["headers"], timeout=30).json()
    approvals = ar["approvals"] if isinstance(ar, dict) else ar
    match = next((x for x in approvals if x["id"] == aid), None)
    assert match and match["type"] == "comment_reply"

    dec = requests.post(f"{API}/approvals/{aid}/decide",
                        headers=dental_ctx["headers"],
                        json={"action": "approve"}, timeout=30)
    assert dec.status_code == 200, dec.text


def test_comment_moderation_persist(dental_ctx):
    biz = dental_ctx["business_id"]
    r = requests.get(f"{API}/businesses/{biz}/comment-moderation",
                     headers=dental_ctx["headers"], timeout=30)
    assert r.status_code == 200
    mod = r.json()["moderation"]
    rules = mod.get("rules", {})
    rules["Spam"] = {"reply": "ignore", "moderation": "ignore"}
    r2 = requests.put(f"{API}/businesses/{biz}/comment-moderation",
                      headers=dental_ctx["headers"],
                      json={"rules": rules}, timeout=30)
    assert r2.status_code == 200
    r3 = requests.get(f"{API}/businesses/{biz}/comment-moderation",
                      headers=dental_ctx["headers"], timeout=30)
    persisted = r3.json()["moderation"]["rules"]
    assert persisted["Spam"]["moderation"] == "ignore"


# ---------- Phase 3: Integrations ----------
def test_integrations_list_has_8_providers(dental_ctx):
    biz = dental_ctx["business_id"]
    r = requests.get(f"{API}/businesses/{biz}/integrations",
                     headers=dental_ctx["headers"], timeout=30)
    assert r.status_code == 200, r.text
    cards = r.json()["integrations"]
    providers = {c["provider"] for c in cards}
    expected = {"google_business_profile", "google_analytics", "google_search_console",
                "instagram", "facebook", "linkedin", "whatsapp", "website_cms"}
    assert expected.issubset(providers), f"missing: {expected - providers}"
    for c in cards:
        for k in ["status", "mode", "account_name", "last_sync_at",
                  "connected_company", "permissions_available"]:
            assert k in c, f"missing key {k} in card {c}"


def test_integration_connect_sync_disconnect(dental_ctx):
    biz = dental_ctx["business_id"]
    # connect instagram
    r = requests.post(f"{API}/businesses/{biz}/integrations/instagram/connect",
                      headers=dental_ctx["headers"], timeout=30)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j.get("status") == "connected"
    assert j.get("demo") is True
    assert "Demo connection" in (j.get("label") or "")
    assert "demo-instagram" in (j.get("account_name") or "")

    # sync — capture last_sync_at then re-sync and check changed
    cards = requests.get(f"{API}/businesses/{biz}/integrations",
                         headers=dental_ctx["headers"], timeout=30).json()["integrations"]
    ig = next(c for c in cards if c["provider"] == "instagram")
    old_sync = ig["last_sync_at"]
    time.sleep(1.1)
    r2 = requests.post(f"{API}/businesses/{biz}/integrations/instagram/sync",
                       headers=dental_ctx["headers"], timeout=30)
    assert r2.status_code == 200
    cards2 = requests.get(f"{API}/businesses/{biz}/integrations",
                          headers=dental_ctx["headers"], timeout=30).json()["integrations"]
    ig2 = next(c for c in cards2 if c["provider"] == "instagram")
    assert ig2["last_sync_at"] != old_sync, f"last_sync_at should update"

    # disconnect
    rd = requests.post(f"{API}/businesses/{biz}/integrations/instagram/disconnect",
                       headers=dental_ctx["headers"], timeout=30)
    assert rd.status_code == 200


def test_integration_per_company_isolation(dental_ctx):
    """Connect instagram for a second business — first should remain unchanged."""
    # Create second business under same tenant
    payload = {"name": f"TEST_Phase3_Co_{int(time.time())}", "category": "Cafe",
               "website": "https://example.net", "run_audit": False}
    r = requests.post(f"{API}/onboarding/confirm", headers=dental_ctx["headers"],
                      json=payload, timeout=60)
    assert r.status_code in (200, 201), r.text
    biz_b = r.json()["business"]["id"]
    biz_a = dental_ctx["business_id"]

    # Ensure biz_a instagram disconnected first
    requests.post(f"{API}/businesses/{biz_a}/integrations/instagram/disconnect",
                  headers=dental_ctx["headers"], timeout=30)
    # Connect for biz_b only
    requests.post(f"{API}/businesses/{biz_b}/integrations/instagram/connect",
                  headers=dental_ctx["headers"], timeout=30)

    cards_a = requests.get(f"{API}/businesses/{biz_a}/integrations",
                           headers=dental_ctx["headers"], timeout=30).json()["integrations"]
    ig_a = next(c for c in cards_a if c["provider"] == "instagram")
    assert ig_a["status"] != "connected", f"biz_a instagram leaked: {ig_a}"

    cards_b = requests.get(f"{API}/businesses/{biz_b}/integrations",
                           headers=dental_ctx["headers"], timeout=30).json()["integrations"]
    ig_b = next(c for c in cards_b if c["provider"] == "instagram")
    assert ig_b["status"] == "connected", f"biz_b instagram not connected: {ig_b}"


def test_cross_tenant_phase3_blocked(dental_ctx, bistro_ctx):
    biz = dental_ctx["business_id"]
    for path in [f"/businesses/{biz}/review-protocol",
                 f"/businesses/{biz}/ig-comments",
                 f"/businesses/{biz}/comment-moderation",
                 f"/businesses/{biz}/integrations"]:
        r = requests.get(f"{API}{path}", headers=bistro_ctx["headers"], timeout=30)
        assert r.status_code in (403, 404), f"{path} returned {r.status_code}"
