"""Offline tests for discovery v3 + presence analysis.

No network and no real MongoDB: every provider/fetch is monkeypatched and the
database is swapped for mongomock-motor. Run from backend/:

    pip install mongomock-motor
    python -m pytest tests/test_presence_discovery.py -n 0 -q
"""
import asyncio
import json
import os
import sys

import pytest

os.environ.setdefault("MONGO_URL", "mongodb://localhost:27017")
os.environ.setdefault("DB_NAME", "presence_test")
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("WHATSAPP_ENC_SECRET", "test-secret")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mongomock_motor import AsyncMongoMockClient  # noqa: E402

import db as db_module  # noqa: E402

db_module.db = AsyncMongoMockClient()["presence_test"]

import discovery  # noqa: E402
import handles as H  # noqa: E402
import presence_analysis as PA  # noqa: E402
import presence_providers as PP  # noqa: E402

PA.db = db_module.db


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Fixtures: a fictional dental clinic in Ahmedabad + a similarly named one in Surat
# ---------------------------------------------------------------------------

NAME, CITY, DESC = "Shree Krishna Dental Care", "Ahmedabad", "dental clinic for implants and braces"

PLACE_OK = {
    "source": "google_places", "place_id": "ChIJskDentalAhmedabad01", "cid": None,
    "name": "Shree Krishna Dental Care", "address": "12 Shivalik Plaza, Satellite, Ahmedabad, Gujarat 380015, India",
    "city": "Ahmedabad", "postcode": "380015", "country_code": "IN",
    "phone": "+91 79 2654 1234", "national_phone": "079 2654 1234",
    "website": "https://skdental.in/", "maps_url": "https://maps.google.com/?cid=439041101",
    "rating": 4.7, "review_count": 212, "category": "Dentist", "types": ["dentist"],
    "business_status": "OPERATIONAL", "lat": 23.0, "lng": 72.5,
}
PLACE_OTHER = dict(PLACE_OK, place_id="ChIJkrishnaSurat000002", name="Krishna Dental Clinic",
                   address="Ring Road, Surat, Gujarat 395002, India", city="Surat",
                   phone="+91 261 555 0000", website="https://krishnadentalsurat.com",
                   maps_url="https://maps.google.com/?cid=777")

HOME_HTML = """<html><head><title>Shree Krishna Dental Care | Dentist in Ahmedabad</title>
<meta name="description" content="Shree Krishna Dental Care offers root canal, implants and braces in Satellite, Ahmedabad. Book an appointment today.">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta property="og:site_name" content="Shree Krishna Dental Care">
<script type="application/ld+json">{"@context":"https://schema.org","@graph":[{"@type":"Dentist",
"name":"Shree Krishna Dental Care","telephone":"+91 79 2654 1234",
"address":{"@type":"PostalAddress","streetAddress":"12 Shivalik Plaza, Satellite","addressLocality":"Ahmedabad","postalCode":"380015","addressCountry":"IN"},
"sameAs":["https://www.linkedin.com/company/shree-krishna-dental-care/"]}]}</script>
</head><body><h1>Shree Krishna Dental Care</h1>
<p>""" + ("Gentle dental implants braces and root canal treatment in Ahmedabad. " * 40) + """</p>
<a href="tel:+917926541234">Call us</a>
<a href="https://wa.me/917926541234">WhatsApp</a>
<a href="https://www.instagram.com/skdentalcare/?hl=en">Instagram</a>
<a href="https://www.instagram.com/p/Cxyz123/">Latest post</a>
<a href="https://www.facebook.com/skdentalahmedabad/">Facebook</a>
<a href="https://www.facebook.com/sharer/sharer.php?u=x">Share</a>
<a href="/contact-us">Contact</a>
<iframe src="https://www.google.com/maps/embed?pb=!1m18!1m12!1s0x395e84f:0x1a2b3c4d!2sShree"></iframe>
<img src="a.jpg" alt="clinic"><img src="b.jpg">
</body></html>"""

CONTACT_HTML = """<html><head><title>Contact | Shree Krishna Dental Care</title></head><body>
<p>Email: hello@skdental.in</p><a href="mailto:hello@skdental.in">mail</a></body></html>"""

