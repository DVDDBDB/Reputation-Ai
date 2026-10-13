# Reputation AI — Ubuntu 24.04 VPS Deployment Guide

Stack: FastAPI (Python 3.12, uvicorn) + MongoDB 7 + React (CRA/craco, Node 20) behind nginx.
The backend uses only public PyPI packages. LLM calls go through `backend/llm_client.py`, which is built on `litellm`.

```
Browser ──HTTPS──> nginx :443 ──/api/*──> uvicorn 127.0.0.1:8001 ──> MongoDB 127.0.0.1:27017
                              └─/*──────> /var/www/locallift (static React build)
```

---

## 1. System packages

```bash
sudo apt update && sudo apt -y upgrade
sudo apt -y install python3.12 python3.12-venv python3-pip build-essential \
     libxml2-dev libxslt1-dev nginx git unzip curl gnupg ufw
```

## 2. MongoDB 7 (official repo)

```bash
curl -fsSL https://www.mongodb.org/static/pgp/server-7.0.asc | sudo gpg --dearmor -o /usr/share/keyrings/mongodb-server-7.0.gpg
echo "deb [ signed-by=/usr/share/keyrings/mongodb-server-7.0.gpg ] https://repo.mongodb.org/apt/ubuntu jammy/mongodb-org/7.0 multiverse" \
  | sudo tee /etc/apt/sources.list.d/mongodb-org-7.0.list
sudo apt update && sudo apt -y install mongodb-org
sudo systemctl enable --now mongod
mongosh --eval 'db.runCommand({ping:1})'
```
MongoDB listens on 127.0.0.1 only by default. Keep it that way. If you use MongoDB Atlas instead, set `MONGO_URL` to the Atlas SRV string.

## 3. Get the code

```bash
sudo mkdir -p /opt/locallift && sudo chown $USER /opt/locallift
cd /opt/locallift
unzip ~/locallift-ai-vps.zip -d .        # or git clone
```

## 4. Backend

```bash
cd /opt/locallift/backend
python3.12 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt          # public PyPI only (litellm==1.80.0, no emergentintegrations)
cp ../.env.example .env                  # then edit: keep only the BACKEND block
nano .env
```

Smoke test:
```bash
python -c "import server; print('ok')"
uvicorn server:app --host 127.0.0.1 --port 8001     # Ctrl+C after "Application startup complete"
```
On first start the app seeds demo tenants and accounts if the DB is empty. Remove or change these before going public. See `seed.py`.

### systemd unit: `/etc/systemd/system/locallift-backend.service`
```ini
[Unit]
Description=LocalLift AI backend
After=network.target mongod.service

[Service]
User=www-data
WorkingDirectory=/opt/locallift/backend
EnvironmentFile=/opt/locallift/backend/.env
ExecStart=/opt/locallift/backend/.venv/bin/uvicorn server:app --host 127.0.0.1 --port 8001 --workers 1
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```
```bash
sudo chown -R www-data:www-data /opt/locallift/backend
sudo systemctl daemon-reload && sudo systemctl enable --now locallift-backend
journalctl -u locallift-backend -f
```
Use `--workers 1`. The background monitoring loop runs inside the app process, so more workers would duplicate it.

Supervisor alternative (`/etc/supervisor/conf.d/locallift.conf`):
```ini
[program:locallift-backend]
directory=/opt/locallift/backend
command=/opt/locallift/backend/.venv/bin/uvicorn server:app --host 127.0.0.1 --port 8001 --workers 1
user=www-data
autostart=true
autorestart=true
stdout_logfile=/var/log/locallift-backend.out.log
stderr_logfile=/var/log/locallift-backend.err.log
```
`db.py` loads `backend/.env` itself, so no `environment=` line is needed.

## 5. Frontend (Node 20 + yarn)

