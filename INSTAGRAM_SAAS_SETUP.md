# Instagram — connect, comments and data deletion

Each business connects its own Instagram professional account with **Instagram Login** (Settings → Integrations → Instagram → Connect Instagram). Tokens are encrypted with `TOKEN_ENCRYPTION_KEY` and refreshed automatically when fewer than 7 days remain.

## What works once connected

- **Comments arrive live.** The webhook (`comments` field) stores each new comment and the AI sorts it (question, complaint, praise, spam, abuse…). **Sync now** (Reputation → Instagram Comments, or Settings → Integrations) pulls comments on the 12 most recent posts.
- **Replies** drafted with *Reply* go to the Approvals inbox; approving publishes the reply on Instagram (`POST /{comment-id}/replies`).
- **Hide / Delete** buttons act on Instagram (`POST /{comment-id}?hide=true`, `DELETE /{comment-id}`). Delete asks for a second click.
- **Automatic moderation is off by default.** Tick *Apply the rules below automatically to new Instagram comments* to let the per-class rules act on new comments. Automatic rules only ever **hide** on Instagram (never delete), so a wrong call can be undone.
- Comments marked *sample* are seeded demo data and never touch Instagram.

Not included: Instagram DMs, publishing posts.

## Meta dashboard

Instagram API → API setup with Instagram login → Business login settings:

| Field | Value |
|---|---|
| OAuth redirect URI | `https://reputation.raybotixdigital.online/api/instagram/oauth/callback` |
| Deauthorize callback URL | `https://reputation.raybotixdigital.online/api/instagram/deauthorize` |
| Data deletion request URL | `https://reputation.raybotixdigital.online/api/instagram/data-deletion` |

Webhooks: callback `https://reputation.raybotixdigital.online/api/webhooks/instagram`, verify token = `META_WEBHOOK_VERIFY_TOKEN`, subscribe to **comments**.

Permissions: `instagram_business_basic`, `instagram_business_manage_comments` (and `instagram_business_manage_messages` is requested for future DMs). Accounts you don't own need Advanced Access through Meta App Review. The public pages Meta asks for are built in: `/privacy`, `/terms`, `/data-deletion`.

## Backend environment

```
INSTAGRAM_APP_ID=<Instagram app ID>
INSTAGRAM_APP_SECRET=<Instagram app secret>
INSTAGRAM_REDIRECT_URI=https://reputation.raybotixdigital.online/api/instagram/oauth/callback
TOKEN_ENCRYPTION_KEY=<Fernet key>
APP_URL=https://reputation.raybotixdigital.online
META_WEBHOOK_VERIFY_TOKEN=<any random string, also entered in Meta>
META_APP_SECRET=<app secret used to sign webhooks>
```

Generate the Fernet key once with `python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'` and back it up — losing or changing it makes stored tokens unreadable.

## Security notes

- Webhook POSTs must carry a valid `X-Hub-Signature-256`; without `META_APP_SECRET` the endpoint answers 503 rather than accept unsigned data.
- Deauthorize and data-deletion callbacks verify Meta's `signed_request` with `INSTAGRAM_APP_SECRET`. Data deletion removes the account, its tokens, stored comments and webhook events, and returns a confirmation code.
- OAuth `state` is random, single-use and expires after 10 minutes. One Instagram account can't be attached to two tenants.
- Change the demo account passwords (or don't seed them) before inviting real customers.