FB_HTML = """<html><head><title>Shree Krishna Dental Care | Ahmedabad</title>
<meta property="og:title" content="Shree Krishna Dental Care">
<meta property="og:description" content="Shree Krishna Dental Care, Ahmedabad. 3,412 likes · 15 talking about this · 210 were here. Dentist. skdental.in">
</head><body>skdental.in +91 79 2654 1234</body></html>"""

IG_LOGIN_WALL = "<html><head><title>Instagram</title></head><body>" + "x" * 300 + "</body></html>"

SEARCH = {
    f"{NAME} {CITY}": [
        {"url": "https://skdental.in/", "title": "Shree Krishna Dental Care - Best Dentist in Ahmedabad",
         "snippet": "Implants, braces and root canal in Satellite, Ahmedabad."},
        {"url": "https://www.justdial.com/Ahmedabad/Shree-Krishna-Dental", "title": "Shree Krishna Dental Care - Justdial",
         "snippet": "Satellite Ahmedabad"},
        {"url": "https://www.facebook.com/someotherdental", "title": "Other Dental Studio | Facebook", "snippet": ""},
    ],
    f"{NAME} {CITY} site:instagram.com": [
        {"url": "https://www.instagram.com/skdentalcare/", "title": "Shree Krishna Dental Care (@skdentalcare) • Instagram photos and videos",
         "snippet": "Dental clinic in Ahmedabad. Implants & braces."},
        {"url": "https://www.instagram.com/krishnadental_surat/", "title": "Krishna Dental (@krishnadental_surat) • Instagram",
         "snippet": "Dentist in Surat"},
        {"url": "https://www.instagram.com/p/Cabc/", "title": "Post", "snippet": ""},
    ],
    f"{NAME} {CITY} site:facebook.com": [
        {"url": "https://www.facebook.com/skdentalahmedabad/posts/123", "title": "Shree Krishna Dental Care - Ahmedabad | Facebook",
         "snippet": "Shree Krishna Dental Care, Ahmedabad. 3,412 likes"},
        {"url": "https://www.facebook.com/groups/ahmedabaddentists", "title": "Ahmedabad dentists group", "snippet": ""},
    ],
    f"{NAME} site:linkedin.com/company": [
        {"url": "https://in.linkedin.com/company/shree-krishna-dental-care", "title": "Shree Krishna Dental Care | LinkedIn",
         "snippet": "Hospitals and Health Care · Ahmedabad"},
        {"url": "https://in.linkedin.com/in/dr-krishna-shah", "title": "Dr Krishna Shah - Shree Krishna Dental Care | LinkedIn",
         "snippet": "Ahmedabad"},
    ],
}


class _Page(dict):
    pass


def _page(url, html, status=200):
    return {"ok": status < 400 and len(html) > 200, "status": status, "url": url,
            "final_url": url, "html": html, "error": None}


async def fake_fetch_page(url):
    u = url.lower()
    if "skdental.in/contact-us" in u:
        return _page(url, CONTACT_HTML + " " * 300)
    if "skdental.in" in u:
        return _page("https://skdental.in/", HOME_HTML)
    if "facebook.com/skdentalahmedabad" in u:
        return _page(url, FB_HTML + " " * 300)
    if "instagram.com" in u:
        return _page(url, IG_LOGIN_WALL)
    if "linkedin.com" in u:
        return {"ok": False, "status": 999, "url": url, "final_url": url, "html": "", "error": None}
    return {"ok": False, "status": 404, "url": url, "final_url": url, "html": "", "error": None}


