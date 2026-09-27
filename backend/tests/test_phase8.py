"""Phase 8 backend tests — AEO / GEO / AI Visibility / Competitors."""
import os
import time
import pytest
import requests

BASE_URL = os.environ["REACT_APP_BACKEND_URL"].rstrip("/")

BRIGHTSMILE_ID = "biz_967f542af60d"
TEST_SITE = "https://www.sweetgreen.com"
SCAN_WAIT = 300  # 5 min max


def H(t): return {"Authorization": f"Bearer {t}"}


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


@pytest.fixture(scope="module")
def scan_result(owner_token):
    r = requests.post(
        f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/seo/scan",
        headers=H(owner_token),
        json={"kind": "quick", "website_url": TEST_SITE}, timeout=30)
    assert r.status_code == 200, r.text
    sid = r.json()["scan_id"]
    stages_seen = set()
    deadline = time.time() + SCAN_WAIT
    while time.time() < deadline:
        s = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/seo/scans/{sid}",
            headers=H(owner_token), timeout=30)
        assert s.status_code == 200
        js = s.json()
        stage = js.get("stage") or js.get("scan", {}).get("stage")
        if stage:
            stages_seen.add(stage)
        scan = js["scan"]
        if scan["status"] in ("completed", "failed"):
            scan["_stages_seen"] = list(stages_seen)
            return scan
        time.sleep(3)
    pytest.fail(f"scan {sid} did not complete in {SCAN_WAIT}s")


# ============================================================================
# AEO scores + rubric
# ============================================================================
class TestAEO:
    def test_aeo_overall_and_subs(self, scan_result):
        assert scan_result["status"] == "completed", scan_result.get("error")
        s = scan_result.get("scores") or {}
        assert "aeo_overall" in s
        aeo = s["aeo_overall"]
        assert isinstance(aeo.get("score"), int) and 0 <= aeo["score"] <= 100
        # 6 sub-scores expected
        sub_keys = [k for k in s.keys() if k.startswith("aeo_") and k != "aeo_overall"]
        assert len(sub_keys) >= 6, f"expected >=6 aeo_* sub-scores, got {sub_keys}"
        for k in sub_keys:
            assert isinstance(s[k].get("checks"), list), f"{k} missing checks"


# ============================================================================
# GEO scores
# ============================================================================
class TestGEO:
    def test_geo_overall_and_subs(self, scan_result):
        s = scan_result.get("scores") or {}
        assert "geo_overall" in s
        sub_keys = [k for k in s.keys() if k.startswith("geo_") and k != "geo_overall"]
        assert len(sub_keys) >= 6, f"expected >=6 geo_* sub-scores, got {sub_keys}"


# ============================================================================
# AI Visibility + Digital Visibility
# ============================================================================
class TestVisibilityScore:
    def test_ai_visibility_score(self, scan_result):
        s = scan_result.get("scores") or {}
        assert "ai_visibility" in s
        assert "digital_visibility_overall" in s
        assert isinstance(s["digital_visibility_overall"].get("score"), int)


# ============================================================================
# Questions
# ============================================================================
class TestQuestions:
    def test_questions_shape(self, scan_result):
        qs = scan_result.get("questions") or []
        assert len(qs) >= 10, f"expected >=10 questions, got {len(qs)}"
        for q in qs:
            assert q.get("id")
            assert q.get("question")
            cov = q.get("coverage") or {}
            assert cov.get("status") in ("strong", "partial", "missing"), cov
            assert "evidence_url" in cov
            assert "match_ratio" in cov


# ============================================================================
# External signals
# ============================================================================
class TestExternalSignals:
    def test_signals_shape(self, scan_result):
        ext = scan_result.get("external_signals") or {}
        for k in ("nominatim", "wikipedia", "wikidata"):
            assert k in ext, f"missing external_signals.{k}"


# ============================================================================
# AI Visibility probes are REAL
# ============================================================================
class TestVisibilityProbes:
    def test_probes_present(self, scan_result):
        probes = scan_result.get("ai_visibility_probes") or []
        assert len(probes) >= 1, "no AI visibility probes in scan"
        # at least one non-empty response_text
        assert any((p.get("response_text") or "").strip() for p in probes), \
            "no probe has non-empty response_text"
        # engine labels
        labels = {p.get("engine_label") for p in probes}
        assert labels & {"GPT (OpenAI)", "Gemini 3 Flash (Google)"}, labels
        for p in probes:
            assert p.get("source") == "AI_VISIBILITY_TEST", p.get("source")

    def test_disclaimer(self, scan_result):
        d = scan_result.get("ai_visibility_disclaimer") or ""
        assert "directional snapshot" in d.lower(), d


