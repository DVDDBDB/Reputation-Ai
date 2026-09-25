"""Auth: email/password (bcrypt+JWT) + Emergent Google OAuth."""
from __future__ import annotations

import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

import bcrypt
import httpx
import jwt
from fastapi import Cookie, Header, HTTPException, Response, status

from db import Session, User, db, iso, new_id, utcnow

JWT_SECRET = os.environ["JWT_SECRET"]
JWT_ALGO = "HS256"
SESSION_DAYS = 7
COOKIE_NAME = "session_token"

EMERGENT_SESSION_URL = (
    "https://demobackend.emergentagent.com/auth/v1/env/oauth/session-data"
)


def hash_password(pw: str) -> str:
    return bcrypt.hashpw(pw.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(pw: str, pw_hash: str) -> bool:
    try:
        return bcrypt.checkpw(pw.encode("utf-8"), pw_hash.encode("utf-8"))
    except Exception:
        return False


def make_jwt(user_id: str, tenant_id: str) -> str:
    payload = {
        "sub": user_id,
        "tid": tenant_id,
        "iat": int(utcnow().timestamp()),
        "exp": int((utcnow() + timedelta(days=SESSION_DAYS)).timestamp()),
        "jti": secrets.token_hex(8),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGO)


async def create_session(user_id: str, tenant_id: str, provider: str) -> str:
    token = (
        make_jwt(user_id, tenant_id)
        if provider == "password"
        else secrets.token_urlsafe(32)
    )
    sess = Session(
        session_token=token,
        user_id=user_id,
        tenant_id=tenant_id,
        provider=provider,
        expires_at=utcnow() + timedelta(days=SESSION_DAYS),
    )
    await db.sessions.insert_one(sess.to_mongo())
    return token


def set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=SESSION_DAYS * 24 * 60 * 60,
        path="/",
        httponly=True,
        secure=True,
        samesite="none",
    )


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=COOKIE_NAME, path="/")


async def _load_session(token: str) -> Optional[dict]:
    sess = await db.sessions.find_one({"session_token": token}, {"_id": 0})
    if not sess:
        return None
    exp = sess["expires_at"]
    if isinstance(exp, str):
        exp = datetime.fromisoformat(exp)
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    if exp < utcnow():
        await db.sessions.delete_one({"session_token": token})
        return None
    return sess


async def resolve_current_user(
    session_token: Optional[str] = Cookie(default=None),
    authorization: Optional[str] = Header(default=None),
) -> dict:
    token = session_token
    if not token and authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(None, 1)[1].strip()
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not authenticated")
    sess = await _load_session(token)
    if not sess:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid session")
    user = await db.users.find_one({"id": sess["user_id"]}, {"_id": 0})
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "User not found")
    return user


async def exchange_emergent_session(session_id: str) -> dict:
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.get(
            EMERGENT_SESSION_URL, headers={"X-Session-ID": session_id}
        )
    if resp.status_code != 200:
        raise HTTPException(400, f"Emergent OAuth exchange failed ({resp.status_code})")
    data = resp.json()
    for k in ("email", "name", "session_token"):
        if k not in data:
            raise HTTPException(400, "Malformed OAuth response")
    return data
