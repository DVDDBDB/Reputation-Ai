"""Phase 5 backend tests — Discovery, Company Profile, tri-state, tenant isolation, regression."""
import os
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://reputation-ai-8.preview.emergentagent.com").rstrip("/")

BRIGHTSMILE_ID = "biz_967f542af60d"

# ---------------- Fixtures ----------------
@pytest.fixture(scope="session")
def owner_token():
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": "owner@brightsmile.demo", "password": "Demo!2026"})
    assert r.status_code == 200, r.text
    return r.json()["session_token"]

@pytest.fixture(scope="session")
def bistro_token():
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": "owner@bistro22.demo", "password": "Demo!2026"})
    assert r.status_code == 200
    return r.json()["session_token"]

@pytest.fixture(scope="session")
def admin_token():
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": "admin@locallift.demo", "password": "Admin!2026"})
    assert r.status_code == 200
    return r.json()["session_token"]

def H(t): return {"Authorization": f"Bearer {t}"}


# ---------------- Discovery honesty ----------------
class TestDiscovery:
    def test_search_known_business(self, owner_token):
        r = requests.post(f"{BASE_URL}/api/discovery/search",
                          json={"name": "Blue Bottle Coffee", "city": "Oakland"},
                          headers=H(owner_token), timeout=60)
        assert r.status_code == 200, r.text
        data = r.json()
        # Accept 'ok' or environment rate-limit; but review says ok expected
        assert data.get("status") in ("ok", "not_found"), data
        if data["status"] == "ok":
            # New shape: sources_used, candidates, fields{}
            assert isinstance(data.get("sources_used"), list)
            # For a well-known biz at least ONE primary source should hit
            assert any(s in data["sources_used"] for s in ("nominatim", "wikipedia", "wikidata"))
            assert isinstance(data.get("candidates"), list)
            fields = data.get("fields") or {}
            # Confirm structure of populated fields
            for fname, fdata in fields.items():
                assert isinstance(fdata, dict)
                if fdata.get("value"):
                    assert fdata.get("confidence") in ("HIGH", "MEDIUM", "LOW")
                    assert isinstance(fdata.get("reason"), str)

    def test_search_jibberish_returns_not_found(self, owner_token):
        """HONESTY CONTRACT: nonsense name with no real source hits must NOT
        fabricate URLs (no speculative IG slug returned when 0 sources agree)."""
        r = requests.post(f"{BASE_URL}/api/discovery/search",
                          json={"name": "zzzzzzznotarealbusiness9999"},
                          headers=H(owner_token), timeout=60)
        assert r.status_code == 200, r.text
        data = r.json()
        # Either honest not_found, OR ok with no fabricated URLs in fields.
        if data.get("status") == "ok":
            fields = data.get("fields") or {}
            fabricated = [(k, v) for k, v in fields.items()
                          if v and v.get("value")]
            assert not fabricated, (
                f"HONESTY CONTRACT violated: fabricated fields returned for "
                f"jibberish query: {fabricated}. sources_used={data.get('sources_used')}")
        else:
            assert data["status"] == "not_found"

    def test_verify_url_bogus(self, owner_token):
        r = requests.post(f"{BASE_URL}/api/discovery/verify-url",
                          json={"url": "https://this-domain-definitely-does-not-exist-xyz-9999.com",
                                "field": "website", "name": "Example"},
                          headers=H(owner_token), timeout=30)
        assert r.status_code == 200
        assert r.json().get("ok") is False

    def test_verify_url_real(self, owner_token):
        r = requests.post(f"{BASE_URL}/api/discovery/verify-url",
                          json={"url": "https://example.com", "field": "website", "name": "Example"},
                          headers=H(owner_token), timeout=30)
        assert r.status_code == 200
        j = r.json()
        assert j.get("ok") is True
        # host_matches is optional in response shape; ok:true suffices

    def test_refine_returns_options(self, owner_token):
        r = requests.post(f"{BASE_URL}/api/discovery/refine",
                          json={"name": "Blue Bottle Coffee", "field": "instagram",
                                "exclude_urls": []},
                          headers=H(owner_token), timeout=60)
        # refine can succeed or return empty options; assert 200 + shape
        assert r.status_code == 200, r.text
        j = r.json()
        assert "options" in j and isinstance(j["options"], list)