# ============================================================================
# Stages progression
# ============================================================================
class TestStages:
    def test_stages_seen(self, scan_result):
        seen_raw = set(scan_result.get("_stages_seen") or [])
        # Normalize trailing ellipsis / whitespace
        seen = {s.rstrip("…. ").strip() for s in seen_raw}
        wanted = {"Checking AEO", "Analysing GEO", "Checking competitors",
                  "Checking AI visibility", "Generating AI recommendations"}
        assert seen & wanted, f"none of Phase 8 stages seen: {seen_raw}"


# ============================================================================
# Competitors CRUD + suggest + analyse
# ============================================================================
class TestCompetitorsCRUD:
    def test_add_list_delete(self, owner_token):
        # add
        r = requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/competitors",
            headers=H(owner_token),
            json={"name": "TEST_Aspen Dental",
                  "website": "https://www.aspendental.com"},
            timeout=30)
        assert r.status_code == 200, r.text
        cid = r.json()["competitor"]["id"]
        # list
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/competitors",
            headers=H(owner_token), timeout=30)
        assert r.status_code == 200
        names = [c["name"] for c in r.json()["competitors"]]
        assert "TEST_Aspen Dental" in names
        # delete
        r = requests.delete(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/competitors/{cid}",
            headers=H(owner_token), timeout=30)
        assert r.status_code == 200

    def test_suggest(self, owner_token):
        r = requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/competitors/suggest",
            headers=H(owner_token), timeout=120)
        assert r.status_code == 200, r.text
        j = r.json()
        assert isinstance(j.get("suggested"), list)

    def test_analyse(self, owner_token):
        # Ensure at least one competitor exists
        requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/competitors",
            headers=H(owner_token),
            json={"name": "TEST_Castle Dental",
                  "website": "https://www.castledental.com"}, timeout=30)
        r = requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/competitors/analyse",
            headers=H(owner_token), timeout=300)
        assert r.status_code == 200, r.text
        j = r.json()
        assert "business" in j and "competitors" in j and "narrative" in j
        narr = j["narrative"]
        assert narr.get("source") == "AI_ANALYSIS"
        assert "doing_better" in narr and "recommendations" in narr


# ============================================================================
# Visibility test endpoint
# ============================================================================
class TestVisibilityEndpoints:
    def test_run_test(self, owner_token):
        r = requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/visibility/test",
            headers=H(owner_token),
            json={"queries": ["Best dentist near me"]}, timeout=180)
        assert r.status_code == 200, r.text
        j = r.json()
        assert "probes" in j and len(j["probes"]) >= 1
        assert "directional snapshot" in j["disclaimer"].lower()

    def test_history(self, owner_token):
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/visibility/history",
            headers=H(owner_token), timeout=30)
        assert r.status_code == 200
        j = r.json()
        assert isinstance(j.get("tests"), list)
        if j["tests"]:
            assert j["tests"][0].get("source") == "AI_VISIBILITY_TEST"


# ============================================================================
# AEO generate-answer creates approval
# ============================================================================
class TestAeoGenerate:
    def test_generate_answer_creates_approval(self, owner_token, scan_result):
        qs = scan_result.get("questions") or []
        if not qs:
            pytest.skip("no questions in scan")
        qid = qs[0]["id"]
        r = requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/aeo/generate-answer",
            headers=H(owner_token),
            json={"scan_id": scan_result["id"], "question_id": qid},
            timeout=180)
        assert r.status_code == 200, r.text
        j = r.json()
        ap = j["approval"]
        assert ap["type"] == "aeo_fix"
        pp = ap["proposed_payload"]
        assert pp.get("proposed_heading")
        assert pp.get("proposed_answer")
        assert pp.get("applied_state")


