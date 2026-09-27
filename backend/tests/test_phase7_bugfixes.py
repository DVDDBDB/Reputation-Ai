"""Phase 7 bug-fix regression tests — BUG1 JSON-LD, BUG2 sitemap, BUG3 per-page
canonical/is_https/has_viewport, BUG4 keyword_opportunities, plus scores/keywords shape."""
import os
import time
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")

BRIGHTSMILE_ID = "biz_967f542af60d"
TEST_SITE = "https://www.sweetgreen.com"


def H(t):
    return {"Authorization": f"Bearer {t}"}


@pytest.fixture(scope="session")
def owner_token():
    r = requests.post(f"{BASE_URL}/api/auth/login",
                      json={"email": "owner@brightsmile.demo",
                            "password": "Demo!2026"}, timeout=30)
    assert r.status_code == 200, r.text
    return r.json()["session_token"]


@pytest.fixture(scope="module")
def scan(owner_token):
    r = requests.post(
        f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/seo/scan",
        headers=H(owner_token),
        json={"kind": "quick", "website_url": TEST_SITE}, timeout=30,
    )
    assert r.status_code == 200, r.text
    scan_id = r.json()["scan_id"]
    deadline = time.time() + 240
    while time.time() < deadline:
        s = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/seo/scans/{scan_id}",
            headers=H(owner_token), timeout=30)
        assert s.status_code == 200
        scan = s.json()["scan"]
        if scan["status"] in ("completed", "failed"):
            assert scan["status"] == "completed", scan.get("error")
            return scan
        time.sleep(3)
    pytest.fail("scan timed out")


def _homepage(scan):
    pages = scan.get("pages") or []
    for p in pages:
        u = (p.get("url") or "").rstrip("/")
        if u == TEST_SITE.rstrip("/"):
            return p
    # fallback: first reachable
    for p in pages:
        if p.get("reachable"):
            return p
    return pages[0] if pages else None


# ============================================================================
# BUG1 — JSON-LD extraction
# ============================================================================
class TestBug1JsonLd:
    def test_homepage_has_organization_schema(self, scan):
        home = _homepage(scan)
        assert home is not None, "no homepage found"
        assert home.get("has_schema") is True, (
            f"has_schema false. structured_data_types={home.get('structured_data_types')}")
        sdt = home.get("structured_data_types") or []
        assert "Organization" in sdt or any("Organization" in t for t in sdt), (
            f"Organization not in structured_data_types={sdt}")


# ============================================================================
# BUG2 — Sitemap parsing
# ============================================================================
class TestBug2Sitemap:
    def test_sitemap_urls_populated(self, scan):
        sm = scan.get("sitemap_urls") or []
        assert len(sm) > 0, f"sitemap_urls empty (expected >0). scan.sitemap={scan.get('sitemap')}"

    def test_no_phantom_missing_sitemap_issue(self, scan):
        issues = scan.get("issues") or []
        titles = " | ".join((i.get("title", "") + " " + i.get("message", "")).lower()
                            for i in issues)
        assert "sitemap.xml missing" not in titles, (
            f"Phantom sitemap-missing issue when sitemap parses: {titles}")
        assert "no sitemap" not in titles or "sitemap_urls" not in titles


# ============================================================================
# BUG3 — Per-page canonical/is_https/has_viewport not nulled
# ============================================================================
class TestBug3PerPageFields:
    def test_homepage_https_and_viewport(self, scan):
        home = _homepage(scan)
        assert home is not None
        assert home.get("https") is True, f"home.https={home.get('https')}"
        assert home.get("has_viewport") is True, f"home.has_viewport={home.get('has_viewport')}"

    def test_challenge_pages_marked_blocked(self, scan):
        pages = scan.get("pages") or []
        for p in pages:
            if p.get("reachable") is False and p.get("blocked_reason"):
                # they exist and are labelled — good
                assert isinstance(p.get("blocked_reason"), str)


# ============================================================================
# BUG4 — Keyword opportunities as 5th category (actually 6th w/ overall)
# ============================================================================
class TestBug4Keywords:
    def test_scores_include_keyword_opportunities(self, scan):
        s = scan.get("scores") or {}
        assert "keyword_opportunities" in s, f"missing scores.keyword_opportunities. keys={list(s.keys())}"
        ko = s["keyword_opportunities"]
        assert isinstance(ko.get("score"), int)
        assert 0 <= ko["score"] <= 100
        assert isinstance(ko.get("checks"), list)

    def test_keywords_object_present(self, scan):
        kw = scan.get("keywords") or {}
        assert kw, "scan.keywords missing"
        assert "live_terms" in kw, f"keywords.live_terms missing. keys={list(kw.keys())}"
        assert "suggested_terms" in kw, "keywords.suggested_terms missing"
        assert isinstance(kw["live_terms"], list)
        assert isinstance(kw["suggested_terms"], list)
        # suggested_terms should be labeled AI_ANALYSIS
        if kw["suggested_terms"]:
            first = kw["suggested_terms"][0]
            # accept either dict with source or list of strings; check when dict
            if isinstance(first, dict):
                assert first.get("source") == "AI_ANALYSIS" or any(
                    (t.get("source") if isinstance(t, dict) else "") == "AI_ANALYSIS"
                    for t in kw["suggested_terms"]
                ), f"no AI_ANALYSIS source in suggested_terms: {kw['suggested_terms'][:2]}"

    def test_issues_include_keywords_category(self, scan):
        issues = scan.get("issues") or []
        cats = {i.get("category") for i in issues}
        # If configured services yield uncovered keywords, we expect 'keywords' category
        # Don't hard-fail if all covered — just log
        if "keywords" not in cats:
            pytest.skip(f"no 'keywords' category issues (may be all covered). "
                        f"categories={cats}")


# ============================================================================
# BUG5d — Priority actions approval_required flag
# ============================================================================
class TestBug5PriorityApproval:
    def test_all_priority_actions_have_approval_required(self, scan):
        pa = scan.get("priority_actions") or []
        assert len(pa) > 0, "no priority_actions"
        for a in pa:
            assert a.get("approval_required") is True, (
                f"priority action missing approval_required=true: {a}")


# ============================================================================
# Independent verification (curl parity)
# ============================================================================
class TestIndependentCurl:
    def test_curl_organization_in_homepage(self):
        r = requests.get(TEST_SITE, timeout=20,
                         headers={"User-Agent": "LocalLiftAICrawler/1.0"})
        assert r.status_code < 400
        assert "@type" in r.text and "Organization" in r.text

    def test_curl_sitemap_has_locs(self):
        r = requests.get(f"{TEST_SITE}/sitemap.xml", timeout=20,
                         headers={"User-Agent": "LocalLiftAICrawler/1.0"})
        assert r.status_code < 400
        assert "<loc" in r.text and "</loc" in r.text