def _install_fakes(monkeypatch, places=(PLACE_OK, PLACE_OTHER), search=SEARCH, llm=False):
    async def fake_maps(q):
        return {"places": list(places), "provider": "google_places", "error": None}

    async def fake_search(q, num=10):
        res = search.get(q, [])
        return {"provider": "serper", "knowledge_graph": None,
                "results": [dict(r, position=i + 1) for i, r in enumerate(res)]}

    async def empty_list(*a, **k):
        return []

    async def none(*a, **k):
        return None

    monkeypatch.setattr(discovery, "maps_places", fake_maps)
    monkeypatch.setattr(discovery, "search_web", fake_search)
    monkeypatch.setattr(discovery, "fetch_page", fake_fetch_page)
    monkeypatch.setattr(discovery, "nominatim_search", empty_list)
    monkeypatch.setattr(discovery, "wikipedia_lookup", none)
    monkeypatch.setattr(discovery, "providers_status", lambda: {
        "google_places": True, "search_provider": "serper", "country": "IN", "warnings": []})
    monkeypatch.setattr(discovery, "default_country", lambda: "IN")
    monkeypatch.setattr(discovery, "llm_available", lambda: llm)


# ---------------------------------------------------------------------------
# Normalisers
# ---------------------------------------------------------------------------

def test_instagram_normaliser():
    assert H.normalize_instagram("https://instagram.com/skdentalcare?igsh=abc")["url"] == \
        "https://www.instagram.com/skdentalcare/"
    assert H.normalize_instagram("https://www.instagram.com/p/Cxyz/") is None
    assert H.normalize_instagram("https://www.instagram.com/reel/abc/") is None
    assert H.normalize_instagram("https://www.instagram.com/explore/tags/dentist/") is None


def test_facebook_normaliser():
    assert H.normalize_facebook("https://m.facebook.com/skdentalahmedabad/posts/123")["url"] == \
        "https://www.facebook.com/skdentalahmedabad"
    assert H.normalize_facebook("https://www.facebook.com/profile.php?id=100064")["handle"] == "100064"
    assert H.normalize_facebook("https://www.facebook.com/sharer/sharer.php?u=x") is None
    assert H.normalize_facebook("https://www.facebook.com/groups/abc") is None
    assert H.normalize_facebook("http://www.facebook.com/2008/fbml") is None


def test_linkedin_normaliser():
    n = H.normalize_linkedin("https://in.linkedin.com/company/shree-krishna-dental-care?trk=x")
    assert n["url"] == "https://www.linkedin.com/company/shree-krishna-dental-care/"
    assert n["kind"] == "company"
    assert H.normalize_linkedin("https://www.linkedin.com/in/dr-krishna")["kind"] == "person"
    assert H.normalize_linkedin("https://www.linkedin.com/posts/abc") is None


def test_gbp_normaliser():
    assert H.normalize_google_business("https://maps.google.com/?cid=439041101")["cid"] == "439041101"
    n = H.normalize_google_business("https://www.google.com/maps/place/X/@23,72,17z/data=!4m6!1s0x0:0x1a2b?entry=ttu")
    assert n and n["cid"] == str(int("1a2b", 16))
    assert H.normalize_google_business("https://maps.app.goo.gl/AbCdEf")["kind"] == "maps_link"
    assert H.normalize_google_business("https://skdental.in") is None


def test_website_normaliser_rejects_directories():
    assert H.normalize_website("https://www.justdial.com/Ahmedabad/x") is None
    assert H.normalize_website("https://www.instagram.com/x") is None
    assert H.normalize_website("https://skdental.in/about")["url"] == "https://skdental.in"


def test_phone_normalisation_and_matching():
    assert H.normalize_phone("079 2654 1234", "IN") == "+917926541234"
    assert H.normalize_phone("+91 79 2654 1234") == "+917926541234"
    assert H.normalize_phone("9876543210", "IN") == "+919876543210"
    assert H.phones_match("+91 79 2654 1234", "07926541234")
    assert not H.phones_match("+91 79 2654 1234", "+91 261 555 0000")


def test_similarity():
    assert H.handle_similarity(NAME, "shreekrishnadentalcare") == 1.0
    assert H.handle_similarity(NAME, "skdentalcare") > 0.45
    assert H.handle_similarity(NAME, "pizzahutindia") < 0.45
    assert H.name_similarity(NAME, "Shree Krishna Dental Care - Ahmedabad | Facebook") >= 0.9