# ============================================================================
# Isolation
# ============================================================================
class TestIsolation:
    def test_bistro_cannot_see_bright_competitors(self, bistro_token):
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/competitors",
            headers=H(bistro_token), timeout=15)
        assert r.status_code in (403, 404)

    def test_bistro_cannot_see_bright_visibility_history(self, bistro_token):
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/visibility/history",
            headers=H(bistro_token), timeout=15)
        assert r.status_code in (403, 404)


# ============================================================================
# OpenAPI
# ============================================================================
class TestOpenAPI:
    def test_phase8_routes(self):
        r = requests.get(f"{BASE_URL}/api/openapi.json", timeout=30)
        assert r.status_code == 200
        paths = r.json()["paths"]
        wanted = [
            "/api/businesses/{business_id}/seo/scan",
            "/api/businesses/{business_id}/competitors",
            "/api/businesses/{business_id}/competitors/suggest",
            "/api/businesses/{business_id}/competitors/analyse",
            "/api/businesses/{business_id}/visibility/test",
            "/api/businesses/{business_id}/visibility/history",
            "/api/businesses/{business_id}/aeo/generate-answer",
        ]
        for p in wanted:
            assert p in paths, f"missing openapi path {p}"


# ============================================================================
# Regression Phase 1-7
# ============================================================================
class TestRegression:
    @pytest.fixture(scope="class")
    def admin_token(self):
        r = requests.post(f"{BASE_URL}/api/auth/login",
                          json={"email": "admin@locallift.demo",
                                "password": "Admin!2026"}, timeout=30)
        assert r.status_code == 200
        return r.json()["session_token"]

    def test_businesses(self, owner_token):
        assert requests.get(f"{BASE_URL}/api/businesses",
                            headers=H(owner_token), timeout=15).status_code == 200

    def test_reviews(self, owner_token):
        assert requests.get(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/reviews",
                            headers=H(owner_token), timeout=30).status_code == 200

    def test_ig_comments(self, owner_token):
        assert requests.get(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/ig-comments",
                            headers=H(owner_token), timeout=30).status_code == 200

    def test_approvals(self, owner_token):
        assert requests.get(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/approvals",
                            headers=H(owner_token), timeout=30).status_code == 200

    def test_reports_period(self, owner_token):
        assert requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/reports/period?period=weekly",
            headers=H(owner_token), timeout=60).status_code == 200

    def test_monitoring_run(self, owner_token):
        assert requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/monitoring/run",
            headers=H(owner_token), timeout=120).status_code == 200

    def test_discovery_search(self, owner_token):
        assert requests.post(f"{BASE_URL}/api/discovery/search",
                             json={"name": "zzzzznotarealbizXYZ"},
                             headers=H(owner_token), timeout=60).status_code == 200

    def test_whatsapp_threads(self, owner_token):
        assert requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/threads",
            headers=H(owner_token), timeout=30).status_code == 200

    def test_whatsapp_verify(self, owner_token):
        assert requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/verify",
            headers=H(owner_token), timeout=30).status_code == 200

    def test_admin_tenants(self, admin_token):
        assert requests.get(f"{BASE_URL}/api/admin/tenants",
                            headers=H(admin_token), timeout=15).status_code == 200

    def test_seo_scans_list(self, owner_token):
        assert requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/seo/scans",
            headers=H(owner_token), timeout=30).status_code == 200

    def test_google_status(self, owner_token):
        assert requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/google/status",
            headers=H(owner_token), timeout=15).status_code == 200


# ============================================================================
# Phantom-free (Phase 7 regression on sweetgreen)
# ============================================================================
class TestPhase7Phantoms:
    def test_sitemap_and_schema(self, scan_result):
        sm = scan_result.get("sitemap_urls") or []
        assert len(sm) > 0, "sitemap_urls empty"
        pages = scan_result.get("pages") or []
        home = next((p for p in pages
                     if p.get("url", "").rstrip("/") == TEST_SITE.rstrip("/")),
                    pages[0] if pages else None)
        assert home is not None
        assert home.get("has_schema") is True, home.get("structured_data_types")
        types = home.get("structured_data_types") or []
        assert "Organization" in types, types
        # 5 SEO categories
        s = scan_result.get("scores") or {}
        for k in ("website_health", "technical_seo", "on_page_seo",
                  "content_seo", "local_seo"):
            assert k in s, f"missing SEO category {k}"
