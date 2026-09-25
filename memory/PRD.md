# LocalLift AI — PRD (Phase 4 · shipped)

## Problem Statement (Phase 4)
Ship P0 comment-moderation partial-merge fix, plus three P1 pillars: Continuous AI Monitoring (background + sync + alerts), AI Reporting Upgrade (daily/weekly/monthly + PDF/CSV + Ask AI + scheduling), and a route-gated Super Admin Console with per-tenant Feature Flags (server 403 + UI hide) and strict metadata-only privacy.

## What's Implemented (2026-09-25 · Phase 4 shipped)

### P0 Hardening — Comment Moderation PUT
Deep-merges partial updates. Three payload shapes: full rules dict, per-class partial, single-class shortcut (`classification/reply/moderation`); legacy `reply_mode/moderation_action` aliases supported. Field names aligned with GET response.

### Continuous AI Monitoring
- `backend/monitoring.py` — `build_snapshot`, `detect_changes`, `explain_change` (LLM + fallback), `run_monitoring`, `list_alerts` (with read-time backfill of legacy alerts), `mark_alert_read`, `start_background_monitoring` (30-min loop).
- **Demo drift** (`_apply_demo_drift`) mutates KPIs on every sync for `plan="demo"` tenants — rating dip -0.03…-0.12, visibility -2…-6, new 1-2★ review + complaint (75% chance), IG comment sentiment flip (40%). First-ever sync captures baseline BEFORE drift so click-once already surfaces alerts.
- **`_ACTION_MAP`** routes each alert kind to a target module + label + `can_ai_fix`:
  - `rating_drop` → **AI can fix** · Reputation · "Draft replies with AI"
  - `rating_up` → **Needs you** · Reputation · "Review new 5★ reviews"
  - `new_reviews` → **AI can fix** · Approvals · "Review AI drafts"
  - `visibility_drop` → **AI can fix** · Audit · "Run AI audit fix"
  - `engagement_negative` → **AI can fix** · Reputation · "Moderate with AI"
  - `complaints_up` → **AI can fix** · Approvals · "Open Approvals inbox"
- Endpoints: `POST /businesses/{id}/monitoring/run`, `GET /businesses/{id}/alerts`, `POST /alerts/{aid}/read`.
- New models: `Alert` (now with `can_ai_fix`, `action_target`, `action_label`), `MonitoringSnapshot`.

### Frontend Alerts feed (Home.jsx)
- Alerts feed with per-card severity chip · "AI can fix" (emerald) OR "Needs you" (amber) badge · title · what_changed · why · actions list · **PRIMARY action button** deep-linking to the right module (Reputation / Approvals / Audit / Reports / AI Manager) · "Mark as read" secondary.
- **Client-side KIND_FALLBACK** mirrors backend `_ACTION_MAP` so every alert card renders a working action button even if the server payload is incomplete (defence-in-depth for legacy docs).
- Unread counter derived from `alerts.filter(a => !a.read).length` — no race.
- Sync now button + 30-min background loop.

### AI Reporting Upgrade
- `backend/reporting.py` — daily/weekly/monthly reports, ReportLab PDF, CSV, `ask_about_report`, honest-labelled scheduling.
- Endpoints: `GET/POST /businesses/{id}/reports/period`, `POST /businesses/{id}/reports/period/generate`, `GET /businesses/{id}/reports/list`, `POST /reports/{rid}/ask`, `GET /reports/{rid}/pdf|csv`, `GET/PUT /businesses/{id}/report-schedules`.
- `api.js downloadReport` uses relative path (`/reports/{id}/{kind}`) so axios `baseURL=/api` doesn't double-prefix. Bearer/cookie auth carries through.

### Super Admin Console
- New role `super_admin`; idempotent seed at `admin@locallift.demo / Admin!2026`.
- Route `/admin` gated by `SuperAdminOnly`; ProtectedShell redirects super_admin away from tenant UI.
- `backend/admin.py` — `require_super_admin`, `flags_enforce`, `platform_overview`, `list_tenants`, `list_users`, `global_audit_log` (sanitises 9 sensitive keys), `ai_usage_logs` (metadata-only).
- Endpoints: `GET /admin/overview|tenants|users|audit-log|ai-usage|modules`, `PUT /admin/tenants/{tid}/flags`, `GET /features`.
- 8 toggleable modules (reputation, comments, audit, reports, ai_manager, approvals, monitoring, integrations) enforced via 403 on gated endpoints + `visibleNav` sidebar hide.
- Privacy: raw text never leaves tenant boundary — admin console shows counts + labels only.

### Cleanup on startup
- Deletes any `TEST_*` business + child docs across 20 collections.
- Cascade-deletes empty `TestTenant-*` tenants + their sessions/audit_logs/feature_flags/etc.
- Runs before background monitoring starts.

## Backend
- New files: `monitoring.py`, `reporting.py`, `admin.py`.
- `db.py`: `Alert` (with can_ai_fix/action_target/action_label), `MonitoringSnapshot`, `PeriodReport`, `ReportSchedule`, `FeatureFlags` + indexes.
- `server.py`: Phase 4 routes appended; feature-flag guards on `list_reviews`, `list_ig_comments`, `audit_latest`, `list_approvals`, `ai_chat`; PUT comment-moderation deep-merge; startup hook seeds super admin + cleans test junk + starts monitoring.
- Deps: `reportlab==5.0.1`, `openpyxl==3.1.5`.

## Frontend
- New page `pages/AdminConsole.jsx`.
- `App.js`: `/admin` route + `SuperAdminOnly` + super_admin redirect.
- `Layout.jsx`: `visibleNav` filters by `featureFlags`.
- `store.jsx`: loads `/features` at bootstrap, exposes `featureFlags` + `isSuperAdmin`.
- `Home.jsx`: Alerts feed with enriched AlertCard (badge + primary action + dismiss) + KIND_FALLBACK.
- `Reports.jsx`: Daily/Weekly/Monthly tabs, PDF/CSV download (fixed URL), Ask-AI, schedule form.
- `api.js`: 20+ new methods; `downloadReport` uses relative path.

## Testing
- `iteration_4.json` — 32/32 backend Phase 4 tests passing.
- `iteration_5.json` — Frontend E2E: PDF/CSV downloads, alerts feed 5-6 cards on sync, KPI correct, 2 real businesses only.
- `iteration_6.json` — flagged legacy-alert action-button gap.
- `iteration_7.json` — 100% pass. Every alert card renders badge + primary action button, deep-linking works, dismiss decrement precise, admin + regression clean.

## Prioritized Backlog (post Phase 4)
**P1**: real GBP OAuth; real IG Graph API; email/SMS provider (Resend/SendGrid/Twilio) for report scheduling delivery.
**P2**: Streaming AI Manager; role/staff enforcement; Slack/Discord alert delivery; multi-language reports; "Simulate 1 week ahead" preset for demo mode.
**Tech debt**: split `server.py` (~1620 lines) into APIRouter modules.

## Environment
- `EMERGENT_LLM_KEY` in `/app/backend/.env`. `AI_MODEL_PROVIDER=openai`, `AI_MODEL_NAME=gpt-5.4`.
- `MONITORING_INTERVAL_SECONDS=1800` (override in env if desired).
- Frontend axios uses relative `/api` baseURL.
