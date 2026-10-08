# LocalLift AI

## Instagram / Meta webhook
- Callback URL: `https://reputation-ai-8.preview.emergentagent.com/api/webhooks/instagram`
- Verify token: value of `META_WEBHOOK_VERIFY_TOKEN` in `backend/.env`
- `META_APP_SECRET` (optional, `backend/.env`): when set, POST events must carry a valid `X-Hub-Signature-256` HMAC or get 403. When empty, events are accepted and logged unsigned.
- Events are logged to the backend log as `instagram_webhook_event {...}`.
