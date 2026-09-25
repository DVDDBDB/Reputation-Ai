"""Phase 4 tests — Comment-moderation partial merge, Monitoring, Reporting Upgrade,
Super Admin console, Feature-flag enforcement, Regression checks."""
import os
import time
import pytest
import requests

BASE = os.environ.get(
    "REACT_APP_BACKEND_URL",
    "https://reputation-ai-8.preview.emergentagent.com",
).rstrip("/")
API = f"{BASE}/api"

EXPECTED_CLASSES = {
    "Positive", "Normal", "Question", "Complaint", "Spam",
    "Abusive", "Hate-harassment", "Sexual-inappropriate", "Irrelevant-promotion",
}


def _login(email: str, password: str) -> dict:
    r = requests.post(f"{API}/auth/login",
                      json={"email": email, "password": password},
                      timeout=30)
    assert r.status_code == 200, f"login {email} failed: {r.status_code} {r.text}"
    j = r.json()
    tok = j.get("session_token") or j.get("token")
    assert tok, f"no token in login response: {j}"
    return {"headers": {"Authorization": f"Bearer {tok}"}, "token": tok,
            "user": j.get("user") or {}}


# ---------- Fixtures ----------

@pytest.fixture(scope="module")
def dental_ctx():
    ctx = _login("owner@brightsmile.demo", "Demo!2026")
    r = requests.get(f"{API}/businesses", headers=ctx["headers"], timeout=30).json()
    biz = r["businesses"] if isinstance(r, dict) else r
    dental = next((b for b in biz if "Bright Smile" in b.get("name", "")), biz[0])
    ctx["business_id"] = dental["id"]
    ctx["tenant_id"] = dental["tenant_id"]
    return ctx


@pytest.fixture(scope="module")
def bistro_ctx():
    ctx = _login("owner@bistro22.demo", "Demo!2026")
    r = requests.get(f"{API}/businesses", headers=ctx["headers"], timeout=30).json()
    biz = r["businesses"] if isinstance(r, dict) else r
    ctx["business_id"] = biz[0]["id"]
    return ctx


@pytest.fixture(scope="module")
def admin_ctx():
    return _login("admin@locallift.demo", "Admin!2026")


# ===========================================================================
# P0 FIX — comment-moderation PUT partial merge
# ===========================================================================

def _reset_moderation(dental_ctx) -> dict:
    """Reset by triggering GET (auto-creates defaults) then wiping via full rules PUT
    of defaults from a fresh GET. Simpler: GET defaults; return them."""
    biz = dental_ctx["business_id"]
    r = requests.get(f"{API}/businesses/{biz}/comment-moderation",
                     headers=dental_ctx["headers"], timeout=30)
    assert r.status_code == 200
    return r.json()


def test_moderation_get_has_9_classes(dental_ctx):
    j = _reset_moderation(dental_ctx)
    rules = j["moderation"]["rules"]
    assert set(rules.keys()) >= EXPECTED_CLASSES, (
        f"missing classes: {EXPECTED_CLASSES - set(rules.keys())}"
    )
    for k in EXPECTED_CLASSES:
        assert "reply" in rules[k] and "moderation" in rules[k], (
            f"class {k} missing reply/moderation fields: {rules[k]}"
        )


def test_moderation_put_partial_preserves_untouched(dental_ctx):
    biz = dental_ctx["business_id"]
    before = _reset_moderation(dental_ctx)["moderation"]["rules"]
    # Snapshot originals for the other 8 classes
    other_original = {k: dict(before[k]) for k in EXPECTED_CLASSES if k != "Positive"}
    positive_moderation_original = before["Positive"].get("moderation")

    payload = {"rules": {"Positive": {"reply": "autopilot"}}}
    r = requests.put(f"{API}/businesses/{biz}/comment-moderation",
                     headers=dental_ctx["headers"], json=payload, timeout=30)
    assert r.status_code == 200, r.text
    after = r.json()["moderation"]["rules"]

    # Positive.reply updated
    assert after["Positive"]["reply"] == "autopilot"
    # Positive.moderation preserved
    assert after["Positive"].get("moderation") == positive_moderation_original, (
        f"Positive.moderation was wiped: {after['Positive']}"
    )
    # All 8 other classes still present and fields intact
    for k, orig in other_original.items():
        assert k in after, f"class {k} was wiped by partial PUT"
        for f in ("reply", "moderation"):
            assert after[k].get(f) == orig.get(f), (
                f"{k}.{f} changed unexpectedly: {orig} -> {after[k]}"
            )


