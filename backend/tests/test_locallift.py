"""LocalLift AI backend tests - auth, tenant isolation, reviews, approvals, AI, reports."""
import os
import time
import pytest
import requests

BASE = os.environ.get("REACT_APP_BACKEND_URL", "https://reputation-ai-8.preview.emergentagent.com").rstrip("/")
API = f"{BASE}/api"

DENTAL = ("owner@brightsmile.demo", "Demo!2026")
BISTRO = ("owner@bistro22.demo", "Demo!2026")


def _login(email, pw):
    r = requests.post(f"{API}/auth/login", json={"email": email, "password": pw}, timeout=30)
    assert r.status_code == 200, f"login failed: {r.status_code} {r.text}"
    j = r.json()
    return j["session_token"], j.get("user", {})


@pytest.fixture(scope="session")
def dental():
    tok, user = _login(*DENTAL)
    h = {"Authorization": f"Bearer {tok}"}
    resp = requests.get(f"{API}/businesses", headers=h, timeout=30).json()
    biz = resp["businesses"] if isinstance(resp, dict) else resp
    dental_biz = next((b for b in biz if "Bright Smile" in b.get("name", "")), biz[0])
    return {"token": tok, "user": user, "headers": h, "businesses": biz, "biz_id": dental_biz["id"]}


@pytest.fixture(scope="session")
def bistro():
    tok, user = _login(*BISTRO)
    h = {"Authorization": f"Bearer {tok}"}
    resp = requests.get(f"{API}/businesses", headers=h, timeout=30).json()
    biz = resp["businesses"] if isinstance(resp, dict) else resp
    bistro_biz = next((b for b in biz if "Bistro" in b.get("name", "")), biz[0])
    return {"token": tok, "user": user, "headers": h, "businesses": biz, "biz_id": bistro_biz["id"]}


# ---------- OpenAPI ----------
def test_openapi_reachable():
    r = requests.get(f"{API}/openapi.json", timeout=30)
    assert r.status_code == 200
    j = r.json()
    assert "openapi" in j and "paths" in j


# ---------- Auth ----------
def test_login_success():
    r = requests.post(f"{API}/auth/login", json={"email": DENTAL[0], "password": DENTAL[1]}, timeout=30)
    assert r.status_code == 200
    j = r.json()
    assert "session_token" in j and "user" in j
    assert j["user"]["email"] == DENTAL[0]


def test_login_wrong_password():
    r = requests.post(f"{API}/auth/login", json={"email": DENTAL[0], "password": "wrong!!"}, timeout=30)
    assert r.status_code == 400


def test_me_without_token():
    r = requests.get(f"{API}/auth/me", timeout=30)
    assert r.status_code == 401


def test_me_with_token(dental):
    r = requests.get(f"{API}/auth/me", headers=dental["headers"], timeout=30)
    assert r.status_code == 200
    body = r.json()
    user = body.get("user", body)
    assert user["email"] == DENTAL[0]


# ---------- Tenant listing ----------
def test_dental_businesses(dental):
    biz = dental["businesses"]
    assert len(biz) >= 1
    assert any("Bright Smile" in b.get("name", "") for b in biz)


def test_bistro_businesses(bistro):
    biz = bistro["businesses"]
    assert len(biz) >= 1
    assert any("Bistro" in b.get("name", "") for b in biz)


# ---------- Tenant isolation ----------
def test_tenant_isolation_reviews(dental, bistro):
    dental_biz = dental["biz_id"]
    r = requests.get(f"{API}/businesses/{dental_biz}/reviews", headers=bistro["headers"], timeout=30)
    assert r.status_code in (403, 404), f"Tenant leak! got {r.status_code}: {r.text[:200]}"


def test_tenant_isolation_kpis(dental, bistro):
    r = requests.get(f"{API}/businesses/{dental['biz_id']}/kpis", headers=bistro["headers"], timeout=30)
    assert r.status_code in (403, 404)


def test_tenant_isolation_approvals(dental, bistro):
    r = requests.get(f"{API}/businesses/{dental['biz_id']}/approvals", headers=bistro["headers"], timeout=30)
    assert r.status_code in (403, 404)