# ---------------- Company Profile (new shape) ----------------
class TestCompanyProfile:
    def test_get_profile_new_shape(self, owner_token):
        r = requests.get(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/profile",
                         headers=H(owner_token))
        assert r.status_code == 200, r.text
        d = r.json()
        assert "business" in d and "platforms" in d
        assert isinstance(d["platforms"], list) and len(d["platforms"]) >= 1
        row = d["platforms"][0]
        for k in ("platform", "field", "value", "discovered", "confirmed",
                  "connected", "confidence", "reason", "last_verified_at"):
            assert k in row, f"missing key {k} in platform row"

    def test_update_profile_field(self, owner_token):
        r = requests.put(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/profile/field",
                         json={"field": "phone", "value": "555-0100"},
                         headers=H(owner_token))
        assert r.status_code == 200, r.text
        # Verify persistence via GET
        r2 = requests.get(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/profile",
                          headers=H(owner_token))
        biz = r2.json()["business"]
        assert biz.get("phone") == "555-0100"

    def test_verify_platform(self, owner_token):
        r = requests.post(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/profile/verify",
                          json={"platform": "website"}, headers=H(owner_token), timeout=30)
        assert r.status_code == 200, r.text

    def test_rediscover_does_not_overwrite(self, owner_token):
        # Snapshot phone
        pre = requests.get(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/profile",
                           headers=H(owner_token)).json()["business"].get("phone")
        r = requests.post(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/profile/rediscover",
                          json={}, headers=H(owner_token), timeout=60)
        assert r.status_code == 200, r.text
        j = r.json()
        assert "proposed_changes" in j
        # Verify phone was NOT overwritten
        post = requests.get(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/profile",
                            headers=H(owner_token)).json()["business"].get("phone")
        assert post == pre

    def test_completeness(self, owner_token):
        r = requests.get(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/profile/completeness",
                         headers=H(owner_token))
        assert r.status_code == 200
        d = r.json()
        assert "score" in d
        assert isinstance(d.get("platforms"), list)
        platforms = {p["platform"] for p in d["platforms"]}
        assert {"website", "google_business", "instagram", "facebook", "linkedin"}.issubset(platforms)
        # Every check has status in allowed set + fixable + fix_kind
        for p in d["platforms"]:
            for c in p.get("checks", []):
                assert c["status"] in ("ok", "missing", "weak", "inconsistent")
                assert "fixable" in c
                assert "fix_kind" in c

    def test_fix_with_ai_creates_approval(self, owner_token):
        # Get a fixable item
        comp = requests.get(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/profile/completeness",
                            headers=H(owner_token)).json()
        target = None
        for p in comp["platforms"]:
            for c in p.get("checks", []):
                if c.get("fixable"):
                    target = (p["platform"], c["item"], c.get("fix_kind") or "write_description")
                    break
            if target:
                break
        if not target:
            pytest.skip("No fixable item present on Bright Smile completeness")
        platform, item, fix_kind = target
        r = requests.post(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/profile/fix-with-ai",
                          json={"platform": platform, "item": item, "fix_kind": fix_kind},
                          headers=H(owner_token), timeout=60)
        assert r.status_code == 200, r.text
        # Check approvals inbox for a profile_fix approval
        appr = requests.get(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/approvals?status=pending",
                            headers=H(owner_token)).json()
        rows = appr if isinstance(appr, list) else appr.get("approvals", [])
        types = [a.get("type") for a in rows]
        assert "profile_fix" in types, f"types seen: {types}"


# ---------------- Multi-tenant isolation ----------------
class TestIsolation:
    def test_bistro_cannot_read_brightsmile_profile(self, bistro_token):
        r = requests.get(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/profile",
                         headers=H(bistro_token))
        assert r.status_code in (403, 404), f"expected 403/404, got {r.status_code}"


# ---------------- Regression Phase 1-4 ----------------
class TestRegression:
    @pytest.fixture(scope="class")
    def biz_id(self, owner_token):
        r = requests.get(f"{BASE_URL}/api/businesses", headers=H(owner_token))
        assert r.status_code == 200
        bs = r.json()
        if isinstance(bs, dict):
            bs = bs.get("businesses", [])
        assert isinstance(bs, list) and len(bs) >= 1
        return bs[0]["id"]

    def test_login_ok(self, owner_token):
        assert owner_token

    def test_list_businesses(self, owner_token):
        r = requests.get(f"{BASE_URL}/api/businesses", headers=H(owner_token))
        assert r.status_code == 200

    def test_briefing(self, owner_token, biz_id):
        r = requests.get(f"{BASE_URL}/api/businesses/{biz_id}/briefing", headers=H(owner_token))
        assert r.status_code == 200

    def test_kpis(self, owner_token, biz_id):
        r = requests.get(f"{BASE_URL}/api/businesses/{biz_id}/kpis", headers=H(owner_token))
        assert r.status_code == 200

    def test_reviews(self, owner_token, biz_id):
        r = requests.get(f"{BASE_URL}/api/businesses/{biz_id}/reviews", headers=H(owner_token))
        assert r.status_code == 200

    def test_ig_comments(self, owner_token, biz_id):
        r = requests.get(f"{BASE_URL}/api/businesses/{biz_id}/ig-comments", headers=H(owner_token))
        assert r.status_code == 200

    def test_audit_latest(self, owner_token, biz_id):
        r = requests.get(f"{BASE_URL}/api/businesses/{biz_id}/audit/latest", headers=H(owner_token))
        assert r.status_code == 200

    def test_monitoring_run(self, owner_token, biz_id):
        r = requests.post(f"{BASE_URL}/api/businesses/{biz_id}/monitoring/run",
                          headers=H(owner_token), timeout=60)
        assert r.status_code == 200

    def test_report_period(self, owner_token, biz_id):
        r = requests.get(f"{BASE_URL}/api/businesses/{biz_id}/reports/period?period=weekly",
                         headers=H(owner_token), timeout=60)
        assert r.status_code == 200

    def test_admin_overview(self, admin_token):
        r = requests.get(f"{BASE_URL}/api/admin/overview", headers=H(admin_token))
        assert r.status_code == 200

    def test_admin_tenants(self, admin_token):
        r = requests.get(f"{BASE_URL}/api/admin/tenants", headers=H(admin_token))
        assert r.status_code == 200
