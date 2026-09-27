"""Phase 7 backend tests — Real Website Crawler + Evidence-Based SEO Engine."""
import os
import time
import pytest
import requests

BASE_URL = os.environ.get(
    "REACT_APP_BACKEND_URL",
    "https://reputation-ai-8.preview.emergentagent.com",
).rstrip("/")

BRIGHTSMILE_ID = "biz_967f542af60d"
TEST_SITE = "https://www.sweetgreen.com"


def H(t):
    return {"Authorization": f"Bearer {t}"}


# ----- Fixtures --------------------------------------------------------------
@pytest.fixture(scope="session")
def owner_token():
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": "owner@brightsmile.demo",
                            "password": "Demo!2026"}, timeout=30)
    assert r.status_code == 200, r.text
    return r.json()["session_token"]


@pytest.fixture(scope="session")
def bistro_token():
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": "owner@bistro22.demo",
                            "password": "Demo!2026"}, timeout=30)
    assert r.status_code == 200
    return r.json()["session_token"]


@pytest.fixture(scope="session")
def admin_token():
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": "admin@locallift.demo",
                            "password": "Admin!2026"}, timeout=30)
    assert r.status_code == 200
    return r.json()["session_token"]


def _run_scan(token: str, business_id: str, url: str, kind: str = "quick",
              wait: int = 180) -> dict:
    r = requests.post(
        f"{BASE_URL}/api/businesses/{business_id}/seo/scan",
        headers=H(token),
        json={"kind": kind, "website_url": url}, timeout=30,
    )
    assert r.status_code == 200, r.text
    scan_id = r.json()["scan_id"]
    deadline = time.time() + wait
    while time.time() < deadline:
        s = requests.get(
            f"{BASE_URL}/api/businesses/{business_id}/seo/scans/{scan_id}",
            headers=H(token), timeout=30,
        )
        assert s.status_code == 200
        scan = s.json()["scan"]
        if scan["status"] in ("completed", "failed"):
            return scan
        time.sleep(3)
    pytest.fail(f"scan {scan_id} did not complete in {wait}s")


@pytest.fixture(scope="module")
def scan_result(owner_token):
    return _run_scan(owner_token, BRIGHTSMILE_ID, TEST_SITE, kind="quick",
                     wait=240)


# ============================================================================
# Real crawl + pages
# ============================================================================
class TestRealCrawl:
    def test_scan_completed(self, scan_result):
        assert scan_result["status"] == "completed", scan_result.get("error")

    def test_pages_are_real(self, scan_result):
        pages = scan_result.get("pages") or []
        assert len(pages) >= 5, f"expected >=5 pages, got {len(pages)}"
        for p in pages:
            assert p.get("source") == "LIVE_WEBSITE"
            assert p.get("url", "").startswith("http")
        # At least one 200
        assert any((p.get("status") or 0) == 200 for p in pages)
        # Spot-check title matches independent fetch of homepage
        home = next((p for p in pages if p["url"].rstrip("/") ==
                     TEST_SITE.rstrip("/")), pages[0])
        assert home.get("title"), "homepage title missing"
        assert home.get("word_count", 0) > 0

    def test_robots_ok_and_raw_matches(self, scan_result):
        robots = scan_result.get("robots") or {}
        assert robots.get("ok") is True, robots
        raw = robots.get("raw") or ""
        # Independent fetch
        r = requests.get(f"{TEST_SITE}/robots.txt", timeout=15,
                         headers={"User-Agent": "LocalLiftAICrawlerTest/1.0"})
        assert r.status_code < 400
        # Check some overlap (first 40 chars trimmed)
        indep = (r.text or "").strip()
        assert indep, "independent robots.txt empty"
        # Check at least one significant line appears
        signif = [l for l in indep.splitlines()
                  if l.strip() and not l.strip().startswith("#")][:3]
        assert any(l in raw for l in signif), (
            f"robots.raw does not overlap independent fetch. Raw[0:200]={raw[:200]}")


# ============================================================================
# Deterministic issues (no phantom HTTPS bug if all HTTPS)
# ============================================================================
class TestIssues:
    def test_no_phantom_http_when_all_https(self, scan_result):
        pages = scan_result.get("pages") or []
        all_https = all(p.get("https") is True for p in pages if p.get("reachable"))
        issues = scan_result.get("issues") or []
        titles = " | ".join(i.get("title", "").lower() for i in issues)
        if all_https:
            assert "insecure http" not in titles and "http (not https)" not in titles, (
                f"Phantom HTTP issue when all pages HTTPS: {titles}")