def test_meta_parsers():
    m = H.parse_instagram_meta("1,234 Followers, 56 Following, 78 Posts - See Instagram photos and videos from SK Dental (@skdentalcare)")
    assert m == {"followers": 1234, "following": 56, "posts": 78, "display_name": "SK Dental",
                 "username": "skdentalcare"}
    assert H.parse_facebook_meta("3.4K likes · 15 talking about this · 210 were here")["likes"] == 3400
    assert H.parse_count("1.2 lakh") == 120000


# ---------------------------------------------------------------------------
# Discovery pipeline
# ---------------------------------------------------------------------------

def test_discovery_identifies_all_handles(monkeypatch):
    _install_fakes(monkeypatch)
    out = run(discovery.discover_business(NAME, CITY, DESC))
    f = out["fields"]
    assert out["status"] == "ok"
    assert f["website"]["value"] == "https://skdental.in" and f["website"]["confidence"] == "HIGH"
    assert f["google_business"]["value"] == \
        "https://www.google.com/maps/place/?q=place_id:ChIJskDentalAhmedabad01"
    assert f["google_business"]["confidence"] == "HIGH"
    assert f["google_business"]["meta"]["place_id"] == "ChIJskDentalAhmedabad01"
    assert f["instagram"]["value"] == "https://www.instagram.com/skdentalcare/"
    assert f["instagram"]["confidence"] == "HIGH"
    assert any("Linked from skdental.in" in e for e in f["instagram"]["evidence"])
    # The Surat clinic is kept only as a lower alternative
    assert all("krishnadental_surat" not in f["instagram"]["value"] for _ in [0])
    assert f["facebook"]["value"] == "https://www.facebook.com/skdentalahmedabad"
    assert f["facebook"]["confidence"] == "HIGH"
    assert f["linkedin"]["value"] == "https://www.linkedin.com/company/shree-krishna-dental-care/"
    assert f["phone"]["value"] == "+917926541234" and f["phone"]["confidence"] == "HIGH"
    assert "Ahmedabad" in f["address"]["value"]
    assert f["category"]["value"] == "Dentist"
    assert f["description"]["value"] == DESC
    # Different-city place must not trigger the "pick your location" step
    assert out["candidates"] == []
    assert out["extras"]["emails"] == ["hello@skdental.in"]
    # Personal LinkedIn profile never wins
    assert "/in/" not in f["linkedin"]["value"]


def test_discovery_offers_branch_choice(monkeypatch):
    branch2 = dict(PLACE_OK, place_id="ChIJskDentalAhmedabad02",
                   address="88 SG Highway, Bodakdev, Ahmedabad, Gujarat 380054, India",
                   phone="+91 79 4000 1111", maps_url="https://maps.google.com/?cid=55")
    _install_fakes(monkeypatch, places=(PLACE_OK, branch2))
    out = run(discovery.discover_business(NAME, CITY, None))
    assert len(out["candidates"]) == 2
    assert out["primary_index"] is None  # equally good → user picks the branch
    assert {c["place_id"] for c in out["candidates"]} == {"ChIJskDentalAhmedabad01", "ChIJskDentalAhmedabad02"}


def test_discovery_not_found_without_data(monkeypatch):
    _install_fakes(monkeypatch, places=(), search={})

    async def no_page(url):
        return {"ok": False, "status": 0, "url": url, "final_url": url, "html": "", "error": "x"}
    monkeypatch.setattr(discovery, "fetch_page", no_page)
    out = run(discovery.discover_business("Zzqx Nonexistent Biz", "Ahmedabad"))
    assert out["status"] == "not_found"
    assert all(not v["value"] for k, v in out["fields"].items() if k != "description")


