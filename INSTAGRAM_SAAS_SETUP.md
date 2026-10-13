# Instagram multi-client OAuth — implementation preview

This patch adds Instagram Login OAuth, CSRF state, tenant-scoped encrypted tokens, dashboard connect/disconnect, and verified webhook inbox storage. It does NOT replace demo comment moderation, send Instagram DMs, implement a token refresh scheduler, or guarantee Meta production approval. Do not present those features as live.

## Meta dashboard

Under **Instagram API → API setup with Instagram login → Set up Instagram business login**, set this exact redirect URL:

`https://reputation.raybotixdigital.online/api/instagram/oauth/callback`

The existing Meta webhook callback remains:

`https://reputation.raybotixdigital.online/api/webhooks/instagram`

Request the Instagram Business Login scopes required for your use case. External customers require Meta review/advanced access/publication, subject to Meta's requirements.

## Backend environment

Add these to existing `backend/.env` on VPS **without changing** existing `JWT_SECRET`, `MONGO_URL`, `DB_NAME`, `META_WEBHOOK_VERIFY_TOKEN`, or `META_APP_SECRET`:

```
INSTAGRAM_APP_ID=<Instagram app ID from Instagram API setup>
INSTAGRAM_APP_SECRET=<Instagram app secret from Instagram API setup>
INSTAGRAM_REDIRECT_URI=https://reputation.raybotixdigital.online/api/instagram/oauth/callback
TOKEN_ENCRYPTION_KEY=<a Fernet key, generated below>
```

Generate the Fernet key using `backend/venv/bin/python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'`. Never commit the key. Keep it backed up securely; losing it makes existing encrypted access tokens unreadable. Never regenerate on each deployment.

## Deploy conservatively

1. Backup current `/var/www/reputation-ai/Reputation-Ai-main` and MongoDB first.
2. Deploy to a staging folder on VPS; compare patches before replacing live files. Preserve `backend/.env`, any VPS-specific fixes, and demo accounts.
3. Review `backend/server.py` startup carefully: this ZIP turns **off** demo seeding and test cleanup by design.
4. Activate existing Python venv and install verified dependencies; syntax-check files and review Nginx routing.
5. Configure `.env` securely. Build frontend using the project's Yarn workflow.
6. Restart only `reputation-ai` systemd service. Verify `/api/health`, login, and callback GET behavior.
7. Test OAuth in a staging/sandbox Meta app before connecting real customer accounts.
8. Existing Instagram demo comment functions remain demo. **Do not turn on automated moderation or outbound messaging until implemented and reviewed.**

## Limitations and security

- Webhook signatures are required whenever a POST arrives. Without `META_APP_SECRET`, POST replies 503 instead of accepting unsigned data.
- Events are stored in `instagram_webhook_events` as unprocessed; no automatic reply is sent.
- This preview supports token exchange and an expiry timestamp, but has no background refresh scheduler or actual Graph comment/DM API calls. Those need additional implementation and live Meta testing.
- OAuth callback responses are redirect-only; tokens never go in query parameters.
- Change any leaked demo passwords before inviting real customers.
