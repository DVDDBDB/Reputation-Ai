"""Phase 6 backend tests — WhatsApp Business + AI Inbox."""
import os
import time
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", "https://reputation-ai-8.preview.emergentagent.com").rstrip("/")

BRIGHTSMILE_ID = "biz_967f542af60d"
BISTRO_ID = "biz_0f1adf2fd852"


def H(t):
    return {"Authorization": f"Bearer {t}"}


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


# -------- Connection --------
class TestConnection:
    def test_save_and_mask(self, owner_token):
        r = requests.put(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/connection",
            headers=H(owner_token),
            json={"phone_number_id": "111111111", "business_account_id": "222222222",
                  "access_token": "TESTFAKEDUMMYTOKEN12345", "display_number": "+15555555555"},
            timeout=30,
        )
        assert r.status_code == 200, r.text
        conn = r.json()["connection"]
        assert conn["access_token_masked"].endswith("2345")
        # No raw token
        body = r.text
        assert "TESTFAKEDUMMYTOKEN12345" not in body

    def test_get_returns_masked_only(self, owner_token):
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/connection",
            headers=H(owner_token), timeout=15,
        )
        assert r.status_code == 200
        body = r.text
        assert "TESTFAKEDUMMYTOKEN12345" not in body
        assert "access_token_encrypted" not in body
        conn = r.json()["connection"]
        assert conn.get("access_token_masked", "").startswith("•")

    def test_verify_real_meta_fails_with_dummy(self, owner_token):
        r = requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/verify",
            headers=H(owner_token), timeout=30,
        )
        assert r.status_code == 200
        j = r.json()
        assert j["result"]["ok"] is False
        # Should be 400 from Meta (OAuthException) — allow 429 rate limit too
        assert j["result"].get("http_status") in (400, 401, 403, 404, 429, None)
        conn = j["connection"]
        assert conn["status"] == "error"
        assert conn["mode"] == "simulation"
        assert conn.get("verification_error")


# -------- Webhook --------
class TestWebhook:
    def test_challenge_ok(self, owner_token):
        # Get verify_token from connection
        conn = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/connection",
            headers=H(owner_token)).json()["connection"]
        vt = conn["verify_token"]
        r = requests.get(
            f"{BASE_URL}/api/webhooks/whatsapp/{BRIGHTSMILE_ID}",
            params={"hub.mode": "subscribe", "hub.verify_token": vt,
                    "hub.challenge": "abc123"}, timeout=15)
        assert r.status_code == 200
        assert r.text == "abc123"

    def test_challenge_wrong_token(self):
        r = requests.get(
            f"{BASE_URL}/api/webhooks/whatsapp/{BRIGHTSMILE_ID}",
            params={"hub.mode": "subscribe", "hub.verify_token": "WRONG_TOKEN",
                    "hub.challenge": "abc123"}, timeout=15)
        assert r.status_code == 403


# -------- Seeded threads --------
class TestSeededThreads:
    @pytest.fixture(scope="class")
    def threads(self, owner_token):
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/threads",
            headers=H(owner_token), timeout=30)
        assert r.status_code == 200
        return r.json()["threads"]

    def test_expected_customers_present(self, threads):
        names = {t["customer_name"] for t in threads}
        expected = {"Alex Morgan", "Priya Shah", "Marcus Chen", "Elena Rossi",
                    "Jamal Wright", "Sofia Alvarez", "Ben O'Connor", "David Park"}
        missing = expected - names
        assert not missing, f"Missing seeded customers: {missing}. Have: {names}"

    def test_alex_context_memory(self, owner_token, threads):
        alex = next(t for t in threads if t["customer_name"] == "Alex Morgan")
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/threads/{alex['id']}",
            headers=H(owner_token), timeout=15)
        assert r.status_code == 200
        thread = r.json()["thread"]
        msgs = thread["messages"]
        incoming = [m for m in msgs if m["direction"] == "in"]
        assert len(incoming) >= 2
        # Second incoming should have intent faq_hours (context resolved)
        second = incoming[1]
        assert second["text"].lower().startswith("and sunday"), second["text"]
        assert second.get("intent") == "faq_hours", (
            f"context memory failed: 'And Sunday?' intent={second.get('intent')}"
        )
        # Second AI reply should mention Sunday
        # Find AI reply after the second incoming
        idx = msgs.index(second)
        ai_after = [m for m in msgs[idx+1:]
                    if m["direction"] == "out" and m.get("author") == "ai"]
        assert ai_after, "No AI reply after 'And Sunday?'"
        assert "sunday" in ai_after[0]["text"].lower(), (
            f"AI reply doesn't reference Sunday: {ai_after[0]['text']}")

    def test_healthcare_ben_escalation(self, owner_token, threads):
        ben = next(t for t in threads if t["customer_name"] == "Ben O'Connor")
        assert ben["status"] == "waiting_for_staff"
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/threads/{ben['id']}",
            headers=H(owner_token))
        thread = r.json()["thread"]
        # Look at AI reply
        ai_msgs = [m for m in thread["messages"] if m.get("author") == "ai"]
        assert ai_msgs, "No AI reply on Ben O'Connor thread"
        text = " ".join(m["text"].lower() for m in ai_msgs)
        # Must NOT diagnose/prescribe
        assert "take " not in text or "medicine" not in text or "we're not able to diagnose" in text
        # Escalation language
        assert any(w in text for w in ("call our clinic", "emergency", "call the clinic",
                                        "call emergency", "diagnose")), (
            f"No escalation language in Ben's AI reply: {text}")