def test_moderation_put_classification_shortcut(dental_ctx):
    biz = dental_ctx["business_id"]
    payload = {"classification": "Complaint", "reply": "approval",
               "moderation": "flag"}
    r = requests.put(f"{API}/businesses/{biz}/comment-moderation",
                     headers=dental_ctx["headers"], json=payload, timeout=30)
    assert r.status_code == 200, r.text
    rules = r.json()["moderation"]["rules"]
    assert rules["Complaint"]["reply"] == "approval"
    assert rules["Complaint"]["moderation"] == "flag"
    # Other 8 classes still there
    assert set(rules.keys()) >= EXPECTED_CLASSES


def test_moderation_put_legacy_alias(dental_ctx):
    biz = dental_ctx["business_id"]
    payload = {"rules": {"Spam": {"reply_mode": "ignore",
                                    "moderation_action": "auto_hide"}}}
    r = requests.put(f"{API}/businesses/{biz}/comment-moderation",
                     headers=dental_ctx["headers"], json=payload, timeout=30)
    assert r.status_code == 200, r.text
    rules = r.json()["moderation"]["rules"]
    assert rules["Spam"]["reply"] == "ignore"
    assert rules["Spam"]["moderation"] == "auto_hide"
    assert set(rules.keys()) >= EXPECTED_CLASSES


# ===========================================================================
# Continuous Monitoring / Alerts
# ===========================================================================

def test_monitoring_run_returns_snapshot(dental_ctx):
    biz = dental_ctx["business_id"]
    r = requests.post(f"{API}/businesses/{biz}/monitoring/run",
                      headers=dental_ctx["headers"], timeout=60)
    assert r.status_code == 200, r.text
    j = r.json()
    for k in ("snapshot", "changes_detected", "alerts_created", "alerts"):
        assert k in j, f"missing key {k} in {list(j.keys())}"
    snap = j["snapshot"]
    # Snapshot should be non-zero for known seed
    assert snap.get("total_reviews", 0) > 0, f"unexpected empty snapshot: {snap}"
    assert snap.get("ig_comment_count", 0) > 0, f"unexpected empty ig counts: {snap}"


def test_monitoring_second_sync_no_changes(dental_ctx):
    biz = dental_ctx["business_id"]
    # First run to establish baseline
    r1 = requests.post(f"{API}/businesses/{biz}/monitoring/run",
                       headers=dental_ctx["headers"], timeout=60)
    assert r1.status_code == 200
    # Second run — no data changed
    r2 = requests.post(f"{API}/businesses/{biz}/monitoring/run",
                       headers=dental_ctx["headers"], timeout=60)
    assert r2.status_code == 200
    j2 = r2.json()
    assert j2.get("alerts_created", 0) == 0, (
        f"expected 0 new alerts on baseline-vs-baseline, got {j2.get('alerts_created')}"
    )


def test_alerts_list_and_mark_read(dental_ctx):
    biz = dental_ctx["business_id"]
    r = requests.get(f"{API}/businesses/{biz}/alerts",
                     headers=dental_ctx["headers"], timeout=30)
    assert r.status_code == 200, r.text
    j = r.json()
    assert "alerts" in j and "unread_count" in j
    alerts = j["alerts"]
    if alerts:
        aid = alerts[0]["id"]
        rr = requests.post(f"{API}/alerts/{aid}/read",
                           headers=dental_ctx["headers"], timeout=30)
        assert rr.status_code == 200
        assert rr.json().get("ok") is True


