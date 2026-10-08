# LocalLift AI

Multi-tenant AI marketing manager for local businesses: FastAPI + MongoDB + React.

- **Self-hosting / VPS:** see [`DEPLOYMENT.md`](DEPLOYMENT.md). All env vars are listed in [`.env.example`](.env.example).
- **LLM layer:** `backend/llm_client.py` (public `litellm`). Configure it with `LLM_API_KEY`, `LLM_BASE_URL`, `LLM_MODEL` and `LLM_MODEL_GEMINI`.

## Instagram / Meta webhook
- Callback URL: `https://<your-domain>/api/webhooks/instagram` (preview: `https://reputation-ai-8.preview.emergentagent.com/api/webhooks/instagram`)
- Verify token: value of `META_WEBHOOK_VERIFY_TOKEN` in `backend/.env`
- `META_APP_SECRET` (optional, `backend/.env`): when set, POST events must carry a valid `X-Hub-Signature-256` HMAC or get 403. When empty, events are accepted and logged unsigned.
- Events are logged to the backend log as `instagram_webhook_event {...}`.