def test_ai_check_can_only_pick_existing_candidates(monkeypatch):
    # No website / Places → two plausible Instagram handles → AI picks #1.
    search = {
        f"{NAME} {CITY} site:instagram.com": [
            {"url": "https://www.instagram.com/shreekrishnadental_old/", "title": "Shree Krishna Dental (@shreekrishnadental_old)",
             "snippet": "Ahmedabad"},
            {"url": "https://www.instagram.com/shreekrishnadentalcare/", "title": "Shree Krishna Dental Care (@shreekrishnadentalcare)",
             "snippet": "Ahmedabad · implants & braces"},
        ]}
    _install_fakes(monkeypatch, places=(), search=search, llm=True)
    sent = {}

    class FakeChat:
        def __init__(self, session_id, system_message, model=None):
            pass

        async def send_message(self, msg):
            sent["payload"] = json.loads(msg.text)
            idx = next(c["i"] for c in sent["payload"]["platforms"]["instagram"]
                       if "shreekrishnadental_old" in c["url"])
            return json.dumps({"instagram": {"choice": idx, "confidence": "high",
                                             "reason": "Older official account"},
                               "facebook": {"choice": 99, "confidence": "high", "reason": "bad index"}})

    import llm_client
    monkeypatch.setattr(llm_client, "LlmChat", FakeChat)
    out = run(discovery.discover_business(NAME, CITY, DESC))
    assert out["ai_check"]["used"]
    assert out["fields"]["instagram"]["value"] == "https://www.instagram.com/shreekrishnadental_old/"
    assert any(e.startswith("AI check") for e in out["fields"]["instagram"]["evidence"])
    # An out-of-range index is ignored, never turned into a URL
    assert "facebook" not in out["ai_check"]["verdicts"]


def test_verify_url_rejects_wrong_platform(monkeypatch):
    out = run(discovery.verify_url("https://www.facebook.com/skdental", "instagram", NAME))
    assert out["ok"] is False and out["host_matches"] is False


# ---------------------------------------------------------------------------
# Presence analysis
# ---------------------------------------------------------------------------

BIZ = {
    "id": "biz_test1", "tenant_id": "ten_1", "name": NAME, "city": CITY,
    "website_url": "https://skdental.in", "google_business_url":
        "https://www.google.com/maps/place/?q=place_id:ChIJskDentalAhmedabad01",
    "google_place_id": "ChIJskDentalAhmedabad01",
    "instagram_url": "https://www.instagram.com/skdentalcare/",
    "facebook_url": "https://www.facebook.com/skdentalahmedabad",
    "linkedin_url": "https://www.linkedin.com/company/shree-krishna-dental-care/",
    "phone": "+917926541234", "address": PLACE_OK["address"],
    "business_category": "Dentist", "business_description": DESC,
}


def _install_analysis_fakes(monkeypatch):
    monkeypatch.setattr(discovery, "fetch_page", fake_fetch_page)
    monkeypatch.setattr(PA, "places_key", lambda: "test-key")
    monkeypatch.setattr(PA, "default_country", lambda: "IN")
    monkeypatch.setattr(PA, "llm_available", lambda: False)

    async def details(pid):
        return {"place": dict(PLACE_OK, hours=["Monday: 10 AM–7 PM"], photo_count=10,
                              reviews=[{"rating": 5, "text": "Painless implant!", "author": "A",
                                        "publish_time": "2026-09-30T10:00:00Z",
                                        "relative_time": "2 weeks ago"},
                                       {"rating": 2, "text": "Long wait", "author": "B",
                                        "publish_time": "2026-08-01T10:00:00Z",
                                        "relative_time": "2 months ago"}]),
                "error": None}
    monkeypatch.setattr(PA, "google_place_details", details)


def test_platform_analysers(monkeypatch):
    _install_analysis_fakes(monkeypatch)
    ctx = {"city": CITY, "country": "IN",
           "approved": {p: BIZ.get(PA.FIELD_OF[p]) for p in PA.PLATFORMS}}
    gbp = run(PA.analyse_google_business(BIZ, ctx))
    assert gbp["status"] == "analysed" and gbp["metrics"]["rating"] == 4.7
    assert ctx["gbp_phone"] == "+917926541234"
    status = {c["id"]: c["status"] for c in gbp["checks"]}
    assert status["rating"] == "pass" and status["review_volume"] == "pass"
    assert status["negative_reviews"] == "warn"

    web = run(PA.analyse_website(BIZ, ctx))
    ws = {c["id"]: c["status"] for c in web["checks"]}
    assert web["status"] == "analysed"
    assert ws["phone_matches_gbp"] == "pass"
    assert ws["schema"] == "pass"
    assert ws["links_socials"] == "pass"  # IG + FB in footer, LinkedIn via JSON-LD sameAs
    assert ws["whatsapp"] == "pass"
    assert web["metrics"]["emails"] == ["hello@skdental.in"]

    fb = run(PA.analyse_facebook(BIZ, ctx))
    assert fb["status"] == "analysed" and fb["metrics"]["likes"] == 3412

    li = run(PA.analyse_linkedin(BIZ, ctx))
    assert li["status"] == "limited" and li["score"] is None  # too little known to score honestly

    cons = PA.analyse_consistency(BIZ, {"google_business": gbp, "website": web}, ctx)
    cs = {c["id"]: c["status"] for c in cons["checks"]}
    assert cs["phone"] == "pass"


