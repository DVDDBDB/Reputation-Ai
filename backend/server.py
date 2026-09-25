"""LocalLift AI FastAPI backend — Phase 1.

All routes under /api. OpenAPI spec at /api/openapi.json.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import Depends, FastAPI, HTTPException, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr, Field
from starlette.status import HTTP_400_BAD_REQUEST, HTTP_403_FORBIDDEN, HTTP_404_NOT_FOUND

from ai_service import (
    audit,
    detect_risk,
    draft_reply,
    generate_briefing,
    generate_weekly_report,
    answer_data_question,
    contains_prohibited,
    run_chat,
    tool_generate_review_reply,
    tool_generate_weekly_report,
)
from auth import (
    COOKIE_NAME,
    clear_session_cookie,
    create_session,
    exchange_emergent_session,
    hash_password,
    resolve_current_user,
    set_session_cookie,
    verify_password,
)
from db import (
    AIMemory,
    Approval,
    Autonomy,
    Business,
    Briefing,
    Complaint,
    ChatMessage,
    Location,
    Review,
    Session,
    Tenant,
    User,
    WeeklyReport,
    db,
    ensure_indexes,
    new_id,
    utcnow,
)
from seed import seed_all


logger = logging.getLogger("locallift")
logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")

app = FastAPI(title="LocalLift AI API", version="0.1.0",
              openapi_url="/api/openapi.json",
              docs_url="/api/docs",
              redoc_url=None)


# ---------------------------------------------------------------------------
# Startup: indexes + seed if empty
# ---------------------------------------------------------------------------

@app.on_event("startup")
async def _startup() -> None:
    await ensure_indexes()
    tenants_count = await db.tenants.count_documents({})
    if tenants_count == 0:
        logger.info("Seeding demo data...")
        info = await seed_all()
        logger.info("Seeded: %s", info)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _strip(doc: Optional[dict]) -> Optional[dict]:
    if not doc:
        return doc
    doc.pop("_id", None)
    return doc


async def _get_business_or_403(tenant_id: str, business_id: str) -> dict:
    biz = await db.businesses.find_one({"tenant_id": tenant_id, "id": business_id}, {"_id": 0})
    if not biz:
        raise HTTPException(HTTP_404_NOT_FOUND, "Business not found")
    return biz


async def _get_review_or_403(tenant_id: str, review_id: str) -> dict:
    rev = await db.reviews.find_one({"tenant_id": tenant_id, "id": review_id}, {"_id": 0})
    if not rev:
        raise HTTPException(HTTP_404_NOT_FOUND, "Review not found")
    return rev


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

class RegisterPayload(BaseModel):
    email: EmailStr
    password: str = Field(min_length=6)
    name: str
    tenant_name: str


class LoginPayload(BaseModel):
    email: EmailStr
    password: str


class GoogleExchangePayload(BaseModel):
    session_id: str


@app.post("/api/auth/register")
async def register(payload: RegisterPayload, response: Response):
    exists = await db.users.find_one({"email": payload.email.lower()}, {"_id": 0})
    if exists:
        raise HTTPException(HTTP_400_BAD_REQUEST, "Email already registered")
    tenant = Tenant(name=payload.tenant_name)
    await db.tenants.insert_one(tenant.to_mongo())
    biz = Business(tenant_id=tenant.id, name=payload.tenant_name, category="General")
    await db.businesses.insert_one(biz.to_mongo())
    await db.ai_memories.insert_one(AIMemory(tenant_id=tenant.id, business_id=biz.id).to_mongo())
    await db.autonomy.insert_one(Autonomy(tenant_id=tenant.id, business_id=biz.id).to_mongo())
    user = User(
        email=payload.email.lower(),
        name=payload.name,
        password_hash=hash_password(payload.password),
        tenant_id=tenant.id,
        auth_providers=["password"],
    )
    await db.users.insert_one(user.to_mongo())
    token = await create_session(user.id, tenant.id, "password")
    set_session_cookie(response, token)
    await audit(tenant.id, "auth.register", actor_kind="user", actor_user_id=user.id)
    return {"user": {"id": user.id, "email": user.email, "name": user.name,
                     "tenant_id": tenant.id, "role": user.role},
            "session_token": token}


@app.post("/api/auth/login")
async def login(payload: LoginPayload, response: Response):
    user = await db.users.find_one({"email": payload.email.lower()}, {"_id": 0})
    if not user or not user.get("password_hash"):
        raise HTTPException(HTTP_400_BAD_REQUEST, "Invalid credentials")
    if not verify_password(payload.password, user["password_hash"]):
        raise HTTPException(HTTP_400_BAD_REQUEST, "Invalid credentials")
    token = await create_session(user["id"], user["tenant_id"], "password")
    set_session_cookie(response, token)
    await audit(user["tenant_id"], "auth.login", actor_kind="user", actor_user_id=user["id"],
                metadata={"provider": "password"})
    return {"user": {"id": user["id"], "email": user["email"], "name": user["name"],
                     "tenant_id": user["tenant_id"], "role": user["role"]},
            "session_token": token}


@app.post("/api/auth/google/exchange")
async def google_exchange(payload: GoogleExchangePayload, response: Response):
    data = await exchange_emergent_session(payload.session_id)
    email = data["email"].lower()
    existing = await db.users.find_one({"email": email}, {"_id": 0})
    if existing:
        user = existing
        providers = set(user.get("auth_providers", []))
        providers.add("google")
        await db.users.update_one({"id": user["id"]},
                                  {"$set": {"auth_providers": list(providers),
                                            "name": data.get("name") or user["name"],
                                            "picture": data.get("picture")}})
    else:
        tenant = Tenant(name=data.get("name") or email.split("@")[0])
        await db.tenants.insert_one(tenant.to_mongo())
        biz = Business(tenant_id=tenant.id, name=tenant.name, category="General")
        await db.businesses.insert_one(biz.to_mongo())
        await db.ai_memories.insert_one(AIMemory(tenant_id=tenant.id, business_id=biz.id).to_mongo())
        await db.autonomy.insert_one(Autonomy(tenant_id=tenant.id, business_id=biz.id).to_mongo())
        new_user = User(
            email=email, name=data.get("name") or email, picture=data.get("picture"),
            tenant_id=tenant.id, auth_providers=["google"], password_hash=None,
        )
        await db.users.insert_one(new_user.to_mongo())
        user = new_user.to_mongo()

    # Store the Emergent-issued session_token exactly as our session token so
    # that a mobile client using Bearer will also work if it wants.
    session_token = data["session_token"]
    sess = Session(
        session_token=session_token,
        user_id=user["id"],
        tenant_id=user["tenant_id"],
        provider="google",
        expires_at=utcnow() + timedelta(days=7),
    )
    await db.sessions.insert_one(sess.to_mongo())
    set_session_cookie(response, session_token)
    await audit(user["tenant_id"], "auth.login", actor_kind="user", actor_user_id=user["id"],
                metadata={"provider": "google"})
    return {"user": {"id": user["id"], "email": user["email"], "name": user["name"],
                     "tenant_id": user["tenant_id"], "role": user.get("role", "owner"),
                     "picture": user.get("picture")},
            "session_token": session_token}


@app.get("/api/auth/me")
async def me(user: dict = Depends(resolve_current_user)):
    return {"user": {"id": user["id"], "email": user["email"], "name": user["name"],
                     "tenant_id": user["tenant_id"], "role": user["role"],
                     "picture": user.get("picture")}}


@app.post("/api/auth/logout")
async def logout(response: Response, user: dict = Depends(resolve_current_user)):
    # Delete all sessions for this user (simple + safe)
    await db.sessions.delete_many({"user_id": user["id"]})
    clear_session_cookie(response)
    await audit(user["tenant_id"], "auth.logout", actor_kind="user", actor_user_id=user["id"])
    return {"ok": True}


# ---------------------------------------------------------------------------
# Businesses / locations
# ---------------------------------------------------------------------------

@app.get("/api/businesses")
async def list_businesses(user: dict = Depends(resolve_current_user)):
    biz = await db.businesses.find({"tenant_id": user["tenant_id"]}, {"_id": 0}).to_list(50)
    for b in biz:
        b["locations"] = await db.locations.find(
            {"tenant_id": user["tenant_id"], "business_id": b["id"]}, {"_id": 0}
        ).to_list(20)
    return {"businesses": biz}


@app.get("/api/businesses/{business_id}")
async def get_business(business_id: str, user: dict = Depends(resolve_current_user)):
    b = await _get_business_or_403(user["tenant_id"], business_id)
    b["locations"] = await db.locations.find(
        {"tenant_id": user["tenant_id"], "business_id": business_id}, {"_id": 0}
    ).to_list(20)
    return {"business": b}


# ---------------------------------------------------------------------------
# KPIs + briefing
# ---------------------------------------------------------------------------

@app.get("/api/businesses/{business_id}/kpis")
async def get_kpis(business_id: str, user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    kpis = await db.kpi_points.find(
        {"tenant_id": user["tenant_id"], "business_id": business_id}, {"_id": 0}
    ).sort("week_start", 1).to_list(30)
    open_complaints = await db.complaints.count_documents(
        {"tenant_id": user["tenant_id"], "business_id": business_id, "status": {"$ne": "resolved"}}
    )
    return {"kpis": kpis, "open_complaints": open_complaints}


@app.get("/api/businesses/{business_id}/briefing")
async def get_briefing(business_id: str, user: dict = Depends(resolve_current_user)):
    biz = await _get_business_or_403(user["tenant_id"], business_id)
    today = utcnow().date().isoformat()
    existing = await db.briefings.find_one(
        {"business_id": business_id, "for_date": today}, {"_id": 0}
    )
    if existing:
        return {"briefing": existing}
    return await _regen_briefing(user, biz, today)


@app.post("/api/businesses/{business_id}/briefing/regenerate")
async def regen_briefing(business_id: str, user: dict = Depends(resolve_current_user)):
    biz = await _get_business_or_403(user["tenant_id"], business_id)
    today = utcnow().date().isoformat()
    return await _regen_briefing(user, biz, today)


async def _regen_briefing(user, biz, today) -> dict:
    kpis = await db.kpi_points.find(
        {"business_id": biz["id"]}, {"_id": 0}
    ).sort("week_start", 1).to_list(20)
    reviews = await db.reviews.find(
        {"business_id": biz["id"]}, {"_id": 0}
    ).sort("created_at", -1).to_list(40)
    complaints = await db.complaints.find(
        {"business_id": biz["id"], "status": {"$ne": "resolved"}}, {"_id": 0}
    ).to_list(30)
    data = await generate_briefing(biz, kpis, reviews, complaints)
    briefing = Briefing(tenant_id=user["tenant_id"], business_id=biz["id"],
                        for_date=today, **data)
    doc = briefing.to_mongo()
    await db.briefings.replace_one(
        {"business_id": biz["id"], "for_date": today}, doc, upsert=True
    )
    await audit(user["tenant_id"], "briefing.generated", actor_kind="ai",
                actor_user_id=user["id"], business_id=biz["id"])
    return {"briefing": doc}


# ---------------------------------------------------------------------------
# Reviews
# ---------------------------------------------------------------------------

@app.get("/api/businesses/{business_id}/reviews")
async def list_reviews(business_id: str, rating: Optional[int] = None,
                       location_id: Optional[str] = None,
                       sentiment: Optional[str] = None,
                       reply_status: Optional[str] = None,
                       user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    q: dict = {"tenant_id": user["tenant_id"], "business_id": business_id}
    if rating:
        q["rating"] = rating
    if location_id:
        q["location_id"] = location_id
    if sentiment:
        q["sentiment"] = sentiment
    if reply_status:
        q["reply_status"] = reply_status
    cursor = db.reviews.find(q, {"_id": 0}).sort("created_at", -1).limit(200)
    rows = await cursor.to_list(length=200)
    return {"reviews": rows}


@app.get("/api/reviews/{review_id}")
async def get_review(review_id: str, user: dict = Depends(resolve_current_user)):
    r = await _get_review_or_403(user["tenant_id"], review_id)
    return {"review": r}


class GenReplyPayload(BaseModel):
    review_id: str


@app.post("/api/reviews/{review_id}/generate_reply")
async def generate_review_reply_endpoint(review_id: str,
                                         user: dict = Depends(resolve_current_user)):
    r = await _get_review_or_403(user["tenant_id"], review_id)
    biz = await _get_business_or_403(user["tenant_id"], r["business_id"])
    memory = await db.ai_memories.find_one({"business_id": biz["id"]}, {"_id": 0}) or {}
    autonomy = await db.autonomy.find_one({"business_id": biz["id"]}, {"_id": 0}) or {}
    result = await tool_generate_review_reply(
        review_id, user["tenant_id"], biz["id"], user["id"], memory, autonomy, biz
    )
    return result


# ---------------------------------------------------------------------------
# Complaints
# ---------------------------------------------------------------------------

@app.get("/api/businesses/{business_id}/complaints")
async def list_complaints(business_id: str, status: Optional[str] = None,
                          user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    q: dict = {"tenant_id": user["tenant_id"], "business_id": business_id}
    if status:
        q["status"] = status
    rows = await db.complaints.find(q, {"_id": 0}).sort("created_at", -1).to_list(200)
    # Pattern insight
    buckets: dict[str, int] = {}
    for c in rows:
        buckets[c["category"]] = buckets.get(c["category"], 0) + 1
    top = sorted(buckets.items(), key=lambda kv: -kv[1])[:5]
    insight = None
    if top:
        top_cat, top_count = top[0]
        insight = (f"{top_cat.replace('_', ' ').title()} complaints lead with "
                   f"{top_count} in your window — consider a targeted fix.")
    return {"complaints": rows, "patterns": [{"category": k, "count": v} for k, v in top],
            "insight": insight}


class ComplaintPatch(BaseModel):
    status: Optional[str] = None
    assigned_to: Optional[str] = None


@app.patch("/api/complaints/{complaint_id}")
async def patch_complaint(complaint_id: str, patch: ComplaintPatch,
                          user: dict = Depends(resolve_current_user)):
    c = await db.complaints.find_one({"tenant_id": user["tenant_id"], "id": complaint_id},
                                     {"_id": 0})
    if not c:
        raise HTTPException(HTTP_404_NOT_FOUND, "Complaint not found")
    updates = {k: v for k, v in patch.model_dump(exclude_none=True).items()}
    if updates:
        await db.complaints.update_one({"id": complaint_id}, {"$set": updates})
        await audit(user["tenant_id"], "complaint.updated", actor_kind="user",
                    actor_user_id=user["id"], business_id=c["business_id"],
                    metadata={"complaint_id": complaint_id, "updates": updates})
    c.update(updates)
    return {"complaint": c}


# ---------------------------------------------------------------------------
# Approvals
# ---------------------------------------------------------------------------

@app.get("/api/businesses/{business_id}/approvals")
async def list_approvals(business_id: str, status: Optional[str] = "pending",
                         user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    q: dict = {"tenant_id": user["tenant_id"], "business_id": business_id}
    if status:
        q["status"] = status
    rows = await db.approvals.find(q, {"_id": 0}).sort("created_at", -1).to_list(200)
    # Mark stale
    cutoff = utcnow() - timedelta(days=7)
    for r in rows:
        created = r["created_at"]
        if isinstance(created, str):
            created = datetime.fromisoformat(created)
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        r["is_stale"] = created < cutoff and r["status"] == "pending"
    return {"approvals": rows}


class ApprovalDecision(BaseModel):
    action: str  # approve | reject | edit
    edited_payload: Optional[dict] = None


@app.post("/api/approvals/{approval_id}/decide")
async def decide_approval(approval_id: str, payload: ApprovalDecision,
                          user: dict = Depends(resolve_current_user)):
    a = await db.approvals.find_one({"tenant_id": user["tenant_id"], "id": approval_id},
                                    {"_id": 0})
    if not a:
        raise HTTPException(HTTP_404_NOT_FOUND, "Approval not found")
    if a["status"] != "pending":
        raise HTTPException(HTTP_400_BAD_REQUEST, "Already resolved")

    action = payload.action
    now = utcnow()

    if action == "reject":
        await db.approvals.update_one(
            {"id": approval_id},
            {"$set": {"status": "rejected", "resolved_at": now.isoformat(),
                      "resolver_user_id": user["id"]}},
        )
        if a["type"] == "review_reply":
            await db.reviews.update_one(
                {"id": a["subject_id"]},
                {"$set": {"reply_status": "unreplied", "reply_draft": None}},
            )
        await audit(user["tenant_id"], "approval.rejected", actor_kind="user",
                    actor_user_id=user["id"], business_id=a["business_id"],
                    metadata={"approval_id": approval_id})
        return {"status": "rejected"}

    if action in ("approve", "edit"):
        # Always resolve final payload — accept edits regardless of action
        payload_data = payload.edited_payload or a["proposed_payload"]
        is_edited = bool(payload.edited_payload)

        # Validate reply text against prohibited claims BEFORE publish
        if a["type"] == "review_reply":
            memory = await db.ai_memories.find_one({"business_id": a["business_id"]}, {"_id": 0}) or {}
            hit = contains_prohibited(payload_data.get("reply_text", ""),
                                       memory.get("prohibited_claims", []))
            if hit:
                raise HTTPException(HTTP_400_BAD_REQUEST,
                                    f"Blocked: reply contains prohibited claim '{hit}'")
            await db.reviews.update_one(
                {"id": a["subject_id"]},
                {"$set": {"reply_status": "published",
                          "reply_draft": payload_data["reply_text"],
                          "published_reply": payload_data["reply_text"],
                          "published_at": now.isoformat()}},
            )

        await db.approvals.update_one(
            {"id": approval_id},
            {"$set": {"status": "edited" if is_edited else "approved",
                      "resolved_at": now.isoformat(),
                      "resolver_user_id": user["id"],
                      "proposed_payload": payload_data}},
        )
        await audit(user["tenant_id"], f"approval.{action}", actor_kind="user",
                    actor_user_id=user["id"], business_id=a["business_id"],
                    metadata={"approval_id": approval_id, "edited": is_edited})
        return {"status": "published" if a["type"] == "review_reply" else "approved"}

    raise HTTPException(HTTP_400_BAD_REQUEST, "Unknown action")


# ---------------------------------------------------------------------------
# AI Memory + Autonomy
# ---------------------------------------------------------------------------

@app.get("/api/businesses/{business_id}/memory")
async def get_memory(business_id: str, user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    mem = await db.ai_memories.find_one({"business_id": business_id}, {"_id": 0})
    if not mem:
        doc = AIMemory(tenant_id=user["tenant_id"], business_id=business_id).to_mongo()
        await db.ai_memories.insert_one(doc)
        mem = await db.ai_memories.find_one({"business_id": business_id}, {"_id": 0})
    return {"memory": mem}


class MemoryUpdate(BaseModel):
    brand_voice: Optional[str] = None
    tone: Optional[str] = None
    language: Optional[str] = None
    services: Optional[list[str]] = None
    approved_claims: Optional[list[str]] = None
    prohibited_claims: Optional[list[str]] = None
    review_response_style: Optional[str] = None
    keywords: Optional[list[str]] = None
    business_goals: Optional[list[str]] = None
    phone_numbers: Optional[list[str]] = None
    competitors: Optional[list[str]] = None


@app.put("/api/businesses/{business_id}/memory")
async def update_memory(business_id: str, patch: MemoryUpdate,
                        user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    updates = {k: v for k, v in patch.model_dump(exclude_none=True).items()}
    updates["updated_at"] = utcnow().isoformat()
    await db.ai_memories.update_one(
        {"business_id": business_id, "tenant_id": user["tenant_id"]},
        {"$set": updates},
        upsert=True,
    )
    await audit(user["tenant_id"], "memory.updated", actor_kind="user",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"fields": list(updates.keys())})
    mem = await db.ai_memories.find_one({"business_id": business_id}, {"_id": 0})
    return {"memory": mem}


@app.get("/api/businesses/{business_id}/autonomy")
async def get_autonomy(business_id: str, user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    aut = await db.autonomy.find_one({"business_id": business_id}, {"_id": 0})
    if not aut:
        doc = Autonomy(tenant_id=user["tenant_id"], business_id=business_id).to_mongo()
        await db.autonomy.insert_one(doc)
        aut = await db.autonomy.find_one({"business_id": business_id}, {"_id": 0})
    return {"autonomy": aut}


class AutonomyUpdate(BaseModel):
    review_replies: Optional[str] = None
    complaints: Optional[str] = None
    reports: Optional[str] = None
    memory_updates: Optional[str] = None


@app.put("/api/businesses/{business_id}/autonomy")
async def update_autonomy(business_id: str, patch: AutonomyUpdate,
                          user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    allowed = {"SUGGEST", "APPROVAL", "AUTOPILOT"}
    updates: dict = {}
    for k, v in patch.model_dump(exclude_none=True).items():
        if v not in allowed:
            raise HTTPException(HTTP_400_BAD_REQUEST, f"Invalid mode: {v}")
        updates[k] = v
    if updates:
        await db.autonomy.update_one(
            {"business_id": business_id, "tenant_id": user["tenant_id"]},
            {"$set": updates},
            upsert=True,
        )
        await audit(user["tenant_id"], "autonomy.updated", actor_kind="user",
                    actor_user_id=user["id"], business_id=business_id,
                    metadata=updates)
    aut = await db.autonomy.find_one({"business_id": business_id}, {"_id": 0})
    return {"autonomy": aut}


# ---------------------------------------------------------------------------
# Weekly report + Q&A
# ---------------------------------------------------------------------------

@app.get("/api/businesses/{business_id}/reports/weekly")
async def get_weekly(business_id: str, user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    latest = await db.weekly_reports.find(
        {"business_id": business_id}, {"_id": 0}
    ).sort("week_start", -1).limit(1).to_list(1)
    if not latest:
        result = await tool_generate_weekly_report(user["tenant_id"], business_id, user["id"])
        return {"report": result["report"]}
    return {"report": latest[0]}


@app.post("/api/businesses/{business_id}/reports/generate")
async def gen_weekly(business_id: str, user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    result = await tool_generate_weekly_report(user["tenant_id"], business_id, user["id"])
    return {"report": result["report"]}


class AskDataPayload(BaseModel):
    question: str


@app.post("/api/businesses/{business_id}/reports/ask")
async def ask_data(business_id: str, payload: AskDataPayload,
                   user: dict = Depends(resolve_current_user)):
    biz = await _get_business_or_403(user["tenant_id"], business_id)
    kpis = await db.kpi_points.find({"business_id": business_id}, {"_id": 0}).sort("week_start", 1).to_list(30)
    revs = await db.reviews.find({"business_id": business_id}, {"_id": 0}).sort("created_at", -1).to_list(40)
    comps = await db.complaints.find({"business_id": business_id}, {"_id": 0}).to_list(50)
    ans = await answer_data_question(payload.question, biz, kpis, revs, comps)
    await audit(user["tenant_id"], "reports.ask", actor_kind="ai",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"q": payload.question})
    return {"answer": ans}


# ---------------------------------------------------------------------------
# AI Manager (chat)
# ---------------------------------------------------------------------------

class ChatSendPayload(BaseModel):
    business_id: str
    text: str
    session_id: Optional[str] = None


@app.post("/api/ai/chat")
async def ai_chat(payload: ChatSendPayload, user: dict = Depends(resolve_current_user)):
    biz = await _get_business_or_403(user["tenant_id"], payload.business_id)
    session_id = payload.session_id or f"chat-{user['id']}-{biz['id']}"

    # Persist user message
    user_msg = ChatMessage(
        tenant_id=user["tenant_id"], business_id=biz["id"], user_id=user["id"],
        session_id=session_id, role="user", content=payload.text,
    )
    await db.chat_messages.insert_one(user_msg.to_mongo())

    history = await db.chat_messages.find(
        {"tenant_id": user["tenant_id"], "business_id": biz["id"], "session_id": session_id},
        {"_id": 0},
    ).sort("created_at", 1).limit(30).to_list(30)

    result = await run_chat(
        payload.text,
        tenant_id=user["tenant_id"], business_id=biz["id"],
        user_id=user["id"], session_id=session_id, history=history,
    )

    asst_msg = ChatMessage(
        tenant_id=user["tenant_id"], business_id=biz["id"], user_id=user["id"],
        session_id=session_id, role="assistant",
        content=result["text"], action_cards=result["action_cards"],
    )
    await db.chat_messages.insert_one(asst_msg.to_mongo())
    await audit(user["tenant_id"], "ai.chat", actor_kind="ai",
                actor_user_id=user["id"], business_id=biz["id"],
                metadata={"tool_calls": len(result["action_cards"])})
    return {
        "message": {"id": asst_msg.id, "role": "assistant", "content": result["text"],
                    "action_cards": result["action_cards"], "session_id": session_id},
    }


@app.get("/api/ai/history")
async def ai_history(business_id: str, session_id: Optional[str] = None,
                     user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    q: dict = {"tenant_id": user["tenant_id"], "business_id": business_id}
    if session_id:
        q["session_id"] = session_id
    rows = await db.chat_messages.find(q, {"_id": 0}).sort("created_at", 1).to_list(200)
    return {"messages": rows}


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------

@app.get("/api/businesses/{business_id}/audit")
async def audit_logs(business_id: str, limit: int = 30,
                     user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    rows = await db.audit_logs.find(
        {"tenant_id": user["tenant_id"], "business_id": business_id}, {"_id": 0}
    ).sort("created_at", -1).limit(min(limit, 100)).to_list(min(limit, 100))
    return {"logs": rows}


# ---------------------------------------------------------------------------
# Health + integrations status
# ---------------------------------------------------------------------------

@app.get("/api/health")
async def health():
    return {"status": "ok", "time": utcnow().isoformat()}


@app.get("/api/integrations/status")
async def integrations_status(user: dict = Depends(resolve_current_user)):
    return {
        "google_business_profile": {"connected": False, "mode": "demo",
                                     "label": "Demo data — connect Google account"},
        "yelp": {"connected": False, "mode": "off"},
        "facebook": {"connected": False, "mode": "off"},
    }


# ---------------------------------------------------------------------------
# CORS
# ---------------------------------------------------------------------------

app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origin_regex=".*",
    allow_methods=["*"],
    allow_headers=["*"],
)
