"""Backend verification for emergentintegrations → litellm migration."""
import os
import re
import time
import json
import subprocess
import pytest
import requests

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL") or open("/app/frontend/.env").read().split("REACT_APP_BACKEND_URL=")[1].split()[0]
BASE_URL = BASE_URL.rstrip("/")
API = f"{BASE_URL}/api"

OWNER_EMAIL = "owner@brightsmile.demo"
OWNER_PW = "Demo!2026"


@pytest.fixture(scope="session")
def session():
    s = requests.Session()
    r = s.post(f"{API}/auth/login", json={"email": OWNER_EMAIL, "password": OWNER_PW}, timeout=30)
    assert r.status_code == 200, f"login failed: {r.status_code} {r.text[:200]}"
    tok = r.json().get("session_token") or r.json().get("token")
    assert tok, f"no token in {r.json()}"
    s.headers.update({"Authorization": f"Bearer {tok}"})
    return s


@pytest.fixture(scope="session")
def business_id(session):
    r = session.get(f"{API}/businesses", timeout=30)
    assert r.status_code == 200, r.text[:300]
    j = r.json()
    bizs = j if isinstance(j, list) else j.get("businesses", [])
    assert bizs, f"no businesses: {j}"
    bid = bizs[0].get("id") or bizs[0].get("business_id")
    assert bid
    return bid


# --- Migration source hygiene ---
class TestMigrationHygiene:
    def test_no_emergentintegrations_imports_in_backend(self):
        out = subprocess.run(
            ["grep", "-rn", "--include=*.py", "--exclude-dir=tests",
             "-E", r"^\s*(from|import)\s+emergentintegrations", "/app/backend"],
            capture_output=True, text=True
        )
        imports = [l for l in out.stdout.splitlines() if l.strip()]
        assert not imports, f"emergentintegrations imports found: {imports}"

    def test_vps_venv_cannot_import_emergentintegrations(self):
        r = subprocess.run(["/tmp/vps_venv/bin/python", "-c", "import emergentintegrations"],
                          capture_output=True, text=True)
        assert r.returncode != 0 and "No module named" in r.stderr

    def test_vps_venv_imports_server(self):
        r = subprocess.run(
            ["/tmp/vps_venv/bin/python", "-c", "import sys; sys.path.insert(0, '/app/backend'); import server; print('OK')"],
            capture_output=True, text=True, timeout=60, cwd="/app/backend"
        )
        assert r.returncode == 0, f"import failed: {r.stderr[-500:]}"
        assert "OK" in r.stdout

    def test_requirements_no_emergentintegrations_has_litellm(self):
        txt = open("/app/backend/requirements.txt").read()
        assert "emergentintegrations" not in txt
        assert "litellm==1.80.0" in txt

    def test_no_hardcoded_api_keys_in_code(self):
        out = subprocess.run(
            ["bash", "-c",
             "grep -rE 'sk-emergent-[A-Za-z0-9]{10,}|sk-proj-[A-Za-z0-9]{10,}|AIzaSy[A-Za-z0-9_-]{20,}' "
             "/app/backend /app/frontend/src /app/DEPLOYMENT.md /app/.env.example "
             "--include='*.py' --include='*.js' --include='*.jsx' --include='*.md' "
             "--exclude-dir=node_modules 2>/dev/null || true"],
            capture_output=True, text=True
        )
        leaks = [l for l in out.stdout.splitlines() if l.strip()]
        assert not leaks, f"Hardcoded keys found: {leaks}"


