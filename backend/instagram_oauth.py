"""Instagram Login OAuth, tenant-scoped connections, and webhook inbox.

External API operations must be validated with a real Meta app before production rollout.
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

import httpx
from cryptography.fernet import Fernet
from fastapi import HTTPException

from db import db, utcnow

AUTH_URL = 'https://www.instagram.com/oauth/authorize'
TOKEN_URL = 'https://api.instagram.com/oauth/access_token'
GRAPH_URL = 'https://graph.instagram.com'
SCOPES = 'instagram_business_basic,instagram_business_manage_comments,instagram_business_manage_messages'


def settings():
    app_id = os.getenv('INSTAGRAM_APP_ID', '')
    app_secret = os.getenv('INSTAGRAM_APP_SECRET', '')
    redirect = os.getenv('INSTAGRAM_REDIRECT_URI', '')
    key = os.getenv('TOKEN_ENCRYPTION_KEY', '')
    if not all((app_id, app_secret, redirect, key)):
        raise HTTPException(503, 'instagram_oauth_not_configured')
    if not redirect.startswith('https://'):
        raise HTTPException(503, 'instagram_redirect_requires_https')
    try:
        crypto = Fernet(key.encode())
    except (ValueError, TypeError) as exc:
        raise HTTPException(503, 'invalid_token_encryption_key') from exc
    return app_id, app_secret, redirect, crypto


def safe_error(code):
    raise HTTPException(400, code)


async def authorization_url(tenant_id, business_id, user_id):
    app_id, _, redirect, _ = settings()
    state = secrets.token_urlsafe(32)
    await db.instagram_oauth_states.insert_one({
        'state_hash': hashlib.sha256(state.encode()).hexdigest(),
        'tenant_id': tenant_id, 'business_id': business_id, 'user_id': user_id,
        'created_at': utcnow(), 'expires_at': utcnow() + timedelta(minutes=10),
    })
    query = urlencode({'client_id': app_id, 'redirect_uri': redirect, 'response_type': 'code',
                       'scope': SCOPES, 'state': state, 'force_reauth': 'true'})
    return f'{AUTH_URL}?{query}'


async def oauth_callback(code, state):
    if not code or not state or len(code) > 4096 or len(state) > 256:
        safe_error('invalid_oauth_response')
    record = await db.instagram_oauth_states.find_one_and_delete(
        {'state_hash': hashlib.sha256(state.encode()).hexdigest()})
    expires = record.get('expires_at') if record else None
    if isinstance(expires, datetime) and expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)  # Mongo returns naive UTC
    if not record or not expires or expires < utcnow():
        safe_error('invalid_or_expired_oauth_state')
    app_id, app_secret, redirect, crypto = settings()
    async with httpx.AsyncClient(timeout=15) as client:
        try:
            response = await client.post(TOKEN_URL, data={
                'client_id': app_id, 'client_secret': app_secret, 'grant_type': 'authorization_code',
                'redirect_uri': redirect, 'code': code.removesuffix('#_')})
            response.raise_for_status()
            token_data = response.json()
            short_token = token_data['access_token']
            exchange = await client.get(f'{GRAPH_URL}/access_token', params={
                'grant_type': 'ig_exchange_token', 'client_secret': app_secret,
                'access_token': short_token})
            exchange.raise_for_status()
            long_data = exchange.json()
            access_token = long_data['access_token']
            # user_id is the professional account ID that webhooks use as entry.id;
            # id is app-scoped. Keep both so either can be matched later.
            profile = await client.get(f'{GRAPH_URL}/me', params={
                'fields': 'user_id,username,id', 'access_token': access_token})
            profile.raise_for_status()
            account = profile.json()
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            raise HTTPException(502, 'instagram_token_exchange_failed') from exc
    account_id = str(account.get('user_id') or account.get('id') or '')
    app_scoped_id = str(account.get('id') or '')
    if not account_id:
        safe_error('instagram_account_missing')
    # Rows saved before v2 used the app-scoped id as account_id; bring them in line
    # so the ownership check and the upsert below see the same account.
    if app_scoped_id and app_scoped_id != account_id:
        await db.instagram_accounts.update_many(
            {'account_id': app_scoped_id, 'app_scoped_id': {'$exists': False}},
            {'$set': {'account_id': account_id, 'app_scoped_id': app_scoped_id}})
        await db.ig_comments.update_many({'account_id': app_scoped_id},
                                         {'$set': {'account_id': account_id}})
    # Never assign one Instagram identity to another tenant, even during reconnection.
    owner = await db.instagram_accounts.find_one({'account_id': account_id, 'status': 'connected'})
    if owner and (owner['tenant_id'] != record['tenant_id'] or owner['business_id'] != record['business_id']):
        raise HTTPException(409, 'instagram_account_already_owned_by_another_tenant')
    now = utcnow()
    doc = {'tenant_id': record['tenant_id'], 'business_id': record['business_id'],
           'account_id': account_id, 'app_scoped_id': app_scoped_id,
           'username': account.get('username', ''),
           'token_ciphertext': crypto.encrypt(access_token.encode()).decode(),
           'status': 'connected', 'connected_at': now, 'updated_at': now,
           'expires_at': now + timedelta(seconds=int(long_data.get('expires_in', 5184000))),
           'scopes_requested': SCOPES.split(',')}
    await db.instagram_accounts.update_one(
        {'tenant_id': record['tenant_id'], 'business_id': record['business_id'], 'account_id': account_id},
        {'$set': doc}, upsert=True)
    await db.connections.update_one(
        {'tenant_id': record['tenant_id'], 'business_id': record['business_id'], 'provider': 'instagram'},
        {'$set': {'status': 'connected', 'mode': 'live', 'account_name': doc['username'],
                  'label': 'Instagram OAuth connection', 'connected_at': now.isoformat(),
                  'permissions': SCOPES.split(',')}}, upsert=True)
    return record['business_id']


async def disconnect(tenant_id, business_id):
    await db.instagram_accounts.update_many(
        {'tenant_id': tenant_id, 'business_id': business_id},
        {'$set': {'status': 'disconnected', 'token_ciphertext': None, 'updated_at': utcnow()}})
    await db.connections.update_one(
        {'tenant_id': tenant_id, 'business_id': business_id, 'provider': 'instagram'},
        {'$set': {'status': 'not_connected', 'mode': 'off', 'account_name': None}})
    return {'status': 'not_connected'}


async def ingest_verified_webhook(payload):
    """Persist matched events. New comments are stored and classified; the
    business's own moderation rules decide whether one is hidden (never
    deleted automatically) — no message is sent without approval."""
    count = 0
    for entry in payload.get('entry', []):
        if not isinstance(entry, dict):
            continue
        ids = [str(entry.get('id', ''))]
        for event in entry.get('messaging', []):
            if isinstance(event, dict):
                ids.append(str(event.get('recipient', {}).get('id', '')))
        ids = [i for i in ids if i]
        query = {'$or': [{'account_id': {'$in': ids}}, {'app_scoped_id': {'$in': ids}}],
                 'status': 'connected'}
        for account in await db.instagram_accounts.find(query).to_list(20):
            # Store in separate per-tenant inbox, no tokens and no sensitive payload logging.
            digest = hashlib.sha256((account['account_id'] + str(entry)).encode()).hexdigest()
            result = await db.instagram_webhook_events.update_one(
                {'tenant_id': account['tenant_id'], 'business_id': account['business_id'], 'digest': digest},
                {'$setOnInsert': {'tenant_id': account['tenant_id'], 'business_id': account['business_id'],
                                 'account_id': account['account_id'], 'digest': digest,
                                 'payload': entry, 'received_at': utcnow(), 'status': 'unprocessed'}},
                upsert=True)
            count += int(result.upserted_id is not None)
            if result.upserted_id is not None:
                await _process_comment_changes(account, entry, digest)
    return count


def _comment_changes(entry):
    """`comments` changes in either payload shape Meta uses."""
    changes = entry.get('changes')
    if isinstance(changes, list):
        return [c.get('value') for c in changes
                if isinstance(c, dict) and c.get('field') in ('comments', 'live_comments')]
    if entry.get('field') == 'comments':
        return [entry.get('value')]
    return []


async def _process_comment_changes(account, entry, digest):
    import logging

    import instagram_comments
    stored = 0
    for value in _comment_changes(entry):
        try:
            stored += int(await instagram_comments.ingest_webhook_comment(account, value))
        except Exception as exc:  # never fail the webhook acknowledgement
            logging.getLogger('locallift.instagram').warning('comment webhook not stored: %s', exc)
    if stored:
        await db.instagram_webhook_events.update_one(
            {'tenant_id': account['tenant_id'], 'business_id': account['business_id'], 'digest': digest},
            {'$set': {'status': 'processed'}})


# ---- Meta deauthorize + data deletion callbacks ----------------------------
# Meta App Dashboard → Instagram → API setup with Instagram login → Business login settings:
#   Deauthorize callback URL   {BACKEND}/api/instagram/deauthorize
#   Data deletion request URL  {BACKEND}/api/instagram/data-deletion

def _b64url(data):
    return base64.urlsafe_b64decode(data + '=' * (-len(data) % 4))


def parse_signed_request(signed_request):
    """Verify Meta's signed_request (HMAC-SHA256 with the app secret)."""
    secret = os.getenv('INSTAGRAM_APP_SECRET', '')
    if not secret or not signed_request or '.' not in signed_request:
        return None
    sig_b64, payload_b64 = signed_request.split('.', 1)
    try:
        sig = _b64url(sig_b64)
        payload = json.loads(_b64url(payload_b64))
    except (ValueError, TypeError):
        return None
    expected = hmac.new(secret.encode(), payload_b64.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected):
        return None
    if str(payload.get('algorithm', '')).upper() != 'HMAC-SHA256':
        return None
    return payload