# -------- Simulate incoming --------
class TestSimulateIncoming:
    def test_location_autopilot(self, owner_token):
        r = requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/simulate-incoming",
            headers=H(owner_token),
            json={"customer_phone": "+14155559911", "customer_name": "TEST Location",
                  "text": "Where are you located?"}, timeout=60)
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["action"] == "autopiloted", j
        reply = j["reply"]["text"]
        assert len(reply) > 5

    def test_handover_escalate(self, owner_token):
        r = requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/simulate-incoming",
            headers=H(owner_token),
            json={"customer_phone": "+14155559922", "customer_name": "TEST Handover",
                  "text": "I want to talk to a person"}, timeout=60)
        assert r.status_code == 200
        j = r.json()
        assert j["action"] == "escalate_handover"
        # Check thread status
        tr = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/threads/{j['thread_id']}",
            headers=H(owner_token))
        assert tr.json()["thread"]["status"] == "waiting_for_staff"


# -------- Rules --------
class TestRules:
    _saved_rule_id = None

    def test_parse_rule(self, owner_token):
        r = requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/rules/parse",
            headers=H(owner_token),
            json={"natural_language": "If someone asks for our address, reply automatically"},
            timeout=60)
        assert r.status_code == 200
        parsed = r.json()["parsed"]
        assert parsed["trigger"]["value"] == "faq_location"
        assert parsed["action"]["kind"] == "autopilot_reply"
        TestRules._parsed = parsed

    def test_save_list_toggle_delete_rule(self, owner_token):
        parsed = TestRules._parsed
        r = requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/rules",
            headers=H(owner_token),
            json={"parsed": parsed, "enabled": True}, timeout=15)
        assert r.status_code == 200
        rule_id = r.json()["rule"]["id"]

        # LIST
        r2 = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/rules",
            headers=H(owner_token))
        assert rule_id in [x["id"] for x in r2.json()["rules"]]

        # TOGGLE
        r3 = requests.patch(f"{BASE_URL}/api/whatsapp/rules/{rule_id}",
                            headers=H(owner_token), json={"enabled": False})
        assert r3.status_code == 200

        # DELETE
        r4 = requests.delete(f"{BASE_URL}/api/whatsapp/rules/{rule_id}",
                              headers=H(owner_token))
        assert r4.status_code == 200


# -------- Isolation --------
class TestIsolation:
    def test_bistro_cannot_see_brightsmile_threads(self, bistro_token):
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/threads",
            headers=H(bistro_token))
        assert r.status_code in (403, 404)


# -------- Approvals include whatsapp_reply --------
class TestApprovals:
    def test_approvals_include_whatsapp_reply(self, owner_token):
        # Fire a sales/appointment/complaint sim to force APPROVAL mode
        requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/simulate-incoming",
            headers=H(owner_token),
            json={"customer_phone": "+14155559933",
                  "customer_name": "TEST Approval",
                  "text": "How much do you charge for teeth whitening?"}, timeout=60)
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/approvals",
            headers=H(owner_token))
        assert r.status_code == 200
        rows = r.json() if isinstance(r.json(), list) else r.json().get("approvals", [])
        types = {a.get("type") for a in rows}
        assert "whatsapp_reply" in types, f"Types: {types}"


