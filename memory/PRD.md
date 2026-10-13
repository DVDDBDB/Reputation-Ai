# LocalLift AI — PRD (Phase 6 · WhatsApp + AI Inbox)

## 2026-10-13 · Presence detection v3 + per-handle analysis
- **Detection** (`discovery.py`, `handles.py`, `presence_providers.py`): name + city + optional description → website, GBP, Instagram, Facebook, LinkedIn, phone, address, category, logo. Evidence-scored candidates (website links / JSON-LD sameAs / Maps embeds, Google Places API (New), knowledge panel, platform site: search, public profile checks, multi-source agreement) with alternatives; LLM may only pick among found candidates. Providers via env: GOOGLE_PLACES_API_KEY, SERPER_API_KEY (or SERPAPI/BRAVE), DISCOVERY_COUNTRY.
- **Approval**: onboarding review screen — approve / edit / re-search / reject per field, branch picker for multi-location results; only approved fields saved.
- **Analysis** (`presence_analysis.py`, `/presence` page): background job → GBP (Places details: rating, reviews, hours, photos) → website, Instagram (Graph API if connected, else public meta), Facebook, LinkedIn → NAP consistency → AI analysis (facts-only, sanitised; rules fallback) → full audit. Limited-data platforms get no score rather than a guessed one.
- Fixes: onboarding discover ignored city; confirm never started analysis; audit read empty `business_profiles` for discovery-created businesses; new business not selected after onboarding.
- Tests: `backend/tests/test_presence_discovery.py` (17 offline tests incl. API e2e with mongomock).

## 2026-09-25 · Phase 6 shipped
### WhatsApp Business API integration (honesty-first)
- **Simulation by default** until real Meta credentials verified. Every simulated surface labelled "Simulation — connect WhatsApp Business API to go live".
- **Encrypted credentials at rest** — Fernet (key derived from EMERGENT_LLM_KEY). Only masked last-4 ever returned to the frontend; the raw access token is never leaked.
- **Real Meta Graph API verify** — POST /verify hits `https://graph.facebook.com/v22.0/{phone_number_id}` with the token. Only on HTTP 200 + `id` in body does status flip to `connected/live`. With dummy creds this environment sees the real Meta OAuthException 190 — surfaced honestly in `verification_error`.
- **Webhook endpoints** — GET `/api/webhooks/whatsapp/{business_id}` returns the `hub.challenge` only when `hub.verify_token` matches; wrong token → 403. POST parses Meta Cloud webhook shape and feeds process_incoming_message.

### AI Inbox
- New `/inbox` route + sidebar "Inbox" nav item (per-company isolated, 404 on cross-tenant read).
- Seeded 24 realistic threads (13 Bright Smile Dental, 11 Bistro 22) covering EN/HI/GU FAQs, appointments, complaints, sales, spam, handover requests, and healthcare-sensitive medical-advice-seeking messages.
- **AI pipeline per incoming message**: LLM classifies intent (11 types), language (en/hi/gu + fast-heuristic pre-check), sentiment, urgency, is_handover, is_medical_advice → applies guardrails → executes rule + autonomy → drafts grounded reply.
- **Response modes per intent** (SUGGEST / APPROVAL / AUTOPILOT / ESCALATE). Defaults: FAQ hours/location/service → AUTOPILOT; price/appointment/complaint/sales → APPROVAL; human-handover/medical → ESCALATE; spam → AUTOPILOT (ignore).
- **Approval Inbox** picks up new `whatsapp_reply` approvals with intent + language metadata.
- **Human handover detection** (multilingual) → thread flips to `waiting_for_staff`, AI stops auto-replying, staff composer + Return-to-AI available.
- **Context memory** — full thread history feeds the reply LLM so follow-ups like "And Sunday?" after "What are your timings?" resolve correctly (verified in iteration_11 tests).
- **Healthcare hard rules** — Bright Smile: medical-advice questions never diagnose; return safe escalation in customer language + phone + thread → waiting_for_staff.