# ============================================================================
# PSI panel
# ============================================================================
class TestPSI:
    def test_psi_shape(self, scan_result):
        psi = scan_result.get("psi") or {}
        assert "available" in psi
        if psi["available"] is True:
            # must have real Lighthouse metrics
            for k in ("performance_score", "seo_score"):
                assert k in psi, f"psi missing {k}"
        else:
            assert psi.get("error") or psi.get("message"), (
                "psi.available=false must include an error string")


# ============================================================================
# Scores shape + rubric
# ============================================================================
class TestScores:
    def test_all_categories_present(self, scan_result):
        s = scan_result.get("scores") or {}
        for k in ("website_health", "technical_seo", "on_page_seo",
                  "content_seo", "local_seo", "overall_seo"):
            assert k in s, f"missing category {k}"
            assert isinstance(s[k].get("score"), int), f"{k}.score not int"
            assert 0 <= s[k]["score"] <= 100
            assert isinstance(s[k].get("checks"), list)

    def test_score_math(self, scan_result):
        s = scan_result.get("scores") or {}
        # website_health checks: score == round(100 * sum(earned) / sum(weight))
        for k in ("website_health", "technical_seo", "on_page_seo",
                  "content_seo", "local_seo"):
            checks = s[k]["checks"]
            weight = sum(c.get("weight", 0) for c in checks)
            earned = sum(c.get("earned", 0) for c in checks)
            if weight > 0:
                expected = round(100 * earned / weight)
                assert s[k]["score"] == expected, (
                    f"{k} score={s[k]['score']} expected={expected}")


# ============================================================================
# Priority actions
# ============================================================================
class TestPriorityActions:
    def test_at_most_5_and_sorted(self, scan_result):
        pa = scan_result.get("priority_actions") or []
        assert len(pa) <= 5
        for a in pa:
            assert "reason" in a and a["reason"]
            assert "difficulty" in a
        # Sorted desc by severity_weight*affected*(ai_fix_boost)
        SEV = {"critical": 4, "high": 3, "medium": 2, "low": 1}
        def _rank(a):
            s = SEV.get(a.get("severity", "low"), 1)
            aff = min(20, a.get("affected_count", 0) or 1)
            ai = 1.2 if a.get("can_ai_fix") else 1.0
            return s * aff * ai
        ranks = [_rank(a) for a in pa]
        assert ranks == sorted(ranks, reverse=True), f"not sorted: {ranks}"


# ============================================================================
# Summary
# ============================================================================
class TestSummary:
    def test_summary_grounded(self, scan_result):
        summary = scan_result.get("summary") or ""
        assert len(summary) > 40, summary
        forbidden = ("traffic increased", "ranked #", "keyword ranking", "impressions")
        low = summary.lower()
        for f in forbidden:
            assert f not in low, f"forbidden phrase in summary: {f}"


# ============================================================================
# Fix with AI → creates Approval
# ============================================================================
class TestFixWithAI:
    def test_fix_creates_approval(self, owner_token, scan_result):
        # Find an AI-fixable issue
        issues = scan_result.get("issues") or []
        aif = next((i for i in issues if i.get("can_ai_fix")), None)
        if not aif:
            pytest.skip("no AI-fixable issue in scan")
        r = requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/seo/fix-with-ai",
            headers=H(owner_token),
            json={"scan_id": scan_result["id"], "issue_id": aif["id"]},
            timeout=90,
        )
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["approval"]["type"] == "seo_fix"
        pp = j["approval"]["proposed_payload"]
        assert "current" in pp and "proposed" in pp
        assert pp["applied_state"] == "Copy-paste / CMS-ready (no live CMS connection)"


# ============================================================================
# Latest + diff on second scan
# ============================================================================
class TestLatestDiff:
    def test_latest_after_first(self, owner_token, scan_result):
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/seo/latest",
            headers=H(owner_token), timeout=30)
        assert r.status_code == 200
        j = r.json()
        assert j["scan"] is not None
        # diff should be has_previous True or False depending on prior scans; just check key
        assert "has_previous" in j["diff"]

    def test_second_scan_diff(self, owner_token, scan_result):
        # Run a second quick scan
        second = _run_scan(owner_token, BRIGHTSMILE_ID, TEST_SITE, "quick", wait=240)
        assert second["status"] == "completed"
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/seo/latest",
            headers=H(owner_token), timeout=30)
        j = r.json()
        diff = j["diff"]
        assert diff["has_previous"] is True, diff
        assert "score_delta" in diff
        for k in ("website_health", "technical_seo", "on_page_seo",
                  "content_seo", "local_seo"):
            assert k in diff["score_delta"], f"missing delta for {k}"