# --- AI functional paths ---
class TestAIFlows:
    def test_briefing_regenerate(self, session, business_id):
        r = session.post(f"{API}/businesses/{business_id}/briefing/regenerate", json={}, timeout=90)
        assert r.status_code == 200, f"{r.status_code} {r.text[:300]}"
        d = r.json()
        assert d.get("headline") or d.get("briefing", {}).get("headline"), f"no headline: {d}"

    def test_ai_manager_chat(self, session, business_id):
        r = session.post(f"{API}/ai/chat",
                        json={"business_id": business_id, "text": "what is our average rating?"},
                        timeout=120)
        assert r.status_code == 200, f"{r.status_code} {r.text[:300]}"
        d = r.json()
        reply = d.get("reply") or d.get("text") or d.get("response") or json.dumps(d)
        assert len(reply) > 20, f"short reply: {reply}"

    def test_ai_manager_chat_reply_reviews_actions(self, session, business_id):
        r = session.post(f"{API}/ai/chat",
                        json={"business_id": business_id, "text": "please draft replies to the pending reviews"},
                        timeout=180)
        assert r.status_code == 200, f"{r.status_code} {r.text[:300]}"
        d = r.json()
        # action_cards may or may not be present depending on state; just ensure call succeeds and has reply
        reply = d.get("reply") or d.get("text") or ""
        assert isinstance(d, dict)
        print("action_cards:", bool(d.get("action_cards")), "reply len:", len(reply))

    def test_review_generate_reply(self, session, business_id):
        r = session.get(f"{API}/businesses/{business_id}/reviews", timeout=30)
        assert r.status_code == 200, r.text[:300]
        reviews = r.json() if isinstance(r.json(), list) else r.json().get("reviews", [])
        assert reviews, "no reviews seeded"
        # find one without an existing reply or just pick first
        rid = reviews[0].get("id") or reviews[0].get("review_id")
        r2 = session.post(f"{API}/reviews/{rid}/generate_reply", json={}, timeout=90)
        assert r2.status_code == 200, f"{r2.status_code} {r2.text[:400]}"
        d = r2.json()
        txt = d.get("reply_text") or d.get("text") or d.get("reply")
        assert txt and len(txt) > 10, f"no reply_text: {d}"

    def test_visibility_probe_openai_and_gemini(self, session, business_id):
        r = session.post(f"{API}/businesses/{business_id}/visibility/test",
                        json={"queries": ["best dentist near me"]},
                        timeout=180)
        assert r.status_code == 200, f"{r.status_code} {r.text[:400]}"
        d = r.json()
        probes = d.get("probes") or d.get("results") or d
        # flatten probe entries
        if isinstance(probes, dict):
            probes = probes.get("probes") or []
        assert isinstance(probes, list) and probes, f"no probes: {d}"
        engines = {}
        for p in probes:
            engine = p.get("engine") or p.get("engine_label") or p.get("engine_name") or p.get("engine_key") or ""
            txt = p.get("response_text") or p.get("response") or ""
            err = p.get("error")
            engines.setdefault(engine, []).append((len(txt or ""), err))
        print("engines:", engines)
        gpt_ok = any("GPT" in e or "OpenAI" in e for e in engines)
        gem_ok = any("Gemini" in e for e in engines)
        assert gpt_ok and gem_ok, f"missing engines: {list(engines.keys())}"
        for eng, items in engines.items():
            if "GPT" in eng or "Gemini" in eng:
                for length, err in items:
                    assert not err, f"{eng} error: {err}"
                    assert length > 20, f"{eng} short response: {length}"

    def test_period_report_generate(self, session, business_id):
        r = session.post(f"{API}/businesses/{business_id}/reports/period/generate",
                        json={"period": "weekly"},
                        timeout=180)
        assert r.status_code == 200, f"{r.status_code} {r.text[:400]}"
        d = r.json()
        nar = d.get("what_happened") or d.get("narrative", {}).get("what_happened") or d.get("report", {}).get("what_happened")
        assert nar, f"no narrative what_happened: {list(d.keys())}"

    def test_review_protocol_regenerate(self, session, business_id):
        r = session.post(f"{API}/businesses/{business_id}/review-protocol/regenerate", json={}, timeout=90)
        assert r.status_code in (200, 201), f"{r.status_code} {r.text[:300]}"

    def test_audit_run(self, session, business_id):
        r = session.post(f"{API}/businesses/{business_id}/audit/run", json={}, timeout=180)
        assert r.status_code in (200, 201, 202), f"{r.status_code} {r.text[:300]}"