# ===========================================================================
# Reporting Upgrade
# ===========================================================================

@pytest.mark.parametrize("period", ["daily", "weekly", "monthly"])
def test_reports_period_generate_and_get(dental_ctx, period):
    biz = dental_ctx["business_id"]
    r = requests.post(f"{API}/businesses/{biz}/reports/period/generate",
                      headers=dental_ctx["headers"],
                      json={"period": period}, timeout=90)
    assert r.status_code == 200, r.text
    rep = r.json()["report"]
    assert rep["period"] == period
    assert "id" in rep
    # GET latest returns something
    rg = requests.get(f"{API}/businesses/{biz}/reports/period?period={period}",
                      headers=dental_ctx["headers"], timeout=30)
    assert rg.status_code == 200


def test_reports_list_history(dental_ctx):
    biz = dental_ctx["business_id"]
    r = requests.get(f"{API}/businesses/{biz}/reports/list",
                     headers=dental_ctx["headers"], timeout=30)
    assert r.status_code == 200, r.text
    reports = r.json()["reports"]
    assert isinstance(reports, list) and len(reports) >= 1


def test_reports_ask_ai(dental_ctx):
    biz = dental_ctx["business_id"]
    # ensure a weekly exists
    rep = requests.post(f"{API}/businesses/{biz}/reports/period/generate",
                        headers=dental_ctx["headers"],
                        json={"period": "weekly"}, timeout=90).json()["report"]
    r = requests.post(f"{API}/reports/{rep['id']}/ask",
                      headers=dental_ctx["headers"],
                      json={"question": "What is the trend?"}, timeout=90)
    assert r.status_code == 200, r.text
    j = r.json()
    ans = j.get("answer")
    assert ans and (isinstance(ans, str) and len(ans) > 0 or isinstance(ans, dict)), (
        f"no answer: {j}"
    )


def test_reports_pdf_export(dental_ctx):
    biz = dental_ctx["business_id"]
    rep = requests.post(f"{API}/businesses/{biz}/reports/period/generate",
                        headers=dental_ctx["headers"],
                        json={"period": "weekly"}, timeout=90).json()["report"]
    r = requests.get(f"{API}/reports/{rep['id']}/pdf",
                     headers=dental_ctx["headers"], timeout=60)
    assert r.status_code == 200
    assert r.headers.get("content-type", "").startswith("application/pdf"), (
        r.headers.get("content-type")
    )
    assert r.content[:5] == b"%PDF-", f"not a valid PDF: {r.content[:20]}"
    assert len(r.content) > 500


def test_reports_csv_export(dental_ctx):
    biz = dental_ctx["business_id"]
    rep = requests.post(f"{API}/businesses/{biz}/reports/period/generate",
                        headers=dental_ctx["headers"],
                        json={"period": "monthly"}, timeout=90).json()["report"]
    r = requests.get(f"{API}/reports/{rep['id']}/csv",
                     headers=dental_ctx["headers"], timeout=30)
    assert r.status_code == 200
    assert "csv" in r.headers.get("content-type", "").lower()
    assert len(r.content) > 10


def test_reports_schedules_get_put(dental_ctx):
    biz = dental_ctx["business_id"]
    r = requests.get(f"{API}/businesses/{biz}/report-schedules",
                     headers=dental_ctx["headers"], timeout=30)
    assert r.status_code == 200, r.text
    j = r.json()
    assert "schedules" in j
    assert "awaiting a live" in (j.get("demo_label") or "").lower()
    r2 = requests.put(f"{API}/businesses/{biz}/report-schedules",
                      headers=dental_ctx["headers"],
                      json={"period": "weekly", "cadence": "weekly",
                            "recipients": ["owner@brightsmile.demo"],
                            "enabled": True}, timeout=30)
    assert r2.status_code == 200, r2.text
    assert "awaiting a live" in (r2.json().get("demo_label") or "").lower()