async def deauthorize(user_id):
    """The person removed the app on Instagram: drop tokens for that account."""
    rows = await db.instagram_accounts.find(_id_query(user_id)).to_list(50)
    for row in rows:
        await disconnect(row['tenant_id'], row['business_id'])
    return len(rows)


def _id_query(user_id):
    uid = str(user_id)
    return {'$or': [{'account_id': uid}, {'app_scoped_id': uid}]}


async def delete_user_data(user_id):
    """Delete everything stored for an Instagram account; returns a confirmation code."""
    uid = str(user_id)
    rows = await db.instagram_accounts.find(_id_query(uid)).to_list(50)
    for row in rows:
        await disconnect(row['tenant_id'], row['business_id'])
    account_ids = list({r['account_id'] for r in rows} | {uid})
    await db.instagram_accounts.delete_many(_id_query(uid))
    await db.ig_comments.delete_many({'account_id': {'$in': account_ids}})
    await db.instagram_webhook_events.delete_many({'account_id': {'$in': account_ids}})
    code = secrets.token_hex(8)
    await db.instagram_deletion_requests.insert_one({
        'code': code, 'account_hash': hashlib.sha256(uid.encode()).hexdigest(),
        'businesses': len(rows), 'status': 'completed', 'completed_at': utcnow()})
    return code