# --- Webhooks ---
class TestWebhooks:
    def test_instagram_verify_ok(self):
        tok = ""
        for line in open("/app/backend/.env"):
            if line.startswith("META_WEBHOOK_VERIFY_TOKEN="):
                tok = line.split("=", 1)[1].strip()
        assert tok, "no META_WEBHOOK_VERIFY_TOKEN"
        r = requests.get(f"{API}/webhooks/instagram",
                        params={"hub.mode": "subscribe", "hub.verify_token": tok, "hub.challenge": "XYZ123"},
                        timeout=15)
        assert r.status_code == 200
        assert r.text.strip() == "XYZ123"

    def test_instagram_verify_bad_token(self):
        r = requests.get(f"{API}/webhooks/instagram",
                        params={"hub.mode": "subscribe", "hub.verify_token": "wrong", "hub.challenge": "XYZ123"},
                        timeout=15)
        assert r.status_code == 403
        assert "XYZ123" not in r.text

    def test_instagram_post_event(self):
        r = requests.post(f"{API}/webhooks/instagram",
                         json={"object": "instagram", "entry": [{"id": "123", "changes": []}]},
                         timeout=15)
        assert r.status_code == 200
        assert r.json().get("status") == "received"

    def test_whatsapp_verify_bad_token(self, session, business_id):
        r = requests.get(f"{API}/webhooks/whatsapp/{business_id}",
                        params={"hub.mode": "subscribe", "hub.verify_token": "definitely-wrong", "hub.challenge": "C"},
                        timeout=15)
        assert r.status_code == 403


# --- Regression ---
class TestRegression:
    def test_businesses_list(self, session):
        r = session.get(f"{API}/businesses", timeout=30)
        assert r.status_code == 200

    def test_reviews_list(self, session, business_id):
        r = session.get(f"{API}/businesses/{business_id}/reviews", timeout=30)
        assert r.status_code == 200

    def test_approvals_list(self, session, business_id):
        r = session.get(f"{API}/businesses/{business_id}/approvals", timeout=30)
        assert r.status_code in (200, 404)  # endpoint shape may vary

    def test_competitors_list(self, session, business_id):
        r = session.get(f"{API}/businesses/{business_id}/competitors", timeout=30)
        assert r.status_code == 200


# --- ZIP integrity ---
class TestZipDeliverable:
    def test_zip_served_over_preview(self):
        r = requests.head(f"{BASE_URL}/locallift-ai-vps.zip", timeout=30)
        assert r.status_code == 200
        assert "zip" in r.headers.get("content-type", "")

    def test_zip_contents(self):
        import zipfile
        z = zipfile.ZipFile("/app/frontend/public/locallift-ai-vps.zip")
        names = z.namelist()
        assert any(n.startswith("locallift-ai/backend/") for n in names)
        assert any(n.startswith("locallift-ai/frontend/") for n in names)
        assert "locallift-ai/DEPLOYMENT.md" in names
        assert "locallift-ai/.env.example" in names
        assert "locallift-ai/frontend/.env.example" in names
        assert not any("node_modules" in n for n in names)
        assert not any("__pycache__" in n for n in names)
        assert not any(n.endswith("/.env") or n.endswith("backend/.env") or n.endswith("frontend/.env") for n in names)
        assert not any(n.startswith("locallift-ai/memory/") or "/memory/" in n for n in names)
        # requirements.txt in zip must not have emergentintegrations
        reqs = z.read("locallift-ai/backend/requirements.txt").decode()
        assert "emergentintegrations" not in reqs
        assert "litellm==1.80.0" in reqs

    def test_zip_no_secret_leak(self):
        # ensure neither EMERGENT_LLM_KEY value nor META_WEBHOOK_VERIFY_TOKEN value present
        env = {}
        for line in open("/app/backend/.env"):
            if "=" in line:
                k, v = line.strip().split("=", 1)
                env[k] = v
        llm = env.get("EMERGENT_LLM_KEY") or env.get("LLM_API_KEY")
        meta = env.get("META_WEBHOOK_VERIFY_TOKEN")
        with open("/app/frontend/public/locallift-ai-vps.zip", "rb") as f:
            data = f.read()
        if llm and len(llm) > 10:
            assert llm.encode() not in data, "LLM key leaked in zip"
        if meta and len(meta) > 6:
            assert meta.encode() not in data, "META token leaked in zip"