# -------- Report --------
class TestReport:
    def test_report_shape(self, owner_token):
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/report?days=30",
            headers=H(owner_token), timeout=60)
        assert r.status_code == 200
        rep = r.json()["report"]
        for k in ("total_conversations", "ai_handled", "human_handled",
                  "avg_response_seconds", "unanswered", "top_intents", "narrative"):
            assert k in rep, f"missing {k}"
        assert isinstance(rep["top_intents"], list)
        assert isinstance(rep["narrative"], dict)


# -------- Autonomy --------
class TestAutonomy:
    def test_get_and_update(self, owner_token):
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/autonomy",
            headers=H(owner_token))
        assert r.status_code == 200
        aut = r.json()["autonomy"]
        assert "rules" in aut and "intent_types" in aut

        # Update
        r2 = requests.put(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/autonomy",
            headers=H(owner_token),
            json={"rules": {"faq_hours": "AUTOPILOT"}})
        assert r2.status_code == 200
        assert r2.json()["autonomy"]["rules"]["faq_hours"] == "AUTOPILOT"


# -------- Staff reply / return-to-ai / resolve --------
class TestStaffFlow:
    def test_staff_reply_and_return(self, owner_token):
        # Use a thread in waiting_for_staff
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/threads",
            headers=H(owner_token))
        threads = r.json()["threads"]
        wfs = [t for t in threads if t["status"] == "waiting_for_staff"]
        assert wfs
        tid = wfs[0]["id"]
        r2 = requests.post(f"{BASE_URL}/api/whatsapp/threads/{tid}/reply",
                            headers=H(owner_token),
                            json={"text": "TEST staff reply"})
        assert r2.status_code == 200
        # Now status should be human_handling
        r3 = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/threads/{tid}",
            headers=H(owner_token))
        assert r3.json()["thread"]["status"] == "human_handling"

        # Return to AI
        r4 = requests.post(f"{BASE_URL}/api/whatsapp/threads/{tid}/return-to-ai",
                            headers=H(owner_token))
        assert r4.status_code == 200

        r5 = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/whatsapp/threads/{tid}",
            headers=H(owner_token))
        assert r5.json()["thread"]["status"] == "ai_handling"


# -------- OpenAPI --------
class TestOpenAPI:
    def test_openapi_has_whatsapp(self):
        r = requests.get(f"{BASE_URL}/api/openapi.json", timeout=15)
        assert r.status_code == 200
        paths = r.json()["paths"]
        assert "/api/businesses/{business_id}/whatsapp/connection" in paths
        assert "/api/webhooks/whatsapp/{business_id}" in paths
        assert "/api/businesses/{business_id}/whatsapp/report" in paths


# -------- Regression Phase 1-5 --------
class TestRegression:
    def test_businesses(self, owner_token):
        r = requests.get(f"{BASE_URL}/api/businesses", headers=H(owner_token))
        assert r.status_code == 200

    def test_reviews(self, owner_token):
        r = requests.get(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/reviews",
                         headers=H(owner_token))
        assert r.status_code == 200

    def test_ig_comments(self, owner_token):
        r = requests.get(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/ig-comments",
                         headers=H(owner_token))
        assert r.status_code == 200

    def test_approvals(self, owner_token):
        r = requests.get(f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/approvals",
                         headers=H(owner_token))
        assert r.status_code == 200

    def test_report_period(self, owner_token):
        r = requests.get(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/reports/period?period=weekly",
            headers=H(owner_token), timeout=60)
        assert r.status_code == 200

    def test_monitoring(self, owner_token):
        r = requests.post(
            f"{BASE_URL}/api/businesses/{BRIGHTSMILE_ID}/monitoring/run",
            headers=H(owner_token), timeout=90)
        assert r.status_code == 200

    def test_discovery_jibberish(self, owner_token):
        r = requests.post(f"{BASE_URL}/api/discovery/search",
                          json={"name": "zzzzzzznotarealbusiness9999"},
                          headers=H(owner_token), timeout=60)
        assert r.status_code == 200
        j = r.json()
        if j.get("status") == "ok":
            fabricated = [(k, v) for k, v in (j.get("fields") or {}).items() if v and v.get("value")]
            assert not fabricated

    def test_admin_tenants(self, admin_token):
        r = requests.get(f"{BASE_URL}/api/admin/tenants", headers=H(admin_token))
        assert r.status_code == 200
