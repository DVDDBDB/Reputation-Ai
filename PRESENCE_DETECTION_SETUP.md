# Presence detection + analysis — setup and deploy

## What the flow does now

1. **Input** — company name + city (both required) + optional short description.
2. **Detect** — `POST /api/discovery/search` finds the website, Google Business Profile, Instagram, Facebook, LinkedIn, phone, address, category and logo. Every field comes back with a confidence level (High match / Likely / Unsure), the evidence behind it and up to 3 alternatives.
3. **Approve** — the user approves, edits, re-searches or rejects each item. If Google returns several branches in the city, the user picks the right one first. **Only approved items are saved.**
4. **Analyse** — `POST /api/discovery/confirm` creates the business and starts a background job:
   Google Business Profile → website, Instagram, Facebook and LinkedIn (in parallel) → name/phone/address consistency → AI analysis → full business audit.
5. **Results** — the new **Presence Analysis** page (`/presence`) shows each platform's score, metrics and checks, the AI summary, priority actions, review insights and content ideas. It can be re-run at any time.

## How a handle is identified

Each candidate collects evidence points. The strongest signals come first:

| Signal | Example |
|---|---|
| Linked from the business's own website | footer link, JSON-LD `sameAs`, Google Maps embed |
| Google Places listing | GBP URL, phone, address, website, category |
| Google knowledge panel | via the search API |
| Platform search result | `"<name> <city>" site:instagram.com`, scored on handle/title similarity, city mention and description keywords |
| Public profile check | profile name matches; profile links back to the website |
| Agreement | the same value found by two or more independent sources |
| AI cross-check (only when it's still ambiguous) | the LLM may **only pick from the candidates found** or reject them all. It can never add a URL |

Penalties apply for a weak name match, personal LinkedIn profiles, a website that doesn't load, or a website title that doesn't mention the business.
Score thresholds: ≥75 is High match, ≥45 is Likely, ≥25 is Unsure. Anything below 25 isn't shown.

## API keys (backend `.env`)

Without these keys, detection falls back to free DuckDuckGo/Bing scraping, which is usually blocked from a VPS. That is the main reason handles weren't being found before.

```
GOOGLE_PLACES_API_KEY=<Google Cloud API key with "Places API (New)" enabled>
SERPER_API_KEY=<serper.dev key>
DISCOVERY_COUNTRY=IN
```

- **Google Places**: in Google Cloud Console, enable **Places API (New)** (not the legacy "Places API"). Create an API key, restrict it to Places API (New), and add your VPS IP as an application restriction. Each detection uses 1 Text Search call. Each analysis uses 1 Place Details call, which includes reviews, hours and photos. Google bills these per request beyond its free monthly allowance.
- **Serper**: sign up at serper.dev. Each detection runs about 4–8 searches. `SERPAPI_API_KEY` or `BRAVE_SEARCH_API_KEY` work as alternatives.
- **LLM**: the existing `LLM_API_KEY` is used for the AI cross-check (only when ambiguous) and for the AI analysis (one call per run). Without it, a rules-based analysis is shown and labelled as such.
- **Instagram**: when a business has connected Instagram (existing OAuth, needs `TOKEN_ENCRYPTION_KEY`), the analysis uses live Graph API data: followers, posts in the last 30 days, engagement rate, Reels share, bio link. Otherwise it uses public profile metadata, which Instagram often hides from servers. In that case the card says "Limited data" and the score is left out instead of guessed.

`GET /api/discovery/providers` shows which providers are configured. The onboarding and analysis pages display a warning banner while keys are missing.

## Deploy (same conservative process as before)

1. Back up `/var/www/reputation-ai/Reputation-Ai-main` and MongoDB.
2. Copy the changed files (list below) into a staging folder and diff them against live. Keep `backend/.env` and any VPS-only fixes.
3. Add the keys above to `backend/.env`. There are **no new Python packages**: `httpx`, `beautifulsoup4` and `lxml` are already in `requirements.txt`.
4. Rebuild the frontend with the project's Yarn workflow.
5. Restart only the `reputation-ai` service. On startup it adds two indexes on `presence_analyses` and marks any analysis left "running" by the restart as failed.
6. Check `/api/health`, then run one onboarding end to end with a real business.

Nginx: detection takes about 15–40 s. Your `proxy_read_timeout 300s` already covers it.

## Files

New: `backend/handles.py`, `backend/presence_providers.py`, `backend/presence_analysis.py`, `backend/tests/test_presence_discovery.py`, `frontend/src/pages/Presence.jsx`, `frontend/src/components/AnalysisProgress.jsx`, this file.

Changed: `backend/discovery.py` (rewritten, same public functions), `backend/server.py` (discovery endpoints, presence endpoints, startup hook), `backend/audit.py` (falls back to the approved fields on the business and uses the observed presence metrics), `backend/profile.py` (re-discovery passes the description), `backend/db.py` (indexes), `frontend/src/pages/Onboarding.jsx` (rewritten), `frontend/src/lib/api.js`, `frontend/src/App.js`, `frontend/src/components/Layout.jsx` (nav item), `frontend/src/pages/CompanyProfile.jsx` (button), `DEPLOYMENT.md` (env table).

## Bugs fixed along the way

- `/api/onboarding/discover` dropped the city (its payload had no `city` field).
- "Confirm & start analysis" didn't start any analysis.
- The audit read `business_profiles`, which the discovery confirm path never wrote, so it analysed an empty profile.
- Confirming a new business while other businesses existed left the old one selected.

## Tests

```
cd backend
pip install mongomock-motor   # test-only
python -m pytest tests/test_presence_discovery.py -n 0 -q
```

The suite has 17 offline tests (no network, in-memory DB). It covers URL normalisers, phone matching, the detection pipeline (correct handles, wrong-city rejection, branch choice, not-found), the AI cross-check that can't invent URLs, each platform analyser, the full job, and the API flow register → detect → approve → analyse, including tenant isolation.