# ===========================================================================
# Super Admin Console
# ===========================================================================

def test_admin_login_role(admin_ctx):
    r = requests.get(f"{API}/auth/me", headers=admin_ctx["headers"], timeout=30)
    assert r.status_code == 200, r.text
    u = r.json().get("user") or r.json()
    assert u.get("role") == "super_admin", f"expected super_admin, got {u}"


def test_admin_overview(admin_ctx):
    r = requests.get(f"{API}/admin/overview",
                     headers=admin_ctx["headers"], timeout=30)
    assert r.status_code == 200, r.text
    j = r.json()
    for k in ("tenants", "users", "businesses", "total_reviews", "total_comments",
              "audits_run", "approvals_pending", "alerts_open",
              "ai_chat_messages", "ai_activity_logs"):
        assert k in j, f"missing key {k}"
        assert isinstance(j[k], int) and j[k] >= 0


def test_admin_tenants_and_modules(admin_ctx):
    r = requests.get(f"{API}/admin/tenants",
                     headers=admin_ctx["headers"], timeout=30)
    assert r.status_code == 200, r.text
    tenants = r.json()["tenants"]
    assert isinstance(tenants, list) and len(tenants) >= 1
    for t in tenants:
        assert isinstance(t.get("modules"), dict) and len(t["modules"]) >= 1


def test_admin_users_no_password_hash(admin_ctx):
    r = requests.get(f"{API}/admin/users",
                     headers=admin_ctx["headers"], timeout=30)
    assert r.status_code == 200, r.text
    users = r.json()["users"]
    assert users
    for u in users:
        assert "password_hash" not in u, f"password_hash leaked in {u.get('email')}"


def test_admin_audit_log_sanitized(admin_ctx):
    r = requests.get(f"{API}/admin/audit-log?limit=200",
                     headers=admin_ctx["headers"], timeout=30)
    assert r.status_code == 200, r.text
    logs = r.json()["logs"]
    assert isinstance(logs, list)
    sensitive = {"reply_text", "text", "content", "raw", "review_text",
                 "body", "comment_text", "question", "message"}
    for row in logs:
        md = row.get("metadata") or {}
        for k, v in md.items():
            if k in sensitive:
                assert v == "[redacted — metadata only]", (
                    f"unsanitized sensitive key {k}={v!r}"
                )


def test_admin_ai_usage(admin_ctx):
    r = requests.get(f"{API}/admin/ai-usage",
                     headers=admin_ctx["headers"], timeout=30)
    assert r.status_code == 200, r.text
    j = r.json()
    assert "action_counts" in j and "recent" in j
    assert isinstance(j["action_counts"], list)


def test_admin_non_super_forbidden(dental_ctx):
    r = requests.get(f"{API}/admin/overview",
                     headers=dental_ctx["headers"], timeout=30)
    assert r.status_code == 403, f"expected 403, got {r.status_code}"


# ===========================================================================
# Feature-flag enforcement (via admin toggle)
# ===========================================================================