def test_full_job_with_mock_db(monkeypatch):
    _install_analysis_fakes(monkeypatch)

    async def flow():
        await PA.db.businesses.insert_one(dict(BIZ))
        doc = await PA.start_analysis("ten_1", "biz_test1", run_audit_after=False)
        for _ in range(100):
            await asyncio.sleep(0.05)
            cur = await PA.get_analysis("ten_1", doc["id"])
            if cur["status"] != "running":
                return cur
        return cur

    res = run(flow())
    assert res["status"] == "done", res.get("error")
    assert res["coverage"] == {"found": 5, "total": 5}
    assert res["ai_source"] == "rules"
    assert res["overall_score"] is not None
    assert all(s["status"] == "done" for s in res["steps"])
    assert res["platforms"]["instagram"]["status"] == "limited"
    assert res["ai"]["priority_actions"] is not None


def test_ai_output_is_sanitised():
    data = PA._sanitize_ai({"summary": "x", "overall_assessment": "amazing",
                            "platforms": {"tiktok": {"verdict": "no"}, "website": {"verdict": "ok",
                                          "recommendations": [{"action": "Add schema"}, "junk"]}},
                            "priority_actions": [{"action": "A"}, {"nope": 1}]})
    assert data["overall_assessment"] == "fair"
    assert "tiktok" not in data["platforms"]
    assert data["platforms"]["website"]["recommendations"] == [
        {"action": "Add schema", "why": "", "impact": "medium", "effort": "medium"}]
    assert [a["action"] for a in data["priority_actions"]] == ["A"]
    # Wrong types from the model never reach the UI
    bad = PA._sanitize_ai({"review_insights": {"positive_themes": "Friendly staff", "reply_tip": {"x": 1}},
                           "priority_actions": "do stuff", "content_ideas": [{"a": 1}, "Reel idea"],
                           "platforms": {"website": {"strengths": "fast", "recommendations": [{"action": {"x": 1}}]}}})
    assert bad["review_insights"]["positive_themes"] == ["Friendly staff"]
    assert bad["review_insights"]["reply_tip"] == ""
    assert bad["priority_actions"] == []
    assert bad["content_ideas"] == ["Reel idea"]
    assert bad["platforms"]["website"]["strengths"] == ["fast"]
    assert bad["platforms"]["website"]["recommendations"] == []


# ---------------------------------------------------------------------------
# Regression tests from code review
# ---------------------------------------------------------------------------

def test_review_normaliser_edge_cases():
    assert H.normalize_instagram("https://www.instagram.com/popular/dentist-ahmedabad/") is None
    assert H.normalize_instagram("https://help.instagram.com/123456") is None
    assert H.normalize_instagram("https://www.instagram.com/locations/123/x/") is None
    assert H.normalize_facebook("https://www.facebook.com/pg/SKDental/about/")["url"] == \
        "https://www.facebook.com/SKDental"
    assert H.normalize_facebook("https://developers.facebook.com/docs") is None
    assert H.normalize_facebook("https://business.facebook.com/latest") is None
    assert H.normalize_facebook("https://www.facebook.com/places/Things-to-do/123") is None
    assert H.normalize_facebook(
        "https://www.facebook.com/pages/category/Dentist/SK-Dental-Care-123456789012/")["handle"] == "123456789012"
    assert H.normalize_facebook(
        "https://www.facebook.com/plugins/page.php?href=https%3A%2F%2Fwww.facebook.com%2Fskdentalahmedabad&tabs=timeline"
    )["url"] == "https://www.facebook.com/skdentalahmedabad"
    assert H.normalize_website("https://drshah.wixsite.com/clinic/about")["url"] == "https://drshah.wixsite.com/clinic"
    assert H.normalize_website("https://sites.google.com/view/skdental/home")["url"] == \
        "https://sites.google.com/view/skdental"
    assert H.normalize_website("http://10.0.0.5:8080/") is None
    assert H.website_key("http://www.skdental.in/") == H.website_key("https://skdental.in")