```bash
curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash -
sudo apt -y install nodejs
sudo corepack enable                     # provides yarn
cd /opt/locallift/frontend
echo "REACT_APP_BACKEND_URL=https://your-domain.com" > .env
yarn install --frozen-lockfile
CI=false GENERATE_SOURCEMAP=false yarn build
sudo mkdir -p /var/www/locallift && sudo cp -r build/* /var/www/locallift/
```
Notes:
- `REACT_APP_BACKEND_URL` is compiled into the bundle. Rebuild after changing it.
- `package.json` lists two dev-only preview helpers (`@emergentbase/overlay` and `@emergentbase/visual-edits`) as public tarball URLs. They only load in the dev server and do nothing in a production build.
- `public/index.html` loads an analytics/preview script from `assets.emergent.sh`. You can remove those `<script>` tags before building.

## 6. nginx: `/etc/nginx/sites-available/locallift`

```nginx
server {
    listen 80;
    server_name your-domain.com;

    client_max_body_size 20m;

    location /api/ {
        proxy_pass http://127.0.0.1:8001;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 300s;          # SEO crawls / AI calls can take a while
    }

    location / {
        root /var/www/locallift;
        try_files $uri /index.html;       # SPA routing
    }
}
```
```bash
sudo ln -s /etc/nginx/sites-available/locallift /etc/nginx/sites-enabled/
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx
```

## 7. HTTPS + firewall

```bash
sudo apt -y install certbot python3-certbot-nginx
sudo certbot --nginx -d your-domain.com      # auto-renews via systemd timer
sudo ufw allow OpenSSH
sudo ufw allow 'Nginx Full'
sudo ufw enable                              # 8001 and 27017 stay closed to the internet
```
Meta webhooks require a valid public HTTPS certificate.

---

## 8. Environment variables (complete list, audited from the code)

### Backend (`backend/.env`)

| Variable | Required | Read in | Purpose / default |
|---|---|---|---|
| `MONGO_URL` | **yes** | `db.py` | MongoDB connection string |
| `DB_NAME` | **yes** | `db.py` | Database name |
| `JWT_SECRET` | **yes** | `auth.py` | Session JWT signing secret |
| `LLM_API_KEY` | **yes** | `llm_client.py` | LLM key. Precedence: `LLM_API_KEY` > `EMERGENT_LLM_KEY` |
| `LLM_BASE_URL` | no | `llm_client.py` | OpenAI-compatible gateway base URL. Unset means native provider APIs |
| `LLM_MODEL` | no | `llm_client.py` | Main model (litellm id). Precedence: `LLM_MODEL` > `AI_MODEL_NAME` > `gpt-5.4` |
| `LLM_MODEL_GEMINI` | no | `llm_client.py` | Second AI-visibility engine. Default `gemini/gemini-2.5-flash` |
| `LLM_GEMINI_API_KEY` | no | `llm_client.py` | Google AI Studio key for `gemini/*` (native mode). Falls back to the LLM key |
| `WHATSAPP_ENC_SECRET` | recommended | `whatsapp.py` (also used by `google_svc.py`) | Fernet seed for stored WhatsApp/Google tokens. Precedence: this > `EMERGENT_LLM_KEY` > `LLM_API_KEY`. **Never change it after tokens are stored** |
| `META_WEBHOOK_VERIFY_TOKEN` | for Instagram webhook | `server.py` | Verify token for `GET /api/webhooks/instagram`. Unset means every verification gets 403 |
| `META_APP_SECRET` | **yes** for webhooks | `server.py` | Verifies `X-Hub-Signature-256` on `POST /api/webhooks/instagram`, and on WhatsApp webhooks for businesses that haven't entered their own app secret. Without it (and without a per-business secret) webhook POSTs are refused with 503 |
| `GOOGLE_OAUTH_CLIENT_ID` | no | `google_svc.py` | Google Search Console / GA4 OAuth |
| `GOOGLE_OAUTH_CLIENT_SECRET` | no | `google_svc.py` | Google Search Console / GA4 OAuth |
| `GOOGLE_PLACES_API_KEY` | **strongly recommended** | `presence_providers.py` | Google Places API (New). Detects the Google Business Profile, phone, address, website and category, and powers the GBP analysis (rating, reviews, hours, photos). `GOOGLE_MAPS_API_KEY` is accepted as an alias. See `PRESENCE_DETECTION_SETUP.md` |
| `SERPER_API_KEY` | **strongly recommended** | `presence_providers.py` | serper.dev Google search — finds Instagram / Facebook / LinkedIn handles and the website. Also a Maps fallback when no Places key is set |
| `SERPAPI_API_KEY` | no | `presence_providers.py` | Alternative to Serper (used only if `SERPER_API_KEY` is unset) |
| `BRAVE_SEARCH_API_KEY` | no | `presence_providers.py` | Alternative to Serper/SerpAPI |
| `DISCOVERY_COUNTRY` | no | `presence_providers.py` | ISO-2 country bias for search + phone formatting, e.g. `IN` |
| `TOKEN_ENCRYPTION_KEY` | for Instagram OAuth | `instagram_oauth.py`, `instagram_comments.py`, `presence_analysis.py` | Fernet key for Instagram tokens; also lets the presence analysis read live Instagram metrics for connected accounts |
| `INSTAGRAM_APP_ID` | for Instagram OAuth | `instagram_oauth.py` | Instagram app ID (Instagram API → API setup with Instagram login) |
| `INSTAGRAM_APP_SECRET` | for Instagram OAuth | `instagram_oauth.py` | Instagram app secret. Also verifies Meta's deauthorize / data-deletion callbacks |
| `INSTAGRAM_REDIRECT_URI` | for Instagram OAuth | `instagram_oauth.py` | `https://your-domain.com/api/instagram/oauth/callback` (must be https) |
| `MONITORING_INTERVAL_SECONDS` | no | `monitoring.py` | Background monitoring loop interval. Default `1800` |
| `APP_URL` | **yes** for Instagram | `server.py`, `llm_client.py` | Public site origin, e.g. `https://your-domain.com`. Where the Instagram OAuth callback sends people back to (`/settings?tab=integrations`) and the base of the data-deletion status URL. Also sent as `X-App-ID` to `LLM_BASE_URL` gateways |
| `EMERGENT_LLM_KEY` | legacy | `llm_client.py`, `whatsapp.py` | Backwards-compat fallback only. Not needed on a VPS |
| `AI_MODEL_NAME` | legacy | `llm_client.py` | Fallback for `LLM_MODEL` |