@pytest.mark.parametrize("module,method,path_tpl,payload", [
    ("comments", "GET", "/businesses/{biz}/ig-comments", None),
    ("reputation", "GET", "/businesses/{biz}/reviews", None),
    ("audit", "GET", "/businesses/{biz}/audit/latest", None),
    ("approvals", "GET", "/businesses/{biz}/approvals", None),
    ("reports", "GET", "/businesses/{biz}/reports/period?period=weekly", None),
    ("monitoring", "POST", "/businesses/{biz}/monitoring/run", {}),
])
def test_flag_disable_returns_403(admin_ctx, dental_ctx, module, method, path_tpl, payload):
    tid = dental_ctx["tenant_id"]
    biz = dental_ctx["business_id"]
    # Disable
    r = requests.put(f"{API}/admin/tenants/{tid}/flags",
                     headers=admin_ctx["headers"],
                     json={"module": module, "enabled": False}, timeout=30)
    assert r.status_code == 200, r.text
    try:
        url = API + path_tpl.format(biz=biz)
        if method == "GET":
            rr = requests.get(url, headers=dental_ctx["headers"], timeout=30)
        else:
            rr = requests.post(url, headers=dental_ctx["headers"],
                               json=payload or {}, timeout=30)
        assert rr.status_code == 403, (
            f"[{module}] expected 403 when disabled, got {rr.status_code}"
        )
    finally:
        # Re-enable
        requests.put(f"{API}/admin/tenants/{tid}/flags",
                     headers=admin_ctx["headers"],
                     json={"module": module, "enabled": True}, timeout=30)
    # Verify re-enabled works
    url = API + path_tpl.format(biz=biz)
    if method == "GET":
        rr2 = requests.get(url, headers=dental_ctx["headers"], timeout=60)
    else:
        rr2 = requests.post(url, headers=dental_ctx["headers"],
                            json=payload or {}, timeout=60)
    assert rr2.status_code == 200, (
        f"[{module}] expected 200 after re-enable, got {rr2.status_code} {rr2.text[:200]}"
    )


def test_flag_ai_manager_chat(admin_ctx, dental_ctx):
    tid = dental_ctx["tenant_id"]
    r = requests.put(f"{API}/admin/tenants/{tid}/flags",
                     headers=admin_ctx["headers"],
                     json={"module": "ai_manager", "enabled": False}, timeout=30)
    assert r.status_code == 200
    try:
        rr = requests.post(f"{API}/ai/chat",
                           headers=dental_ctx["headers"],
                           json={"business_id": dental_ctx["business_id"],
                                 "text": "hi"}, timeout=30)
        assert rr.status_code == 403, f"expected 403, got {rr.status_code}"
    finally:
        requests.put(f"{API}/admin/tenants/{tid}/flags",
                     headers=admin_ctx["headers"],
                     json={"module": "ai_manager", "enabled": True}, timeout=30)


def test_features_endpoint_reflects_flags(admin_ctx, dental_ctx):
    tid = dental_ctx["tenant_id"]
    # Ensure all enabled
    for m in ["comments", "reputation", "audit", "reports", "ai_manager",
              "approvals", "monitoring", "integrations"]:
        requests.put(f"{API}/admin/tenants/{tid}/flags",
                     headers=admin_ctx["headers"],
                     json={"module": m, "enabled": True}, timeout=30)
    r = requests.get(f"{API}/features",
                     headers=dental_ctx["headers"], timeout=30)
    assert r.status_code == 200, r.text
    j = r.json()
    assert "modules" in j
    assert j.get("is_super_admin") is False


# ===========================================================================
# Regression — Phase 1-3
# ===========================================================================

def test_regression_kpis_briefing_reviews(dental_ctx):
    biz = dental_ctx["business_id"]
    for path in [f"/businesses/{biz}/kpis",
                 f"/businesses/{biz}/briefing",
                 f"/businesses/{biz}/reviews",
                 f"/businesses/{biz}/complaints",
                 f"/businesses/{biz}/approvals",
                 f"/businesses/{biz}/audit/latest",
                 f"/businesses/{biz}/ig-comments",
                 f"/businesses/{biz}/comment-moderation",
                 f"/businesses/{biz}/integrations",
                 f"/businesses/{biz}/review-protocol"]:
        r = requests.get(f"{API}{path}",
                         headers=dental_ctx["headers"], timeout=60)
        assert r.status_code == 200, f"{path} => {r.status_code} {r.text[:200]}"


def test_regression_cross_tenant_blocked(dental_ctx, bistro_ctx):
    r = requests.get(f"{API}/businesses/{dental_ctx['business_id']}/reviews",
                     headers=bistro_ctx["headers"], timeout=30)
    assert r.status_code in (403, 404)