# ============================================================================
# Scans list
# ============================================================================
class TestScansList:
    def test_list_includes_recent_scans(self, owner_token):
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/seo/scans",
            headers=H(owner_token), timeout=30)
        assert r.status_code == 200
        scans = r.json()["scans"]
        assert len(scans) >= 2
        # ordered desc by started_at
        starts = [s["started_at"] for s in scans]
        assert starts == sorted(starts, reverse=True)


# ============================================================================
# Isolation
# ============================================================================
class TestIsolation:
    def test_bistro_cannot_see_brightsmile_scans(self, bistro_token):
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/seo/scans",
            headers=H(bistro_token), timeout=15)
        assert r.status_code in (403, 404)


# ============================================================================
# Google status / oauth-url (env not configured)
# ============================================================================
class TestGoogle:
    def test_google_status_not_configured(self, owner_token):
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/google/status",
            headers=H(owner_token), timeout=15)
        assert r.status_code == 200
        g = r.json()["google"]
        # honesty
        assert "configured" in g
        assert g["gsc"]["status"] == "not_connected"
        assert g["ga4"]["status"] == "not_connected"
        if not g["configured"]:
            assert "not configured" in g["gsc"]["honesty_label"].lower()
            assert "not configured" in g["ga4"]["honesty_label"].lower()

    def test_oauth_url_not_configured_or_real(self, owner_token):
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/google/oauth-url",
            headers=H(owner_token),
            params={"provider": "gsc",
                    "redirect_uri": "https://example.com/cb"},
            timeout=15)
        assert r.status_code == 200
        j = r.json()
        if j.get("configured") is False:
            assert "message" in j and j["message"]
        else:
            assert j.get("url", "").startswith(
                "https://accounts.google.com/o/oauth2/v2/auth")


# ============================================================================
# OpenAPI
# ============================================================================
class TestOpenAPI:
    def test_openapi_has_phase7_routes(self):
        r = requests.get(f"{BASE_URL}/api/openapi.json", timeout=30)
        assert r.status_code == 200
        paths = r.json()["paths"]
        for p in ("/api/businesses/{business_id}/seo/scan",
                  "/api/businesses/{business_id}/seo/latest",
                  "/api/businesses/{business_id}/seo/fix-with-ai",
                  "/api/businesses/{business_id}/google/oauth-url"):
            assert p in paths, f"missing {p}"


# ============================================================================
# Regression Phase 1-6
# ============================================================================
class TestRegression:
    def test_businesses(self, owner_token):
        r = requests.get(f"{BASE_URL}/api/businesses", headers=H(owner_token),
                         timeout=15)
        assert r.status_code == 200

    def test_reviews(self, owner_token):
        r = requests.get(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/reviews",
                         headers=H(owner_token), timeout=30)
        assert r.status_code == 200

    def test_ig_comments(self, owner_token):
        r = requests.get(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/ig-comments",
                         headers=H(owner_token), timeout=30)
        assert r.status_code == 200

    def test_approvals(self, owner_token):
        r = requests.get(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/approvals",
                         headers=H(owner_token), timeout=30)
        assert r.status_code == 200

    def test_reports_period(self, owner_token):
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/reports/period?period=weekly",
            headers=H(owner_token), timeout=60)
        assert r.status_code == 200

    def test_monitoring_run(self, owner_token):
        r = requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/monitoring/run",
            headers=H(owner_token), timeout=120)
        assert r.status_code == 200

    def test_discovery_search(self, owner_token):
        r = requests.post(f"{BASE_URL}/api/discovery/search",
                          json={"name": "zzzzznotarealbizXYZ"},
                          headers=H(owner_token), timeout=60)
        assert r.status_code == 200

    def test_whatsapp_threads(self, owner_token):
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/threads",
            headers=H(owner_token), timeout=30)
        assert r.status_code == 200

    def test_whatsapp_verify(self, owner_token):
        r = requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/verify",
            headers=H(owner_token), timeout=30)
        assert r.status_code == 200

    def test_admin_tenants(self, admin_token):
        r = requests.get(f"{BASE_URL}/api/admin/tenants",
                         headers=H(admin_token), timeout=15)
        assert r.status_code == 200
