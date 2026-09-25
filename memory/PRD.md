# LocalLift AI — PRD (Phase 1 Foundation)

## Problem Statement (verbatim)

Phase 1 of "LocalLift AI" — a multi-tenant SaaS AI Marketing Manager for local businesses. Core loop: AI DETECTS → ANALYSES → RECOMMENDS → EXECUTES (with guardrails) → REPORTS. Users mostly ask AI, approve sensitive actions, review alerts, read simple reports. Must be end-to-end functional on realistic demo data.

## User Personas
- **Owner (primary)** — logs in, reads AI briefing, decides on the Approval Inbox, reviews weekly report.
- **Staff (future)** — role scaffolded; not fully wired in Phase 1.

## Architecture

- **Backend**: FastAPI (`/app/backend`). All routes under `/api`. OpenAPI at `/api/openapi.json`. MongoDB for persistence. LLM via `emergentintegrations` using `EMERGENT_LLM_KEY` (model configurable via `AI_MODEL_PROVIDER` + `AI_MODEL_NAME`, default openai/gpt-5.4).
- **Frontend**: React (CRA, `/app/frontend`) served at `/`. Uses relative `/api` baseURL to sidestep CF ingress cross-subdomain redirects.
- **Auth**: Both bcrypt+JWT session (Bearer token in localStorage OR httpOnly cookie) AND Emergent Google OAuth (session_id → backend exchanges via `demobackend.emergentagent.com/auth/v1/env/oauth/session-data`). Cookie flags: httpOnly, Secure, SameSite=None.
- **Tenancy**: `tenant_id` scoped on every read/write. Cross-tenant IDs return 404. Audit log records every meaningful action.
- **AI Tools**: 7 tool schemas (`read_reviews`, `get_kpis`, `get_complaint_patterns`, `generate_review_reply`, `reply_to_todays_reviews`, `answer_data_question`, `generate_weekly_report`) executed via `emergentintegrations` tool-calling loop.

## What's Implemented (2026-09-25)

- Multi-tenant base: Tenants → Businesses → Locations. Owner role. Tenant switcher + location switcher in top bar. Audit log for auth, AI actions, approvals.
- AI Memory (brand voice, tone, services, approved/prohibited claims, review response style) — editable via Settings.
- Seed data: **Bright Smile Dental** (3 locations, 42 reviews incl. 6 flagged legal/medical/injury/privacy/harassment cases, filled AI memory) + **Bistro 22 Artisanal Kitchen** (2 locations, 35 reviews). 10-week KPI history per tenant. Auto-created complaints for 1-2★ reviews.
- Home: daily AI briefing (headline, narrative, 3-5 highlights, 3+ recommendations w/ action buttons), 5 KPI cards, rating-trend chart.
- AI Manager: persistent command bar on every screen + dedicated chat page with tool-execution action cards (reply drafts, published replies, report generated).
- Reputation: reviews list with rating/sentiment/reply-status filters, AI analysis fields, "Approval required" badge on risk reviews, AI-drafted personalised replies using memory.
- Complaint management: auto-created from 1-2★ reviews with category/severity/urgency, pattern insight card.
- Approval Inbox: unified queue for review replies (and future actions), Approve / Edit / Reject, stale >7 days, prohibited-claim guard blocks publish for both `approve` and `edit` paths.
- Autonomy Settings: SUGGEST / APPROVAL / AUTOPILOT per action-type, enforced in the backend tool executor. Safety override (legal/medical/injury/privacy/harassment/negligence content) forces approval regardless of autonomy.
- Weekly Report: 5 sections (what_happened, why, needs_attention, what_improved, what_next), regenerable.
- Ask-Your-Data: grounded Q&A over the tenant's own KPI/reviews/complaints.
- Integrations panel: DemoGoogleConnector behind a clean interface. UI shows "Demo data — connect Google account". No fake OAuth buttons.

## Acceptance Verification (from testing agent iteration_1)
- 23/23 pytest backend tests pass. 100% of specified frontend testids present. Zero JS console errors. Tenant isolation verified across reviews / kpis / approvals / memory / autonomy.
- Prohibited-claim guard bypass fixed post-report and re-verified with HTTP 400.

## Prioritized Backlog

**P0 — done**: everything above.

**P1 (next phase)**
- Real Google Business Profile connector (OAuth + review sync).
- Streaming AI Manager responses (SSE).
- Complaint statuses fully wired to Approval Inbox actions.
- Role permissions enforced (staff vs. owner).
- Auto-briefing daily cron (currently generates on first view + explicit regenerate).

**P2**
- Sentiment/topic clustering with embedding-based grouping.
- WhatsApp connector, Facebook/Yelp connectors.
- Team assignment + notifications.
- Weekly report scheduled email.

## Environment
- `EMERGENT_LLM_KEY` in `/app/backend/.env` (universal key).
- `MONGO_URL`, `DB_NAME` from env.
- Frontend axios uses relative `/api` — same-origin, no CORS needed.
