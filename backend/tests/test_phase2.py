"""Phase 2 tests — onboarding, multi-company, audit, fix flow, provenance."""
import os
import time
import pytest
import requests

BASE = os.environ.get("REACT_APP_BACKEND_URL", "https://reputation-ai-8.preview.emergentagent.com").rstrip("/")
API = f"{BASE}/api"
PW = "Test!2026"


def _register(email=None):
    email = email or f"newowner+{int(time.time()*1000)}@test.demo"
    r = requests.post(f"{API}/auth/register", json={"email": email, "password": PW, "name": "Test Owner", "tenant_name": f"TestTenant-{int(time.time()*1000)}"}, timeout=30)
    assert r.status_code in (200, 201), f"register failed: {r.status_code} {r.text}"
    j = r.json()
    return email, j


@pytest.fixture(scope="module")
def fresh_user():
    email, j = _register()
    tok = j.get("session_token") or j.get("token")
    headers = {"Authorization": f"Bearer {tok}"}
    return {"email": email, "token": tok, "headers": headers, "signup": j}


# ---------- Registration ----------
def test_register_needs_onboarding_and_no_business(fresh_user):
    j = fresh_user["signup"]
    assert j.get("needs_onboarding") is True, f"expected needs_onboarding=true, got: {j}"
    # verify no biz auto-created
    r = requests.get(f"{API}/businesses", headers=fresh_user["headers"], timeout=30)
    assert r.status_code == 200
    body = r.json()
    biz = body["businesses"] if isinstance(body, dict) else body
    assert len(biz) == 0, f"Expected 0 businesses after register, got {len(biz)}"


# ---------- Discovery ----------
def test_onboarding_discover_returns_matches(fresh_user):
    r = requests.post(f"{API}/onboarding/discover",
                      headers=fresh_user["headers"],
                      json={"name": "Blue Bottle Coffee"}, timeout=60)
    assert r.status_code == 200, r.text
    j = r.json()
    matches = j.get("matches") or j.get("results") or []
    assert 1 <= len(matches) <= 3, f"Expected 1-3 matches, got {len(matches)}: {j}"
    m0 = matches[0]
    prov = m0.get("provenance") or {}
    assert isinstance(prov, dict), f"provenance should be dict: {m0}"
    if m0.get("website"):
        assert prov.get("website") in ("Publicly Discovered Data", "AI Analysis"), f"unexpected website provenance {prov}"


def test_onboarding_discover_empty_name(fresh_user):
    r = requests.post(f"{API}/onboarding/discover",
                      headers=fresh_user["headers"], json={"name": ""}, timeout=30)
    assert r.status_code == 400


# ---------- Confirm creates business + profile + audit ----------
@pytest.fixture(scope="module")
def confirmed_company_a(fresh_user):
    payload = {
        "name": "TEST_CompanyA_Dental",
        "category": "Dental Clinic",
        "website": "https://example.com",
        "phone": "+1-555-0100",
        "address": "100 Main St, Springfield",
        "hours": "Mon-Fri 9-5",
        "description": "A friendly test dental clinic.",
        "instagram": "https://instagram.com/testa",
        "facebook": None,
        "linkedin": None,
        "provenance": {"name": "AI Analysis", "website": "Publicly Discovered Data",
                       "phone": "AI Analysis", "address": "AI Analysis",
                       "hours": "AI Analysis", "description": "AI Analysis",
                       "instagram": "AI Analysis"},
        "run_audit": True,
    }
    r = requests.post(f"{API}/onboarding/confirm", headers=fresh_user["headers"],
                      json=payload, timeout=120)
    assert r.status_code in (200, 201), r.text
    j = r.json()
    assert j.get("business") and j["business"].get("id")
    return {"biz": j["business"], "audit": j.get("audit")}


def test_confirm_creates_business_and_audit(fresh_user, confirmed_company_a):
    biz_id = confirmed_company_a["biz"]["id"]
    # verify business appears in listing
    r = requests.get(f"{API}/businesses", headers=fresh_user["headers"], timeout=30)
    body = r.json()
    biz = body["businesses"] if isinstance(body, dict) else body
    assert any(b["id"] == biz_id for b in biz)
    # verify audit has 12 sections
    a = confirmed_company_a["audit"]
    assert a is not None
    ss = a.get("section_scores") or {}
    for key in ["website", "seo", "gbp", "gmaps", "aeo", "geo", "ai_search",
                "instagram", "facebook", "linkedin", "reviews", "content"]:
        assert key in ss, f"missing section {key} in {list(ss.keys())}"
    assert isinstance(a.get("overall_score"), (int, float))
    assert 0 <= a["overall_score"] <= 100


def test_audit_latest_endpoint(fresh_user, confirmed_company_a):
    biz_id = confirmed_company_a["biz"]["id"]
    r = requests.get(f"{API}/businesses/{biz_id}/audit/latest",
                     headers=fresh_user["headers"], timeout=30)
    assert r.status_code == 200
    j = r.json()
    a = j.get("audit")
    assert a and a.get("overall_score") is not None
    assert "provenance_summary" in a
    assert isinstance(a.get("action_plan", []), list)


def test_audit_response_shape(fresh_user, confirmed_company_a):
    a = confirmed_company_a["audit"]
    # issues have provenance in allowed set
    allowed = {"Live Connected Data", "Publicly Discovered Data", "AI Analysis", "AI Recommendation"}
    for issue in a.get("issues", []):
        assert issue.get("provenance") in allowed, f"bad provenance: {issue}"


# ---------- Fix flow ----------
def _find_fixable_issue(audit, sensitive=False):
    for i in audit.get("issues", []):
        if not i.get("ai_fixable"):
            continue
        if sensitive:
            if i.get("fix_field") in {"phone", "address", "hours", "name"}:
                return i
        else:
            if i.get("fix_field") not in {"phone", "address", "hours", "name"}:
                return i
    return None