### Automations (natural language)
- LLM parses "If someone asks for our address, reply automatically" → `{trigger:{kind:intent, value:faq_location}, action:{kind:autopilot_reply}}` and the pipeline actually executes matching rules on new messages. List/toggle/delete supported.

### WhatsApp Reporting
- `GET /whatsapp/report?days=30` returns total conversations, AI vs human handled, unanswered, avg response time, top intents, complaints, appointments, leads, AI resolution rate + AI narrative ("what customers asked most", "needed staff intervention", "FAQs to add"). Rendered in Reports page under existing Daily/Weekly/Monthly tabs.

## 2026-10-08 · VPS portability — emergentintegrations → litellm
- New `backend/llm_client.py` (LlmChat/UserMessage shim on public litellm==1.80.0). Env: LLM_API_KEY (> EMERGENT_LLM_KEY), LLM_BASE_URL (preview: https://integrations.emergentagent.com/llm), LLM_MODEL (> AI_MODEL_NAME > gpt-5.4), LLM_MODEL_GEMINI (gemini/gemini-2.5-flash), LLM_GEMINI_API_KEY.
- 9 modules migrated; requirements.txt public-only; whatsapp Fernet fallback no longer hardcoded.
- Added /app/DEPLOYMENT.md, /app/.env.example, ZIP at /locallift-ai-vps.zip. Instagram webhook GET/POST at /api/webhooks/instagram (META_WEBHOOK_VERIFY_TOKEN, optional META_APP_SECRET HMAC).
- Tested: iteration_16 24/24 backend pass, fresh py3.12 venv install OK.

## 2026-09-27 · Phase 8 Bug-fix Pass (2 defects → fixed)
- **BUG 1 rubric aggregation**: `_check()` was earning full weight for any falsy-but-not-`False` input (empty strings, empty lists like `"" and phone_pages >= 1`), so categories with failed checks still scored 100. Fixed with strict `bool()` coercion in `visibility.analyse_aeo._check`, `visibility.analyse_geo._check`, and `seo_engine._rubric_check`. Verified: `geo_business_consistency=0` (3 fails), `geo_external_citations=0` (3 fails), `aeo_entity_clarity=30` (2 fails weight 70/100) — scores now truthfully reflect check outcomes.
- **BUG 2 Gemini probe unavailable**: `gemini-3-flash` model id was invalid on the emergent proxy. Switched to `gemini-2.5-flash` (verified working: 591-char real response). `ai_visibility_score_from_probes()` and the scoring-checks block now exclude probes with an `error` field from the denominator so an engine outage does not count as "not mentioned"; excluded probes render an honest "engine unavailable" check row with weight 0.
- Testing: fresh sweetgreen scan end-to-end + Phase 1-7 regression all HTTP 200 + isolation HTTP 404.

## 2026-09-27 · Phase 8 — AEO / GEO / AI Visibility / Competitors

- **AEO**: `analyse_aeo()` deterministic rubrics for 6 categories (Answer Readiness / Entity Clarity / Structured Data / Authority / Question Coverage / Citation Readiness) fed by real crawl data (FAQ presence, question-format headings, NAP consistency, JSON-LD types).
- **AI Question Discovery**: LLM generates 12 realistic customer questions grounded in business category+services+city; `assess_question_coverage()` deterministically matches question keywords vs crawled titles/H1/H2/H3 → Strong / Partial / Missing + evidence URL + match_ratio; `/aeo/generate-answer` drafts answers → `aeo_fix` Approval.
- **GEO / AI Readiness**: `collect_external_signals()` reuses Phase 5 Nominatim/Wikipedia/Wikidata as real external-citation evidence; `analyse_geo()` computes 6 rubrics (Entity Strength / Authority / Topical Coverage / External Citations / Business Consistency / AI Answer Readiness).
- **AI Visibility Probes**: `run_visibility_probes()` fires real Emergent LLM calls to GPT (OpenAI) + Gemini 3 Flash for top questions; records business_mentioned + competitors_mentioned + response_text. `POST /visibility/test` + `GET /visibility/history`. Disclaimer "AI VISIBILITY TEST — directional snapshot, not a permanent ranking." stamped on every response.
- **Competitor analysis**: `/competitors` CRUD + `/suggest` (AI) + `/analyse` (real fetch each competitor site + Wiki/OSM lookups → side-by-side table + AI narrative labelled AI_ANALYSIS).
- **Digital Visibility composite**: `compute_digital_visibility()` documented weighted composite (weights: technical_seo=10, on_page=10, content=10, local=10, aeo_overall=15, geo_overall=15, ai_visibility=12, others=5–8).
- **Scan pipeline**: extended to 11 stages (Discovering → Crawling → Technical → PageSpeed → Content → Structured data → **AEO** → **GEO** → **Competitors** → **AI Visibility** → Recommendations).

- Testing: iteration_14 → 30/30 Phase 8 backend + Phase 1-7 regression + sweetgreen phantom-free. iteration_15 → 100% frontend E2E (all 22 score cards, Questions/Visibility/Competitors panels working, AEO answer dialog, competitor suggest + analyse verified).

## Prioritized Backlog (post Phase 8)
**P1**: Register `GOOGLE_OAUTH_CLIENT_ID` + `GOOGLE_OAUTH_CLIENT_SECRET` + Google API key for PSI.
**P1**: Real CMS write-back (WordPress / Webflow / Shopify) for seo_fix + aeo_fix Approvals.
**P1**: Real Meta Onboarding wizard for WhatsApp.
**P2**: Split `server.py` (~2540 lines) + `seo_engine.py` (~1300 lines) + `visibility.py` (~875 lines) into APIRouter modules.
**P2**: Add explicit `seo-rubric-dialog` data-testid on score dialogs for tighter test contracts.
**P2**: CI smoke test (yarn build + basic /seo mount) to catch missing-component errors.
**P1**: add `GOOGLE_OAUTH_CLIENT_ID` + `GOOGLE_OAUTH_CLIENT_SECRET` to unlock live GSC + GA4 data.
**P1**: add a Google API key for PSI so PageSpeed panel works reliably from datacenter IPs.
**P1**: Phase 8 — AI Visibility (AEO / GEO / AI-search) scoring on top of the existing scan pipeline.
**P1**: real CMS write-back (WordPress / Webflow / Shopify) so approved SEO fixes auto-apply.
**P1**: real Meta Onboarding wizard for WhatsApp.
**P2**: split `server.py` (~2377 lines) + `seo_engine.py` (~1218 lines) into APIRouter modules.
**P2**: WhatsApp Voice-note support (Whisper transcription).
**P2**: business-hours auto-rules for WhatsApp.
**P2**: expose per-source evidence list per field in Company Profile UI.

## Problem Statement
Real, honest, multi-source business discovery. Never invent URLs. Confidence per field with reasons. Handle rate-limits honestly (429 ≠ HIGH-confidence). Cache results.

## What's Implemented (2026-09-25 · Phase 5 hardened)

### FEATURE 1 — Multi-source Real Discovery (rewritten)
`backend/search.py` — four real, free, no-API-key sources:
1. **OpenStreetMap Nominatim** (`nominatim_search`) — proper UA required; returns real business POIs with `website`, `phone`, `address`, opening_hours, social contact tags, category.
2. **Wikipedia + Wikidata** (`wikipedia_lookup` + `wikidata_entity`) — for known brands. Extracts P856 (official website), P2003/P2013/P2002/P4264 (IG/FB/Twitter/LinkedIn handles), P154 (logo).
3. **Direct social handle probing** (`probe_social_handle` + `generate_slugs`) — HTTP-verifies candidate slugs against `instagram.com/{slug}`, `facebook.com/{slug}`, `linkedin.com/company/{slug}`. Handles 429 honestly (state=`rate_limited` → MEDIUM confidence only if slug strongly matches name).
4. **Hardened web search** (`web_search`) — DDG HTML with cookie-primed shared client + Bing (redirect unwrap) fallback. UA-rotated per call. 202/429 → empty list (honest).

**In-process TTL cache** (`_cache_get/_cache_set`, 15-min) — every network call gets cached to avoid rate-limit trip during UI flow.

### `backend/discovery.py` — aggregation pipeline
1. All 4 sources run in parallel per request (`asyncio.gather`).
2. Fetches top web-candidate pages to extract socials/phone/address/GBP from HTML.
3. Direct-probes candidate handle slugs for any missing social platform.
4. Cross-source agreement boost: any field value confirmed by ≥ 2 independent sources is promoted to HIGH with reason `Confirmed across N sources (...)`.
5. Returns `{status, sources_used, candidates, primary_index, fields}`. `status='not_found'` **only** if every field is empty across every source (verified: gibberish → status=ok but empty fields, or not_found).

### Verified via curl (this environment, live)
- **Peet's Coffee, Berkeley** → 8 HIGH-confidence fields from wiki+wikidata:
  - website `http://www.peets.com` · IG `peetscoffee` · FB `peets` · LI `peetscoffee` · phone `800-999-2132` · address `1400 Park Ave, Emeryville, CA` · description · logo (Wikimedia).
  - Reachability spot-check: 200 for all URLs (peets.com, IG, FB, LI).
- **Sweetgreen** → real Wikidata `sweetgreen.com` + IG/Twitter handles; multiple Nominatim NYC locations with phone+address.
- **Blue Bottle Coffee, Oakland** → cached results from earlier session; DDG/Bing fallback layer functional.
- **jibberishcompanyxyz9876abcdef** → `status=not_found`, `sources_used=[]`, `candidates=0`. No fabricated data.
- Instagram returned 429 in probes — surfaced honestly as `rate_limited` state with MEDIUM confidence only if slug≥0.8 name-match, else dropped (never inflated to HIGH).

### FEATURE 2-4 unchanged from prior Phase 5 iteration
- Per-field confirmation UI, edit dialog with URL verification, refine dialog with feedback.
- Company Profile page with tri-state Discovered/Confirmed/Connected.
- Rediscover returns proposed changes, requires per-field accept.
- Profile Completeness with Fix-with-AI → Approvals inbox.

## Files touched (final)
- `backend/search.py` — full rewrite (4 sources + cache + UA rotation).
- `backend/discovery.py` — full rewrite (parallel aggregation, cross-source boost, honest empty).
- Frontend unchanged from prior iteration (confirmation UX, Company Profile page, etc.).

## 2026-09-26 · Honesty-contract hardening
- `discovery.py` Layer 4 handle probing now gated behind `primary_corroborated` (nominatim OR wikipedia OR wikidata). Speculative 429 / reachable_unverified probes are marked `speculative=True` and only surfaced when at least one primary source corroborates the business.
- New `any_real_field` check ignores speculative-only fields when deciding `status='not_found'`, and speculative-only field values are dropped from output for uncorroborated queries.
- pytest `/app/backend/tests/test_phase5.py` 23/23 PASS in iteration_10. Manual curl confirms jibberish → `status=not_found`, sources_used=[], all field.value=null; Starbucks Seattle → HIGH-confidence real URLs.

## Prioritized Backlog (post Phase 5 hardened)
**P1**: real GBP OAuth + IG Graph API to promote Confirmed → Connected.
**P1**: wire live email/SMS delivery for report scheduling.
**P2**: expose per-source evidence list per field in UI (show all sources that agreed) — small UI upgrade over the current single "reason" string.
**P2**: bulk rediscover across all owned businesses (nightly cron + delta highlights).
**Tech debt**: split `server.py` (~1913 lines) into APIRouter modules.