def test_review_city_and_address_matching():
    assert not H.city_mentioned("New Delhi", "Action Area, New Town, Kolkata")
    assert not H.city_mentioned("Mumbai", "Renewal Centre, Navi Mumbaikar Road")
    assert H.city_mentioned("Mumbai", "Colaba, Bombay 400005")
    assert H.city_mentioned("Ahmedabad, Gujarat", "Satellite, Ahmedabad 380015")
    assert H.addresses_match("Plot 12345, SG Hwy, Ahmedabad 380054", "SG Highway, Ahmedabad 380054")
    assert H.handle_similarity("Parekh Eye Clinic", "peculiar_art") < 0.45
    assert H.handle_similarity("Parekh Eye Clinic", "pec_mumbai") >= 0.45


def test_review_malformed_schema_does_not_break_discovery(monkeypatch):
    bad_home = HOME_HTML.replace('"postalCode":"380015","addressCountry":"IN"',
                                 '"postalCode":380015,"addressCountry":{"@type":"Country","name":"India"}')

    async def fetch(url):
        if "skdental.in" in url and "contact" not in url:
            return _page("https://skdental.in/", bad_home)
        return await fake_fetch_page(url)
    _install_fakes(monkeypatch)
    monkeypatch.setattr(discovery, "fetch_page", fetch)
    out = run(discovery.discover_business(NAME, CITY, DESC))
    assert out["fields"]["instagram"]["value"] == "https://www.instagram.com/skdentalcare/"
    assert out["fields"]["website"]["confidence"] == "HIGH"


def test_review_same_site_and_listing_merge(monkeypatch):
    place = dict(PLACE_OK, website="http://www.skdental.in/")
    search = dict(SEARCH)
    search[f"{NAME} {CITY}"] = SEARCH[f"{NAME} {CITY}"] + [
        {"url": "https://maps.google.com/?cid=439041101", "title": "Shree Krishna Dental Care - Google Maps",
         "snippet": ""}]
    _install_fakes(monkeypatch, places=(place,), search=search)
    out = run(discovery.discover_business(NAME, CITY, DESC))
    web = out["fields"]["website"]
    assert web["value"] == "https://skdental.in" and not web["alternatives"]
    gbp = out["fields"]["google_business"]
    assert "place_id:ChIJskDentalAhmedabad01" in gbp["value"] and not gbp["alternatives"]


def test_review_search_api_failure_not_cached(monkeypatch):
    calls = {"n": 0}

    async def failing(q, num):
        calls["n"] += 1
        return None

    async def scrape(q, limit=10):
        return []
    monkeypatch.setenv("SERPER_API_KEY", "k")
    monkeypatch.setattr(PP, "_serper_search", failing)
    monkeypatch.setattr(PP, "scrape_web_search", scrape)
    run(PP.search_web("unique query for cache test", 10))
    run(PP.search_web("unique query for cache test", 10))
    assert calls["n"] == 2


def test_review_confirm_rejects_invalid_links(monkeypatch):
    from fastapi.testclient import TestClient

    import server
    monkeypatch.setattr(server, "start_background_monitoring", lambda: None)
    with TestClient(server.app) as client:
        r = client.post("/api/auth/register", json={
            "email": "badlink@skdental-example.com", "password": "secret123", "name": "O", "tenant_name": "O"})
        h = {"Authorization": f"Bearer {r.json()['session_token']}"}
        r = client.post("/api/discovery/confirm", headers=h, json={
            "name": NAME, "instagram_url": "https://www.instagram.com/p/Cxyz/", "start_analysis": False})
        assert r.status_code == 400
        r = client.post("/api/discovery/confirm", headers=h, json={
            "name": NAME, "website_url": "http://192.168.1.10/", "start_analysis": False})
        assert r.status_code == 400