def test_audit_fix_creates_approval(fresh_user, confirmed_company_a):
    a = confirmed_company_a["audit"]
    issue = _find_fixable_issue(a, sensitive=False)
    if not issue:
        pytest.skip("No non-sensitive fixable issue in audit")
    r = requests.post(f"{API}/audits/{a['id']}/fix",
                      headers=fresh_user["headers"],
                      json={"issue_id": issue["id"]}, timeout=60)
    assert r.status_code == 200, r.text
    j = r.json()
    approval_id = j.get("approval_id")
    assert approval_id
    # Verify approval exists
    biz_id = confirmed_company_a["biz"]["id"]
    ar = requests.get(f"{API}/businesses/{biz_id}/approvals?status=pending",
                      headers=fresh_user["headers"], timeout=30)
    body = ar.json()
    approvals = body["approvals"] if isinstance(body, dict) else body
    a_match = next((x for x in approvals if x["id"] == approval_id), None)
    assert a_match and a_match["type"] == "audit_fix"
    pp = a_match["proposed_payload"]
    assert "current_value" in pp and "proposed_value" in pp
    assert pp.get("provenance") in ("AI Recommendation", "AI Analysis", "Publicly Discovered Data")


def test_audit_fix_approve_applies(fresh_user, confirmed_company_a):
    """Create + approve a non-sensitive memory/business fix."""
    a = confirmed_company_a["audit"]
    issue = _find_fixable_issue(a, sensitive=False)
    if not issue:
        pytest.skip("No non-sensitive fix available")
    r = requests.post(f"{API}/audits/{a['id']}/fix",
                      headers=fresh_user["headers"],
                      json={"issue_id": issue["id"]}, timeout=60)
    approval_id = r.json()["approval_id"]
    dec = requests.post(f"{API}/approvals/{approval_id}/decide",
                        headers=fresh_user["headers"],
                        json={"action": "approve"}, timeout=30)
    assert dec.status_code == 200, dec.text
    dj = dec.json()
    assert dj.get("applied_state") in ("Successfully Updated", "Copy-paste ready — no live connector available")


def test_audit_fix_sensitive_requires_approval_reason(fresh_user, confirmed_company_a):
    a = confirmed_company_a["audit"]
    issue = _find_fixable_issue(a, sensitive=True)
    if not issue:
        pytest.skip("No sensitive fixable issue")
    r = requests.post(f"{API}/audits/{a['id']}/fix",
                      headers=fresh_user["headers"],
                      json={"issue_id": issue["id"]}, timeout=60)
    assert r.status_code == 200
    approval_id = r.json()["approval_id"]
    biz_id = confirmed_company_a["biz"]["id"]
    ar = requests.get(f"{API}/businesses/{biz_id}/approvals?status=pending",
                      headers=fresh_user["headers"], timeout=30).json()
    approvals = ar["approvals"] if isinstance(ar, dict) else ar
    a_match = next((x for x in approvals if x["id"] == approval_id), None)
    assert a_match
    assert "Sensitive business info" in (a_match.get("reason") or "")


def test_fix_all_safe(fresh_user, confirmed_company_a):
    a = confirmed_company_a["audit"]
    r = requests.post(f"{API}/audits/{a['id']}/fix_all",
                      headers=fresh_user["headers"],
                      json={"audit_id": a["id"], "only_safe": True}, timeout=120)
    assert r.status_code == 200, r.text
    j = r.json()
    assert "generated" in j
    # Verify no sensitive fixes were queued: check each approval
    biz_id = confirmed_company_a["biz"]["id"]
    ar = requests.get(f"{API}/businesses/{biz_id}/approvals?status=pending",
                      headers=fresh_user["headers"], timeout=30).json()
    approvals = ar["approvals"] if isinstance(ar, dict) else ar
    for aid in j.get("approval_ids", []):
        appr = next((x for x in approvals if x["id"] == aid), None)
        if appr:
            assert appr["proposed_payload"].get("fix_field") not in {"phone", "address", "hours", "name"}


# ---------- Multi-company ----------
def test_multi_company(fresh_user):
    """Same user adds a second company; both should be listed and isolated in audits."""
    payload = {
        "name": "TEST_CompanyB_Coffee",
        "category": "Cafe",
        "website": "https://example.org",
        "run_audit": False,
    }
    r = requests.post(f"{API}/onboarding/confirm", headers=fresh_user["headers"],
                      json=payload, timeout=60)
    assert r.status_code in (200, 201), r.text
    biz_b = r.json()["business"]
    # Both should be listed
    body = requests.get(f"{API}/businesses", headers=fresh_user["headers"], timeout=30).json()
    biz = body["businesses"] if isinstance(body, dict) else body
    assert len(biz) >= 2


def test_cross_tenant_audit_isolation(fresh_user, confirmed_company_a):
    """Different tenant user cannot see this audit."""
    other_email, other_j = _register()
    other_tok = other_j.get("session_token") or other_j.get("token")
    other_h = {"Authorization": f"Bearer {other_tok}"}
    biz_id = confirmed_company_a["biz"]["id"]
    r = requests.get(f"{API}/businesses/{biz_id}/audit/latest", headers=other_h, timeout=30)
    assert r.status_code in (403, 404)


# ---------- Register does NOT auto-create ----------
def test_register_again_no_auto_biz():
    email, j = _register()
    tok = j.get("session_token") or j.get("token")
    h = {"Authorization": f"Bearer {tok}"}
    body = requests.get(f"{API}/businesses", headers=h, timeout=30).json()
    biz = body["businesses"] if isinstance(body, dict) else body
    assert len(biz) == 0