Present in the preview `.env` but **not read by any code** (safe to omit): `AI_MODEL_PROVIDER`, `CORS_ORIGINS` (CORS uses `allow_origin_regex=".*"` with credentials), `TIGRIS_*`.

**WhatsApp:** each business enters its Meta Cloud API credentials (phone number ID, WABA ID, access token, **app secret**, verify token) in **Settings → Integrations → WhatsApp**. They are stored encrypted server-side with `WHATSAPP_ENC_SECRET`. Incoming messages must be signed: the webhook uses the business's app secret, or `META_APP_SECRET` if none was entered, and refuses unsigned or wrongly signed requests. **Upgrading an existing live WhatsApp connection:** add the app secret (or set `META_APP_SECRET`) before deploying, or incoming messages will be refused.

**PageSpeed Insights** is called keyless. No variable is needed.

### Frontend (`frontend/.env`, build time)

| Variable | Required | Purpose |
|---|---|---|
| `REACT_APP_BACKEND_URL` | **yes** | Public origin, e.g. `https://your-domain.com`. The frontend calls `${REACT_APP_BACKEND_URL}/api/...` |
| `REACT_APP_CONTACT_EMAIL` | recommended | Contact address shown on the public website, pricing buttons and legal pages. Default `hello@raybotixdigital.online` |
| `REACT_APP_HIDE_DEMO_LOGIN` | no | Set to `1` to hide the "Try the demo account" button on the sign-in page (do this if the demo accounts don't exist on the server) |

`WDS_SOCKET_PORT` and `ENABLE_HEALTH_CHECK` in the preview `.env` only affect the dev server.

### LLM configuration examples

| Setup | `.env` |
|---|---|
| OpenAI direct | `LLM_API_KEY=sk-...` (leave `LLM_BASE_URL` empty), `LLM_MODEL=gpt-5.4` (or any model your account has, e.g. `gpt-4o`) |
| OpenAI + Gemini native | add `LLM_GEMINI_API_KEY=AIza...` |
| OpenRouter | `LLM_BASE_URL=https://openrouter.ai/api/v1`, `LLM_API_KEY=sk-or-...`, `LLM_MODEL=openai/gpt-4o`, `LLM_MODEL_GEMINI=google/gemini-2.5-flash` |
| Emergent universal key (preview) | `LLM_API_KEY=<EMERGENT_UNIVERSAL_KEY>`, `LLM_BASE_URL=https://integrations.emergentagent.com/llm` |

With `LLM_BASE_URL` set, model ids go to the gateway as-is (only a leading `openai/` is stripped). The AI Manager needs a model that supports OpenAI-style tool calling.

---

## 9. Meta App Dashboard: webhook URLs

| Product | Callback URL | Verify token |
|---|---|---|
| Instagram (subscribe to the `comments` field) | `https://your-domain.com/api/webhooks/instagram` | value of `META_WEBHOOK_VERIFY_TOKEN` |
| WhatsApp (per business) | `https://your-domain.com/api/webhooks/whatsapp/{business_id}` | the verify token entered for that business in Settings → WhatsApp |

Quick checks:
```bash
curl "https://your-domain.com/api/webhooks/instagram?hub.mode=subscribe&hub.verify_token=$META_WEBHOOK_VERIFY_TOKEN&hub.challenge=123"   # -> 123
curl -X POST https://your-domain.com/api/webhooks/instagram -H 'Content-Type: application/json' -d '{"object":"instagram","entry":[]}'  # -> {"status":"received"}
journalctl -u locallift-backend | grep instagram_webhook_event
```

Instagram login settings (Instagram API → API setup with Instagram login → Business login settings):

| Field | Value |
|---|---|
| OAuth redirect URI | `https://your-domain.com/api/instagram/oauth/callback` |
| Deauthorize callback URL | `https://your-domain.com/api/instagram/deauthorize` |
| Data deletion request URL | `https://your-domain.com/api/instagram/data-deletion` |

App settings → Basic: Privacy policy URL `https://your-domain.com/privacy`, Terms of service URL `https://your-domain.com/terms`, User data deletion → instructions URL `https://your-domain.com/data-deletion` (or the callback above).

## 10. Google OAuth (GSC / GA4)
In Google Cloud Console:
1. Enable **Google Search Console API**, **Google Analytics Admin API** and **Google Analytics Data API**.
2. Create an OAuth client (type *Web application*). Authorized JavaScript origin: `https://your-domain.com`. Authorized redirect URI: **`https://your-domain.com/seo`** (Google sends people back to the SEO page, which finishes the connection).
3. OAuth consent screen: add the scopes `webmasters.readonly` and `analytics.readonly`, the privacy policy `https://your-domain.com/privacy` and the home page `https://your-domain.com`. Until Google verifies the app, only test users you add can connect.
4. Put the client ID and secret in `backend/.env` as `GOOGLE_OAUTH_CLIENT_ID` / `GOOGLE_OAUTH_CLIENT_SECRET` and restart.

Each connection stores an encrypted refresh token, so access renews itself. The SEO page then shows the last 28 days of Search Console clicks, impressions and top searches, and GA4 sessions, visitors and traffic sources; pick the site/property from the dropdown if the account has several.

## 11. Known limitation: "Sign in with Google" (user login)
The login page's Google button uses Emergent-managed auth (`auth.py` calls `demobackend.emergentagent.com`). On a standalone VPS, use **email + password** login. It is fully self-contained (bcrypt + JWT in Mongo sessions). Hide or replace the Google button if you don't want that dependency.

## 12. Updating
```bash
cd /opt/locallift && git pull     # or unzip a new release
cd backend && source .venv/bin/activate && pip install -r requirements.txt && sudo systemctl restart locallift-backend
cd ../frontend && yarn install --frozen-lockfile && CI=false yarn build && sudo cp -r build/* /var/www/locallift/
```

## 13. Backups
```bash
mongodump --db "$DB_NAME" --out /var/backups/locallift-$(date +%F)
```