def test_tenant_isolation_memory(dental, bistro):
    r = requests.get(f"{API}/businesses/{dental['biz_id']}/memory", headers=bistro["headers"], timeout=30)
    assert r.status_code in (403, 404)


def test_tenant_isolation_autonomy(dental, bistro):
    r = requests.get(f"{API}/businesses/{dental['biz_id']}/autonomy", headers=bistro["headers"], timeout=30)
    assert r.status_code in (403, 404)


# ---------- KPIs and reviews ----------
def test_kpis(dental):
    r = requests.get(f"{API}/businesses/{dental['biz_id']}/kpis", headers=dental["headers"], timeout=30)
    assert r.status_code == 200
    j = r.json()
    points = j.get("kpis") or j.get("points") or j.get("timeseries") or j.get("data") or []
    assert len(points) >= 5, f"Expected at least 5 KPI points, got {len(points)}"
    assert "rating" in points[0]


def test_reviews_dental(dental):
    r = requests.get(f"{API}/businesses/{dental['biz_id']}/reviews", headers=dental["headers"], timeout=30)
    assert r.status_code == 200
    body = r.json()
    reviews = body["reviews"] if isinstance(body, dict) and "reviews" in body else body
    assert isinstance(reviews, list)
    assert len(reviews) >= 30
    sample = reviews[0]
    assert "sentiment" in sample
    assert "severity" in sample or "complaint_category" in sample


def test_reviews_bistro(bistro):
    r = requests.get(f"{API}/businesses/{bistro['biz_id']}/reviews", headers=bistro["headers"], timeout=30)
    assert r.status_code == 200
    body = r.json()
    reviews = body["reviews"] if isinstance(body, dict) and "reviews" in body else body
    assert len(reviews) >= 25


def _get_reviews(biz_id, headers):
    body = requests.get(f"{API}/businesses/{biz_id}/reviews", headers=headers, timeout=30).json()
    return body["reviews"] if isinstance(body, dict) and "reviews" in body else body


# ---------- Risk override on reply ----------
def _find_risk_review(reviews):
    keywords = ["sue", "lawyer", "legal", "injury", "hurt", "malpractice", "hipaa", "privacy", "harass"]
    for rv in reviews:
        text = (rv.get("text") or rv.get("body") or "").lower()
        if rv.get("rating", 5) <= 2 and any(k in text for k in keywords):
            return rv
    # fallback: any 1-star
    for rv in reviews:
        if rv.get("rating", 5) == 1:
            return rv
    return reviews[0]


def test_generate_reply_risk_forces_approval(dental):
    reviews = _get_reviews(dental['biz_id'], dental["headers"])
    rv = _find_risk_review(reviews)
    r = requests.post(f"{API}/reviews/{rv['id']}/generate_reply", headers=dental["headers"], timeout=60)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j.get("status") == "pending_approval", f"Expected pending_approval, got {j}"
    reasons = j.get("reasons") or j.get("risk_reasons") or []
    assert len(reasons) > 0, f"Expected non-empty reasons, got {j}"


# ---------- Approvals flow ----------
def test_approvals_list_and_decide(dental):
    biz = dental["biz_id"]
    # Generate a reply for a positive review under APPROVAL mode to be safe
    reviews = _get_reviews(biz, dental["headers"])
    positive = next((rv for rv in reviews if rv.get("rating", 0) >= 4 and (rv.get("reply_status") in (None, "none", "unreplied"))), None)
    if not positive:
        pytest.skip("No positive unreplied review available")
    r = requests.post(f"{API}/reviews/{positive['id']}/generate_reply", headers=dental["headers"], timeout=60)
    assert r.status_code == 200, r.text

    # List pending approvals
    ap = requests.get(f"{API}/businesses/{biz}/approvals?status=pending", headers=dental["headers"], timeout=30)
    assert ap.status_code == 200
    body = ap.json()
    approvals = body["approvals"] if isinstance(body, dict) and "approvals" in body else body
    assert len(approvals) > 0
    # Pick approval for this review
    target = next((a for a in approvals if a.get("review_id") == positive["id"] or a.get("subject_id") == positive["id"]), approvals[0])
    ap_id = target["id"]

    dec = requests.post(f"{API}/approvals/{ap_id}/decide", headers=dental["headers"], json={"action": "approve"}, timeout=30)
    assert dec.status_code == 200, dec.text

    # Verify review reply_status
    rv2 = _get_reviews(biz, dental["headers"])
    updated = next((r_ for r_ in rv2 if r_["id"] == positive["id"]), None)
    assert updated and updated.get("reply_status") == "published"