# ---------------------------------------------------------------------------
# End-to-end through the FastAPI app (mock DB, mock network)
# ---------------------------------------------------------------------------

def test_api_detect_approve_analyse(monkeypatch):
    import time as _time

    from fastapi.testclient import TestClient

    import server
    monkeypatch.setattr(server, "start_background_monitoring", lambda: None)
    _install_fakes(monkeypatch)
    _install_analysis_fakes(monkeypatch)

    with TestClient(server.app) as client:
        r = client.post("/api/auth/register", json={
            "email": "owner@skdental-example.com", "password": "secret123",
            "name": "Owner", "tenant_name": "SK Dental"})
        assert r.status_code == 200, r.text
        h = {"Authorization": f"Bearer {r.json()['session_token']}"}

        r = client.post("/api/discovery/search", headers=h,
                        json={"name": NAME, "city": CITY, "description": DESC})
        assert r.status_code == 200, r.text
        fields = r.json()["fields"]
        assert fields["instagram"]["confidence"] == "HIGH"

        # The user approves everything except LinkedIn
        approved = [f for f in fields if fields[f]["value"] and f != "linkedin"]
        key = {"website": "website_url", "google_business": "google_business_url",
               "instagram": "instagram_url", "facebook": "facebook_url",
               "linkedin": "linkedin_url", "phone": "phone", "address": "address",
               "category": "business_category", "description": "business_description",
               "logo": "logo_url"}
        payload = {"name": NAME, "city": CITY, "confirmed_fields": approved,
                   "google_place_id": fields["google_business"]["meta"]["place_id"],
                   "discovery_confidence": {f: fields[f]["confidence"] for f in approved},
                   "discovery_reasons": {f: fields[f]["reason"] for f in approved}}
        for f in approved:
            payload[key[f]] = fields[f]["value"]
        r = client.post("/api/discovery/confirm", headers=h, json=payload)
        assert r.status_code == 200, r.text
        biz = r.json()["business"]
        aid = r.json()["analysis"]["id"]
        assert biz["linkedin_url"] is None
        assert biz["google_place_id"] == "ChIJskDentalAhmedabad01"

        doc = None
        for _ in range(100):
            _time.sleep(0.1)
            r = client.get(f"/api/businesses/{biz['id']}/presence/analyses/{aid}", headers=h)
            doc = r.json()["analysis"]
            if doc["status"] != "running" and all(
                    s["status"] in ("done", "failed") for s in doc["steps"]):
                break
        assert doc["status"] == "done", doc.get("error")
        assert doc["platforms"]["linkedin"]["status"] == "not_provided"
        assert doc["coverage"] == {"found": 4, "total": 5}
        assert {s["key"]: s["status"] for s in doc["steps"]}["audit"] == "done"

        r = client.get(f"/api/businesses/{biz['id']}/presence/latest", headers=h)
        assert r.json()["analysis"]["id"] == aid

        r = client.get(f"/api/businesses/{biz['id']}/audit/latest", headers=h)
        assert r.json()["audit"] is not None

        # Another tenant cannot read it
        r2 = client.post("/api/auth/register", json={
            "email": "other@other-example.com", "password": "secret123", "name": "O", "tenant_name": "O"})
        h2 = {"Authorization": f"Bearer {r2.json()['session_token']}"}
        r = client.get(f"/api/businesses/{biz['id']}/presence/analyses/{aid}", headers=h2)
        assert r.status_code == 404


def test_guarded_client_blocks_redirect_to_internal_address():
    import httpx
    from handles import PublicOnlyTransport

    def handler(request):
        if request.url.host == "93.184.216.34":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        return httpx.Response(200, text="SECRET")

    async def go():
        transport = PublicOnlyTransport(inner=httpx.MockTransport(handler))
        async with httpx.AsyncClient(transport=transport, follow_redirects=True) as c:
            with pytest.raises(httpx.ConnectError):
                await c.get("http://93.184.216.34/")
            with pytest.raises(httpx.ConnectError):
                await c.get("http://127.0.0.1:8080/")
    run(go())