# ---------- Prohibited claim guard ----------
def test_prohibited_claim_guard(bistro):
    biz = bistro["biz_id"]
    # set memory
    put = requests.put(f"{API}/businesses/{biz}/memory", headers=bistro["headers"], json={"prohibited_claims": ["guarantee"]}, timeout=30)
    assert put.status_code in (200, 204), put.text

    reviews = _get_reviews(biz, bistro["headers"])
    positive = next((rv for rv in reviews if rv.get("rating", 0) >= 4 and (rv.get("reply_status") in (None, "none", "unreplied"))), None)
    assert positive is not None, f"No positive unreplied review. reviews_type={type(reviews)} len={len(reviews) if hasattr(reviews,'__len__') else '?'}"
    g = requests.post(f"{API}/reviews/{positive['id']}/generate_reply", headers=bistro["headers"], timeout=60)
    assert g.status_code == 200
    body = requests.get(f"{API}/businesses/{biz}/approvals?status=pending", headers=bistro["headers"], timeout=30).json()
    approvals = body["approvals"] if isinstance(body, dict) and "approvals" in body else body
    target = next((a for a in approvals if a.get("review_id") == positive["id"] or a.get("subject_id") == positive["id"]), None)
    if not target:
        pytest.skip("No approval created")
    dec = requests.post(f"{API}/approvals/{target['id']}/decide",
                       headers=bistro["headers"],
                       json={"action": "edit", "edited_payload": {"reply_text": "We guarantee you will love our service."}},
                       timeout=30)
    assert dec.status_code == 400, f"Expected 400 for prohibited claim, got {dec.status_code} {dec.text}"
    assert "prohibit" in dec.text.lower() or "guarantee" in dec.text.lower()


# ---------- Complaints ----------
def test_complaints(dental):
    r = requests.get(f"{API}/businesses/{dental['biz_id']}/complaints", headers=dental["headers"], timeout=30)
    assert r.status_code == 200
    j = r.json()
    complaints = j if isinstance(j, list) else j.get("complaints", [])
    assert len(complaints) > 0
    c0 = complaints[0]
    assert "category" in c0
    assert "severity" in c0


# ---------- Briefing ----------
def test_briefing(dental):
    r = requests.get(f"{API}/businesses/{dental['biz_id']}/briefing", headers=dental["headers"], timeout=60)
    assert r.status_code == 200
    body = r.json()
    j = body.get("briefing", body)
    assert j.get("headline") and j.get("narrative")
    assert isinstance(j.get("highlights", []), list)
    assert isinstance(j.get("recommendations", []), list)


# ---------- Weekly report ----------
def test_weekly_report(dental):
    r = requests.get(f"{API}/businesses/{dental['biz_id']}/reports/weekly", headers=dental["headers"], timeout=60)
    assert r.status_code == 200
    body = r.json()
    j = body.get("report", body)
    for k in ["what_happened", "why", "needs_attention", "what_improved", "what_next"]:
        assert k in j, f"Missing section {k}"


def test_ask_data(dental):
    r = requests.post(f"{API}/businesses/{dental['biz_id']}/reports/ask",
                     headers=dental["headers"],
                     json={"question": "What were the biggest complaints?"}, timeout=60)
    assert r.status_code == 200
    j = r.json()
    ans = j.get("answer") or j.get("text") or j.get("response") or ""
    assert len(ans) > 20


# ---------- AI chat ----------
def test_ai_chat_grounded(dental):
    r = requests.post(f"{API}/ai/chat", headers=dental["headers"],
                     json={"business_id": dental["biz_id"], "text": "Why did my rating fall this week?"}, timeout=60)
    assert r.status_code == 200
    j = r.json()
    reply = ""
    for key in ["content", "reply", "text", "answer"]:
        v = j.get(key)
        if isinstance(v, str) and v:
            reply = v; break
    msg = j.get("message")
    if not reply and isinstance(msg, dict):
        reply = msg.get("content", "")
    assert len(reply) > 20, f"Short/empty reply. Raw: {j}"
