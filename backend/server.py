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
from starlette.status import (HTTP_400_BAD_REQUEST, HTTP_403_FORBIDDEN, HTTP_404_NOT_FOUND,
                              HTTP_409_CONFLICT, HTTP_502_BAD_GATEWAY)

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
from audit import (
    SECTION_LABELS,
    run_audit as run_audit_service,
    generate_fix as generate_audit_fix,
)
from discovery import _fetch_meta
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
    Audit,
    Autonomy,
    Business,
    BusinessProfile,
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
from protocols import get_or_create_protocol
from comments import (
    CLASSES as COMMENT_CLASSES,
    DEMO_LABEL as IG_DEMO_LABEL,
    classify_comment,
    draft_comment_reply,
    ig as ig_connector,
    apply_moderation_rule,
)
import instagram_oauth as instagram_live
import instagram_comments
from fastapi.responses import RedirectResponse
from integrations_svc import (
    PROVIDER_MAP,
    list_connections as list_connections_service,
    demo_connect,
    demo_disconnect,
    demo_sync_now,
)
from monitoring import (
    run_monitoring,
    list_alerts,
    mark_alert_read,
    start_background_monitoring,
)
from reporting import (
    PERIODS,
    generate_period_report,
    latest_report as latest_period_report,
    list_reports as list_period_reports,
    ask_about_report,
    render_pdf,
    render_csv,
    upsert_schedule as upsert_report_schedule,
    list_schedules as list_report_schedules,
    SCHEDULE_DEMO_LABEL,
)
import admin as admin_svc
from discovery import (
    discover_business as v2_discover,
    refine_field as v2_refine_field,
    verify_url as v2_verify_url,
)
import presence_analysis as presence_svc
from presence_providers import providers_status as discovery_providers_status
from profile import (
    get_company_profile,
    update_profile_field,
    verify_field as verify_profile_field,
    rediscover as rediscover_profile,
    accept_rediscover_change,
    profile_completeness,
    TRISTATE_PLATFORMS,
    PROFILE_FIELDS,
    draft_profile_fix,
    apply_profile_fix,
)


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
    # Production: preserve existing/demo records; no automatic seeding or cleanup.
    await presence_svc.mark_interrupted()
    start_background_monitoring()
    app.state.ig_backfill = asyncio.get_running_loop().create_task(instagram_comments.backfill_all())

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
    # No business is auto-created — new users go through AI onboarding.
    return {"user": {"id": user.id, "email": user.email, "name": user.name,
                     "tenant_id": tenant.id, "role": user.role},
            "session_token": token,
            "needs_onboarding": True}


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
        new_user = User(
            email=email, name=data.get("name") or email, picture=data.get("picture"),
            tenant_id=tenant.id, auth_providers=["google"], password_hash=None,
        )
        await db.users.insert_one(new_user.to_mongo())
        user = new_user.to_mongo()
        # New Google users go through AI onboarding — no business auto-created.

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
    await admin_svc.flags_enforce(user["tenant_id"], "reputation")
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
    await admin_svc.flags_enforce(user["tenant_id"], "approvals")
    q: dict = {"tenant_id": user["tenant_id"], "business_id": business_id}
    if status == "pending":
        # Include items whose publish was interrupted (claim older than a few minutes).
        stale_before = (utcnow() - timedelta(minutes=APPROVAL_CLAIM_MINUTES)).isoformat()
        q["$or"] = [{"status": "pending"},
                    {"status": "processing", "processing_at": {"$lt": stale_before}}]
    elif status:
        q["status"] = status
    rows = await db.approvals.find(q, {"_id": 0}).sort("created_at", -1).to_list(200)
    for r in rows:
        if r.get("status") == "processing":
            r["status"] = "pending"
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


APPROVAL_CLAIM_MINUTES = 5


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
    now = utcnow()
    # "processing" = someone is publishing it right now. If that was minutes ago
    # the server died mid-send, so the approval is open again.
    stale_before = (now - timedelta(minutes=APPROVAL_CLAIM_MINUTES)).isoformat()
    open_filter = {"$or": [{"status": "pending"},
                           {"status": "processing", "processing_at": {"$lt": stale_before}}]}
    if a["status"] == "processing" and (a.get("processing_at") or "") >= stale_before:
        raise HTTPException(HTTP_409_CONFLICT, "This approval is already being handled.")
    if a["status"] not in ("pending", "processing"):
        raise HTTPException(HTTP_400_BAD_REQUEST, "Already resolved")

    action = payload.action

    if action == "reject":
        r = await db.approvals.update_one(
            {"id": approval_id, "tenant_id": user["tenant_id"], **open_filter},
            {"$set": {"status": "rejected", "resolved_at": now.isoformat(),
                      "resolver_user_id": user["id"]}},
        )
        if r.modified_count == 0:
            raise HTTPException(HTTP_400_BAD_REQUEST, "Already resolved")
        if a["type"] == "review_reply":
            await db.reviews.update_one(
                {"id": a["subject_id"]},
                {"$set": {"reply_status": "unreplied", "reply_draft": None}},
            )
        elif a["type"] == "comment_reply":
            await db.ig_comments.update_one(
                {"id": a["subject_id"], "tenant_id": user["tenant_id"]},
                {"$set": {"reply_status": "none", "reply_draft": None}},
            )
        await audit(user["tenant_id"], "approval.rejected", actor_kind="user",
                    actor_user_id=user["id"], business_id=a["business_id"],
                    metadata={"approval_id": approval_id})
        return {"status": "rejected"}

    if action in ("approve", "edit"):
        # Always resolve final payload — accept edits regardless of action
        payload_data = payload.edited_payload or a["proposed_payload"]
        is_edited = bool(payload.edited_payload)

        # Merge edits over the original so partial edits never drop fields.
        if is_edited and isinstance(a.get("proposed_payload"), dict):
            payload_data = {**a["proposed_payload"], **payload_data}
        applied_note: Optional[str] = None

        # Validate reply text against prohibited claims BEFORE publish
        if a["type"] in ("review_reply", "comment_reply", "whatsapp_reply"):
            reply_text = (payload_data.get("reply_text") or "").strip()
            if not reply_text:
                raise HTTPException(HTTP_400_BAD_REQUEST, "Reply text is empty")
            memory = await db.ai_memories.find_one({"business_id": a["business_id"]}, {"_id": 0}) or {}
            hit = contains_prohibited(reply_text, memory.get("prohibited_claims", []))
            if hit:
                raise HTTPException(HTTP_400_BAD_REQUEST,
                                    f"Blocked: reply contains prohibited claim '{hit}'")
            payload_data["reply_text"] = reply_text

        # Claim the approval atomically so a double click or two teammates
        # can't publish the same reply twice; release it if anything fails.
        claimed = await db.approvals.find_one_and_update(
            {"id": approval_id, "tenant_id": user["tenant_id"], **open_filter},
            {"$set": {"status": "processing", "processing_at": now.isoformat()}})
        if not claimed:
            raise HTTPException(HTTP_409_CONFLICT, "This approval is already being handled.")
        try:
            if a["type"] == "review_reply":
                await db.reviews.update_one(
                    {"id": a["subject_id"]},
                    {"$set": {"reply_status": "published",
                              "reply_draft": payload_data["reply_text"],
                              "published_reply": payload_data["reply_text"],
                              "published_at": now.isoformat()}},
                )
            elif a["type"] == "comment_reply":
                res = await ig_connector.reply_comment(a["subject_id"], payload_data["reply_text"])
                applied_note = res.get("label")
            elif a["type"] == "whatsapp_reply":
                res = await wa.send_approved_reply(user["tenant_id"], a["business_id"],
                                                   a["subject_id"], payload_data["reply_text"])
                if res.get("error") == "send_failed":
                    raise HTTPException(HTTP_502_BAD_GATEWAY,
                                        f"WhatsApp didn't accept the message: {res.get('delivery_note')}")
                if res.get("error"):
                    raise HTTPException(HTTP_400_BAD_REQUEST, "WhatsApp conversation not found")
                applied_note = res.get("delivery_note")
            elif a["type"] in ("seo_fix", "aeo_fix"):
                applied_note = payload_data.get("applied_state") or \
                    "Copy-paste / CMS-ready (no live CMS connection)"
            elif a["type"] == "profile_fix":
                applied_note = await apply_profile_fix(user["tenant_id"], a["business_id"], payload_data)
                payload_data["applied_state"] = applied_note

            # AUDIT FIX: apply the proposed value to the underlying data source
            # (memory or business record), OR just mark as "copy-paste ready".
            applied_state = "Successfully Updated"
            if a["type"] == "audit_fix":
                target = payload_data.get("fix_target")
                field = payload_data.get("fix_field")
                proposed = payload_data.get("proposed_value", "")
                if target == "memory" and field:
                    await db.ai_memories.update_one(
                        {"business_id": a["business_id"]},
                        {"$set": {field: proposed, "updated_at": now.isoformat()}},
                    )
                    applied_state = "Successfully Updated"
                elif target == "business" and field:
                    # Update business or profile record (name/description/category live on business)
                    if field in ("name", "category"):
                        await db.businesses.update_one(
                            {"id": a["business_id"]}, {"$set": {field: proposed}})
                    else:
                        await db.business_profiles.update_one(
                            {"business_id": a["business_id"]},
                            {"$set": {field: proposed, "updated_at": now.isoformat()}},
                            upsert=True,
                        )
                        # Company Profile / Presence read the business document.
                        biz_field = {"description": "business_description", "website": "website_url",
                                     "phone": "phone", "address": "address",
                                     "instagram": "instagram_url", "facebook": "facebook_url",
                                     "linkedin": "linkedin_url"}.get(field)
                        if biz_field and isinstance(proposed, str):
                            await db.businesses.update_one(
                                {"id": a["business_id"], "tenant_id": user["tenant_id"]},
                                {"$set": {biz_field: proposed}})
                    applied_state = "Successfully Updated"
                else:
                    # No live connector — honest labelling as copy-paste ready
                    applied_state = "Copy-paste ready — no live connector available"
                payload_data["applied_state"] = applied_state

        except BaseException:
            await db.approvals.update_one({"id": approval_id, "status": "processing"},
                                          {"$set": {"status": "pending"}})
            raise

        await db.approvals.update_one(
            {"id": approval_id},
            {"$set": {"status": "edited" if is_edited else "approved",
                      "resolved_at": now.isoformat(),
                      "resolver_user_id": user["id"],
                      "proposed_payload": payload_data}},
        )
        await audit(user["tenant_id"], f"approval.{action}", actor_kind="user",
                    actor_user_id=user["id"], business_id=a["business_id"],
                    metadata={"approval_id": approval_id, "type": a["type"],
                              "edited": is_edited})
        published = a["type"] in ("review_reply", "comment_reply", "whatsapp_reply")
        return {"status": "published" if published else "approved",
                "applied_state": applied_state if a["type"] == "audit_fix" else applied_note}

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
    await admin_svc.flags_enforce(user["tenant_id"], "ai_manager")
    session_id = payload.session_id or f"chat-{user['id']}-{biz['id']}"

    # Persist user message
    user_msg = ChatMessage(
        tenant_id=user["tenant_id"], business_id=biz["id"], user_id=user["id"],
        session_id=session_id, role="user", content=payload.text,
    )
    await db.chat_messages.insert_one(user_msg.to_mongo())

    # Most recent 30 messages, oldest first (the last one is the message just sent).
    history = await db.chat_messages.find(
        {"tenant_id": user["tenant_id"], "business_id": biz["id"], "session_id": session_id},
        {"_id": 0},
    ).sort("created_at", -1).limit(30).to_list(30)
    history.reverse()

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
    # Default: this user's own conversation for the business (same id /ai/chat uses).
    q: dict = {"tenant_id": user["tenant_id"], "business_id": business_id,
               "session_id": session_id or f"chat-{user['id']}-{business_id}"}
    rows = await db.chat_messages.find(q, {"_id": 0}).sort("created_at", -1).to_list(100)
    rows.reverse()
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


# ===========================================================================
# PHASE 2 — Onboarding, Multi-company Add, AI Audit, Fix flow, Action Plan
# ===========================================================================

class OnboardDiscoverPayload(BaseModel):
    name: str
    city: Optional[str] = None
    description: Optional[str] = None


class OnboardConfirmPayload(BaseModel):
    name: str
    category: Optional[str] = "General"
    website: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    description: Optional[str] = None
    hours: Optional[str] = None
    instagram: Optional[str] = None
    facebook: Optional[str] = None
    linkedin: Optional[str] = None
    logo_url: Optional[str] = None
    provenance: Optional[dict] = None
    run_audit: bool = True


@app.post("/api/onboarding/discover")
async def onboarding_discover(payload: OnboardDiscoverPayload,
                              user: dict = Depends(resolve_current_user)):
    if not payload.name.strip():
        raise HTTPException(HTTP_400_BAD_REQUEST, "Company name is required")
    # Phase 5: route to the real-search v2 pipeline. Return both new-format
    # and a compat `matches` array so any older frontend keeps working.
    result = await v2_discover(payload.name.strip(), payload.city, payload.description)
    matches = []
    for c in result.get("candidates", []):
        matches.append({
            "name": payload.name.strip(),
            "website": c.get("website"),
            "phone": c.get("phone"),
            "address": c.get("address"),
            "category": None,
            "description": c.get("description"),
            "hours": None,
            "instagram": c.get("socials", {}).get("instagram"),
            "facebook": c.get("socials", {}).get("facebook"),
            "linkedin": c.get("socials", {}).get("linkedin"),
            "logo_url": None,
            "confidence": {"HIGH": 0.95, "MEDIUM": 0.7, "LOW": 0.4}.get(
                c.get("confidence"), 0.5),
            "hint": ", ".join(c.get("reasons", [])[:2]),
            "provenance": {},
            "website_meta": {},
        })
    result["matches"] = matches
    await audit(user["tenant_id"], "onboarding.discover", actor_kind="ai",
                actor_user_id=user["id"],
                metadata={"query": payload.name[:60],
                          "status": result.get("status")})
    return result


@app.post("/api/onboarding/confirm")
async def onboarding_confirm(payload: OnboardConfirmPayload,
                             user: dict = Depends(resolve_current_user)):
    if not payload.name.strip():
        raise HTTPException(HTTP_400_BAD_REQUEST, "Business name required")
    tenant_id = user["tenant_id"]

    # Create business
    biz = Business(tenant_id=tenant_id, name=payload.name.strip(),
                   category=payload.category or "General")
    biz_doc = biz.to_mongo()
    await db.businesses.insert_one(biz_doc)
    biz_doc.pop("_id", None)

    # Create initial location if address present
    if payload.address:
        loc = Location(tenant_id=tenant_id, business_id=biz.id,
                       name="Main Location", address=payload.address,
                       phone=payload.phone or "")
        await db.locations.insert_one(loc.to_mongo())

    # Save profile (discovered / confirmed public info)
    profile = BusinessProfile(
        business_id=biz.id, tenant_id=tenant_id,
        website=payload.website, phone=payload.phone, address=payload.address,
        description=payload.description, hours=payload.hours,
        instagram=payload.instagram, facebook=payload.facebook,
        linkedin=payload.linkedin, logo_url=payload.logo_url,
        provenance=payload.provenance or {},
    )
    prof_doc = profile.to_mongo()
    await db.business_profiles.insert_one(prof_doc)
    prof_doc.pop("_id", None)

    # Seed AI memory from confirmed data
    memory = AIMemory(
        tenant_id=tenant_id, business_id=biz.id,
        brand_voice=f"Warm, professional, concise. Represents {payload.name.strip()}.",
        tone="Warm & Professional",
        services=[],
        phone_numbers=[payload.phone] if payload.phone else [],
        keywords=[payload.category or ""] if payload.category else [],
        approved_claims=[payload.description] if payload.description else [],
    )
    await db.ai_memories.insert_one(memory.to_mongo())
    await db.autonomy.insert_one(Autonomy(tenant_id=tenant_id, business_id=biz.id).to_mongo())

    await audit(tenant_id, "onboarding.confirmed", actor_kind="user",
                actor_user_id=user["id"], business_id=biz.id,
                metadata={"name": biz.name})

    audit_doc = None
    if payload.run_audit:
        audit_doc = await run_audit_service(tenant_id, biz.id)
        await audit(tenant_id, "audit.initial_run", actor_kind="ai",
                    actor_user_id=user["id"], business_id=biz.id,
                    metadata={"audit_id": audit_doc["id"], "overall": audit_doc["overall_score"]})

    return {"business": biz_doc,
            "profile": prof_doc,
            "audit": audit_doc}


@app.post("/api/businesses/{business_id}/audit/run")
async def audit_run(business_id: str, user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    await admin_svc.flags_enforce(user["tenant_id"], "audit")
    doc = await run_audit_service(user["tenant_id"], business_id)
    await audit(user["tenant_id"], "audit.run", actor_kind="ai",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"audit_id": doc["id"], "overall": doc["overall_score"]})
    return {"audit": doc}


@app.get("/api/businesses/{business_id}/audit/latest")
async def audit_latest(business_id: str, user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    await admin_svc.flags_enforce(user["tenant_id"], "audit")
    doc = await db.audits.find_one(
        {"tenant_id": user["tenant_id"], "business_id": business_id}, {"_id": 0},
        sort=[("created_at", -1)],
    )
    return {"audit": doc, "section_labels": SECTION_LABELS}


@app.get("/api/audits/{audit_id}")
async def audit_get(audit_id: str, user: dict = Depends(resolve_current_user)):
    doc = await db.audits.find_one(
        {"tenant_id": user["tenant_id"], "id": audit_id}, {"_id": 0})
    if not doc:
        raise HTTPException(HTTP_404_NOT_FOUND, "Audit not found")
    return {"audit": doc, "section_labels": SECTION_LABELS}


class AuditFixPayload(BaseModel):
    issue_id: str


SENSITIVE_FIX_FIELDS = {"phone", "address", "hours", "name"}


@app.post("/api/audits/{audit_id}/fix")
async def audit_fix(audit_id: str, payload: AuditFixPayload,
                    user: dict = Depends(resolve_current_user)):
    doc = await db.audits.find_one(
        {"tenant_id": user["tenant_id"], "id": audit_id}, {"_id": 0})
    if not doc:
        raise HTTPException(HTTP_404_NOT_FOUND, "Audit not found")
    biz = await _get_business_or_403(user["tenant_id"], doc["business_id"])
    profile = await db.business_profiles.find_one({"business_id": biz["id"]}, {"_id": 0}) or {}
    memory = await db.ai_memories.find_one({"business_id": biz["id"]}, {"_id": 0}) or {}

    fix = await generate_audit_fix(doc, payload.issue_id, biz, profile, memory)
    if fix.get("error"):
        raise HTTPException(HTTP_404_NOT_FOUND, fix["error"])

    issue = next((i for i in doc["issues"] if i["id"] == payload.issue_id), {})

    # Every audit fix routes through the Approval Inbox for a single unified path.
    reason = "AI-proposed correction — review before applying."
    if issue.get("fix_field") in SENSITIVE_FIX_FIELDS or issue.get("fix_target") == "business":
        reason = "Sensitive business info (name/phone/address/hours) — human approval required."

    appr = Approval(
        tenant_id=user["tenant_id"], business_id=biz["id"],
        type="audit_fix", subject_id=payload.issue_id,
        subject_summary=f"{SECTION_LABELS.get(issue.get('section',''), issue.get('section',''))} — {issue.get('title', 'Fix')}",
        proposed_payload={
            "audit_id": audit_id,
            "issue_id": payload.issue_id,
            "current_value": fix.get("current_value", ""),
            "proposed_value": fix.get("proposed_value", ""),
            "fix_target": fix.get("fix_target"),
            "fix_field": fix.get("fix_field"),
            "section": issue.get("section"),
            "title": issue.get("title"),
            "provenance": fix.get("provenance", "AI Recommendation"),
        },
        reason=reason,
    )
    await db.approvals.insert_one(appr.to_mongo())
    await audit(user["tenant_id"], "audit.fix_proposed", actor_kind="ai",
                actor_user_id=user["id"], business_id=biz["id"],
                metadata={"issue_id": payload.issue_id, "approval_id": appr.id})
    return {"approval_id": appr.id, "fix": fix, "issue": issue}


class BulkFixPayload(BaseModel):
    audit_id: str
    only_safe: bool = True


@app.post("/api/audits/{audit_id}/fix_all")
async def audit_fix_all(audit_id: str, payload: BulkFixPayload,
                        user: dict = Depends(resolve_current_user)):
    doc = await db.audits.find_one(
        {"tenant_id": user["tenant_id"], "id": audit_id}, {"_id": 0})
    if not doc:
        raise HTTPException(HTTP_404_NOT_FOUND, "Audit not found")
    biz = await _get_business_or_403(user["tenant_id"], doc["business_id"])
    profile = await db.business_profiles.find_one({"business_id": biz["id"]}, {"_id": 0}) or {}
    memory = await db.ai_memories.find_one({"business_id": biz["id"]}, {"_id": 0}) or {}

    generated = []
    for issue in doc["issues"]:
        if not issue.get("ai_fixable"):
            continue
        if payload.only_safe and issue.get("fix_field") in SENSITIVE_FIX_FIELDS:
            continue
        fix = await generate_audit_fix(doc, issue["id"], biz, profile, memory)
        appr = Approval(
            tenant_id=user["tenant_id"], business_id=biz["id"],
            type="audit_fix", subject_id=issue["id"],
            subject_summary=f"{SECTION_LABELS.get(issue.get('section',''), '')} — {issue.get('title')}",
            proposed_payload={
                "audit_id": audit_id,
                "issue_id": issue["id"],
                "current_value": fix.get("current_value", ""),
                "proposed_value": fix.get("proposed_value", ""),
                "fix_target": fix.get("fix_target"),
                "fix_field": fix.get("fix_field"),
                "section": issue.get("section"),
                "title": issue.get("title"),
                "provenance": fix.get("provenance", "AI Recommendation"),
            },
            reason="Bulk-generated AI fix.",
        )
        await db.approvals.insert_one(appr.to_mongo())
        generated.append(appr.id)
    return {"generated": len(generated), "approval_ids": generated}


# ---------------------------------------------------------------------------
# Business profile — public info (used by Audit + Settings)
# ---------------------------------------------------------------------------

@app.get("/api/businesses/{business_id}/profile-legacy")
async def get_profile_legacy(business_id: str, user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    prof = await db.business_profiles.find_one({"business_id": business_id}, {"_id": 0})
    return {"profile": prof or {}}


# ===========================================================================
# PHASE 3 — Review Reply Protocol, Instagram Comments, Integrations per company
# ===========================================================================

@app.get("/api/businesses/{business_id}/review-protocol")
async def get_review_protocol(business_id: str, user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    proto = await get_or_create_protocol(user["tenant_id"], business_id)
    return {"protocol": proto}


class ProtocolUpdate(BaseModel):
    tone: Optional[str] = None
    reply_length: Optional[str] = None
    contact_phone: Optional[str] = None
    escalation_rules: Optional[str] = None
    autopost_ratings: Optional[list[int]] = None
    approval_required_ratings: Optional[list[int]] = None
    user_prohibited_words: Optional[list[str]] = None
    user_high_risk_keywords: Optional[list[str]] = None
    per_rating_playbook: Optional[dict] = None
    confirmed_by_user: Optional[bool] = None


@app.put("/api/businesses/{business_id}/review-protocol")
async def update_review_protocol(business_id: str, patch: ProtocolUpdate,
                                 user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    await get_or_create_protocol(user["tenant_id"], business_id)
    updates = {k: v for k, v in patch.model_dump(exclude_none=True).items()}
    updates["updated_at"] = utcnow().isoformat()
    await db.review_protocols.update_one(
        {"business_id": business_id, "tenant_id": user["tenant_id"]},
        {"$set": updates},
    )
    await audit(user["tenant_id"], "review_protocol.updated", actor_kind="user",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"fields": list(updates.keys())})
    proto = await db.review_protocols.find_one({"business_id": business_id}, {"_id": 0})
    return {"protocol": proto}


@app.post("/api/businesses/{business_id}/review-protocol/regenerate")
async def regenerate_review_protocol(business_id: str,
                                     user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    await db.review_protocols.delete_one(
        {"business_id": business_id, "tenant_id": user["tenant_id"]})
    proto = await get_or_create_protocol(user["tenant_id"], business_id)
    await audit(user["tenant_id"], "review_protocol.regenerated", actor_kind="ai",
                actor_user_id=user["id"], business_id=business_id)
    return {"protocol": proto}


# ---------- Instagram Comments ----------

@app.get("/api/businesses/{business_id}/ig-comments")
async def list_ig_comments(business_id: str, classification: Optional[str] = None,
                           status: Optional[str] = None,
                           user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    await admin_svc.flags_enforce(user["tenant_id"], "comments")
    q: dict = {"tenant_id": user["tenant_id"], "business_id": business_id}
    if classification:
        q["classification"] = classification
    if status:
        q["status"] = status
    rows = await db.ig_comments.find(q, {"_id": 0}).sort("created_at", -1).to_list(200)
    return {"comments": rows, "classes": COMMENT_CLASSES}


class CommentActionPayload(BaseModel):
    action: str  # hide | delete | flag | reply_generate


@app.post("/api/ig-comments/{comment_id}/action")
async def act_on_comment(comment_id: str, payload: CommentActionPayload,
                         user: dict = Depends(resolve_current_user)):
    comment = await db.ig_comments.find_one(
        {"tenant_id": user["tenant_id"], "id": comment_id}, {"_id": 0})
    if not comment:
        raise HTTPException(HTTP_404_NOT_FOUND, "Comment not found")
    result: dict = {}
    if payload.action == "hide":
        result = await ig_connector.hide_comment(comment_id)
    elif payload.action == "delete":
        result = await ig_connector.delete_comment(comment_id)
    elif payload.action == "flag":
        result = await ig_connector.flag_comment(comment_id)
    else:
        raise HTTPException(HTTP_400_BAD_REQUEST, "Unknown action")
    await audit(user["tenant_id"], f"comment.manual.{payload.action}",
                actor_kind="user", actor_user_id=user["id"],
                business_id=comment["business_id"],
                metadata={"comment_id": comment_id, "demo": result.get("demo", True)})
    return result


@app.post("/api/ig-comments/{comment_id}/generate_reply")
async def generate_comment_reply(comment_id: str,
                                 user: dict = Depends(resolve_current_user)):
    comment = await db.ig_comments.find_one(
        {"tenant_id": user["tenant_id"], "id": comment_id}, {"_id": 0})
    if not comment:
        raise HTTPException(HTTP_404_NOT_FOUND, "Comment not found")
    biz = await _get_business_or_403(user["tenant_id"], comment["business_id"])
    memory = await db.ai_memories.find_one({"business_id": biz["id"]}, {"_id": 0}) or {}
    autonomy_doc = await db.autonomy.find_one({"business_id": biz["id"]}, {"_id": 0}) or {}
    mod = await db.comment_moderation.find_one({"business_id": biz["id"]}, {"_id": 0}) or {}
    rules = mod.get("rules", {}) if mod else {}
    class_cfg = rules.get(comment.get("classification", "Normal"), {})
    reply_policy = class_cfg.get("reply", "ignore")
    if reply_policy == "ignore":
        return {"status": "skipped", "reason": f"reply=ignore for {comment.get('classification')}"}

    reply_text = await draft_comment_reply(comment, biz, memory)
    if not reply_text:
        return {"status": "skipped", "reason": "AI declined to reply"}

    autonomy_mode = autonomy_doc.get("review_replies", "APPROVAL")
    # AUTOPILOT allowed only when both the class rule = autopilot AND business autonomy = AUTOPILOT,
    # and the safety override finds nothing (risky topics, banned claims) in comment or reply.
    risky, risk_reasons = detect_risk(f"{comment.get('text', '')}\n{reply_text}")
    banned = contains_prohibited(reply_text, memory.get("prohibited_claims", []))
    autopilot_ok = (reply_policy == "autopilot" and autonomy_mode == "AUTOPILOT"
                    and not risky and not banned)

    if not autopilot_ok:
        appr = Approval(
            tenant_id=user["tenant_id"], business_id=biz["id"],
            type="comment_reply", subject_id=comment_id,
            subject_summary=f"{comment.get('classification', '')} from @{comment['author']}",
            proposed_payload={"reply_text": reply_text, "comment_id": comment_id,
                              "author": comment["author"],
                              "text": comment["text"],
                              "classification": comment.get("classification")},
            reason=(f"Safety override: {', '.join(risk_reasons)}" if risky else
                    f"Reply mentions a banned claim: {banned}" if banned else
                    f"Instagram comment ({comment.get('classification')}) — approval required."),
        )
        await db.approvals.insert_one(appr.to_mongo())
        await db.ig_comments.update_one(
            {"id": comment_id},
            {"$set": {"reply_status": "pending", "reply_draft": reply_text}},
        )
        await audit(user["tenant_id"], "comment.reply.drafted", actor_kind="ai",
                    actor_user_id=user["id"], business_id=biz["id"],
                    metadata={"comment_id": comment_id, "approval_id": appr.id})
        return {"status": "pending_approval", "approval_id": appr.id,
                "reply_text": reply_text}

    result = await ig_connector.reply_comment(comment_id, reply_text)
    await audit(user["tenant_id"], "comment.reply.autopublished", actor_kind="ai",
                actor_user_id=user["id"], business_id=biz["id"], autonomy_mode="AUTOPILOT",
                metadata={"comment_id": comment_id, "demo": result.get("demo", True)})
    return {"status": "published", "reply_text": reply_text,
            "demo_label": result.get("label")}


@app.get("/api/businesses/{business_id}/comment-moderation")
async def get_comment_mod(business_id: str, user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    mod = await db.comment_moderation.find_one({"business_id": business_id}, {"_id": 0})
    if not mod:
        from db import CommentModeration as CM
        doc = CM(tenant_id=user["tenant_id"], business_id=business_id).to_mongo()
        await db.comment_moderation.insert_one(doc)
        mod = await db.comment_moderation.find_one({"business_id": business_id}, {"_id": 0})
    return {"moderation": mod, "classes": COMMENT_CLASSES}


class CommentModUpdate(BaseModel):
    # Full or partial rules dict. Any class/field omitted is preserved.
    rules: Optional[dict] = None
    # Single-class shortcut (aligned with GET response fields)
    classification: Optional[str] = None
    reply: Optional[str] = None
    moderation: Optional[str] = None
    # Legacy alias support
    reply_mode: Optional[str] = None
    moderation_action: Optional[str] = None
    # Apply hide/delete/flag rules automatically to comments from a connected
    # Instagram account. Off by default: live comments are only classified.
    live_auto: Optional[bool] = None


@app.put("/api/businesses/{business_id}/comment-moderation")
async def update_comment_mod(business_id: str, patch: CommentModUpdate,
                             user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    now = utcnow().isoformat()
    existing = await db.comment_moderation.find_one(
        {"business_id": business_id, "tenant_id": user["tenant_id"]}, {"_id": 0}
    )
    if not existing:
        from db import CommentModeration as CM
        doc = CM(tenant_id=user["tenant_id"], business_id=business_id).to_mongo()
        await db.comment_moderation.insert_one(doc)
        existing = doc

    merged: dict = {**(existing.get("rules") or {})}
    changed: dict = {}

    # Bulk partial rules — deep merge, never wipe untouched classes/fields.
    if patch.rules:
        for klass, cfg in patch.rules.items():
            if not isinstance(cfg, dict):
                continue
            cur = merged.get(klass, {})
            new_cfg = {**cur}
            for field in ("reply", "moderation"):
                if field in cfg:
                    new_cfg[field] = cfg[field]
            if "reply_mode" in cfg:
                new_cfg["reply"] = cfg["reply_mode"]
            if "moderation_action" in cfg:
                new_cfg["moderation"] = cfg["moderation_action"]
            if new_cfg != cur:
                changed[klass] = new_cfg
            merged[klass] = new_cfg

    # Single-class shortcut
    if patch.classification:
        cur = merged.get(patch.classification, {})
        new_cfg = {**cur}
        reply_val = patch.reply if patch.reply is not None else patch.reply_mode
        mod_val = patch.moderation if patch.moderation is not None else patch.moderation_action
        if reply_val is not None:
            new_cfg["reply"] = reply_val
        if mod_val is not None:
            new_cfg["moderation"] = mod_val
        if new_cfg != cur:
            changed[patch.classification] = new_cfg
        merged[patch.classification] = new_cfg

    update: dict = {"rules": merged, "updated_at": now}
    if patch.live_auto is not None:
        update["live_auto"] = bool(patch.live_auto)
    await db.comment_moderation.update_one(
        {"business_id": business_id, "tenant_id": user["tenant_id"]},
        {"$set": update},
        upsert=True,
    )
    # Apply new hide/delete/flag rules to comments nobody has acted on yet.
    applied = failed = 0
    for klass, cfg in changed.items():
        if cfg.get("moderation") not in ("auto_hide", "auto_delete", "flag"):
            continue
        pending = await db.ig_comments.find(
            {"tenant_id": user["tenant_id"], "business_id": business_id,
             "classification": klass, "status": {"$in": [None, "visible"]}},
            {"_id": 0}).to_list(500)
        for c in pending:
            if c.get("source") == "instagram":
                continue  # real comments: rules apply only to new ones, and only when opted in
            try:
                r = await apply_moderation_rule(c, {"rules": merged}, user["tenant_id"],
                                                business_id, user["id"])
            except HTTPException:
                failed += 1  # e.g. Instagram refused one action; keep going
                continue
            applied += int(bool(r.get("applied")))
    await audit(user["tenant_id"], "comment_moderation.updated", actor_kind="user",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"classes_changed": list(changed.keys())})
    mod = await db.comment_moderation.find_one({"business_id": business_id}, {"_id": 0})
    return {"moderation": mod, "applied_to_existing": applied, "failed": failed}


# ---------- Per-company Integrations ----------

@app.get("/api/businesses/{business_id}/integrations")
async def get_integrations(business_id: str, user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    cards = await list_connections_service(user["tenant_id"], business_id)
    return {"integrations": cards}


@app.post("/api/businesses/{business_id}/integrations/{provider}/connect")
async def integration_connect(business_id: str, provider: str,
                              user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    if provider == "instagram":
        return {"authorization_url": await instagram_live.authorization_url(user["tenant_id"], business_id, user["id"])}
    r = await demo_connect(user["tenant_id"], business_id, provider)
    if r.get("error"):
        raise HTTPException(HTTP_400_BAD_REQUEST, r["error"])
    await audit(user["tenant_id"], "integration.connect", actor_kind="user",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"provider": provider, "demo": True})
    return r


@app.post("/api/businesses/{business_id}/integrations/{provider}/reconnect")
async def integration_reconnect(business_id: str, provider: str,
                                user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    if provider == "instagram":
        return {"authorization_url": await instagram_live.authorization_url(user["tenant_id"], business_id, user["id"])}
    await demo_disconnect(user["tenant_id"], business_id, provider)
    r = await demo_connect(user["tenant_id"], business_id, provider)
    await audit(user["tenant_id"], "integration.reconnect", actor_kind="user",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"provider": provider, "demo": True})
    return r


@app.post("/api/businesses/{business_id}/integrations/{provider}/disconnect")
async def integration_disconnect(business_id: str, provider: str,
                                 user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    if provider == "instagram":
        return await instagram_live.disconnect(user["tenant_id"], business_id)
    r = await demo_disconnect(user["tenant_id"], business_id, provider)
    await audit(user["tenant_id"], "integration.disconnect", actor_kind="user",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"provider": provider})
    return r


@app.post("/api/businesses/{business_id}/integrations/{provider}/sync")
async def integration_sync(business_id: str, provider: str,
                           user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    conn = await db.connections.find_one(
        {"tenant_id": user["tenant_id"], "business_id": business_id, "provider": provider},
        {"_id": 0, "mode": 1})
    if provider == "instagram" and (conn or {}).get("mode") == "live":
        await admin_svc.flags_enforce(user["tenant_id"], "comments")
        r = await instagram_comments.sync_comments(user["tenant_id"], business_id)
        await audit(user["tenant_id"], "integration.sync", actor_kind="user",
                    actor_user_id=user["id"], business_id=business_id,
                    metadata={"provider": provider, "new": r["new"]})
        return r
    r = await demo_sync_now(user["tenant_id"], business_id, provider)
    if r.get("error"):
        raise HTTPException(HTTP_400_BAD_REQUEST, r["error"])
    await audit(user["tenant_id"], "integration.sync", actor_kind="user",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"provider": provider, "demo": True})
    return r


# ===========================================================================
# PHASE 4 — Continuous Monitoring, Reporting Upgrade, Super Admin, Feature Flags
# ===========================================================================

# ---------- Feature flags (client-side hint) ----------

@app.get("/api/features")
async def get_features(user: dict = Depends(resolve_current_user)):
    flags = await admin_svc.get_or_create_flags(user["tenant_id"])
    return {"modules": flags["modules"],
            "is_super_admin": user.get("role") == "super_admin"}


# ---------- Continuous Monitoring / Alerts ----------

@app.post("/api/businesses/{business_id}/monitoring/run")
async def monitoring_run(business_id: str,
                         user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    await admin_svc.flags_enforce(user["tenant_id"], "monitoring")
    r = await run_monitoring(user["tenant_id"], business_id, trigger="sync")
    await audit(user["tenant_id"], "monitoring.run", actor_kind="ai",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"alerts": r.get("alerts_created", 0)})
    return r


@app.get("/api/businesses/{business_id}/alerts")
async def get_alerts(business_id: str, unread_only: bool = False, limit: int = 30,
                     user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    await admin_svc.flags_enforce(user["tenant_id"], "monitoring")
    rows = await list_alerts(user["tenant_id"], business_id,
                             limit=limit, unread_only=unread_only)
    unread = sum(1 for r in rows if not r.get("read"))
    return {"alerts": rows, "unread_count": unread}


@app.post("/api/alerts/{alert_id}/read")
async def alert_read(alert_id: str, user: dict = Depends(resolve_current_user)):
    ok = await mark_alert_read(user["tenant_id"], alert_id)
    return {"ok": ok}


# ---------- Reporting Upgrade ----------

@app.get("/api/businesses/{business_id}/reports/period")
async def get_period_report(business_id: str, period: str = "weekly",
                            user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    await admin_svc.flags_enforce(user["tenant_id"], "reports")
    if period not in PERIODS:
        raise HTTPException(HTTP_400_BAD_REQUEST, f"period must be one of {PERIODS}")
    r = await latest_period_report(user["tenant_id"], business_id, period)
    if not r:
        r = await generate_period_report(user["tenant_id"], business_id, period)
        await audit(user["tenant_id"], "reports.generated", actor_kind="ai",
                    actor_user_id=user["id"], business_id=business_id,
                    metadata={"period": period, "report_id": r["id"]})
    return {"report": r}


class GenPeriodReportPayload(BaseModel):
    period: str


@app.post("/api/businesses/{business_id}/reports/period/generate")
async def gen_period_report(business_id: str, payload: GenPeriodReportPayload,
                            user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    await admin_svc.flags_enforce(user["tenant_id"], "reports")
    if payload.period not in PERIODS:
        raise HTTPException(HTTP_400_BAD_REQUEST, "Invalid period")
    r = await generate_period_report(user["tenant_id"], business_id, payload.period)
    await audit(user["tenant_id"], "reports.generated", actor_kind="ai",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"period": payload.period, "report_id": r["id"]})
    return {"report": r}


@app.get("/api/businesses/{business_id}/reports/list")
async def list_period_reports_endpoint(business_id: str, period: Optional[str] = None,
                                       user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    await admin_svc.flags_enforce(user["tenant_id"], "reports")
    rows = await list_period_reports(user["tenant_id"], business_id, period)
    return {"reports": rows}


class AskReportPayload(BaseModel):
    question: str


@app.post("/api/reports/{report_id}/ask")
async def ask_report(report_id: str, payload: AskReportPayload,
                     user: dict = Depends(resolve_current_user)):
    doc = await db.period_reports.find_one(
        {"tenant_id": user["tenant_id"], "id": report_id}, {"_id": 0})
    if not doc:
        raise HTTPException(HTTP_404_NOT_FOUND, "Report not found")
    await admin_svc.flags_enforce(user["tenant_id"], "reports")
    biz = await _get_business_or_403(user["tenant_id"], doc["business_id"])
    ans = await ask_about_report(doc, payload.question, biz)
    await audit(user["tenant_id"], "reports.ask", actor_kind="ai",
                actor_user_id=user["id"], business_id=biz["id"],
                metadata={"report_id": report_id})
    return {"answer": ans}


@app.get("/api/reports/{report_id}/pdf")
async def report_pdf(report_id: str, user: dict = Depends(resolve_current_user)):
    doc = await db.period_reports.find_one(
        {"tenant_id": user["tenant_id"], "id": report_id}, {"_id": 0})
    if not doc:
        raise HTTPException(HTTP_404_NOT_FOUND, "Report not found")
    biz = await _get_business_or_403(user["tenant_id"], doc["business_id"])
    pdf = render_pdf(doc, biz)
    from fastapi.responses import Response as FR
    filename = f"{biz['name'].replace(' ', '_')}_{doc['period']}_report.pdf"
    await audit(user["tenant_id"], "reports.export.pdf", actor_kind="user",
                actor_user_id=user["id"], business_id=biz["id"],
                metadata={"report_id": report_id})
    return FR(content=pdf, media_type="application/pdf",
              headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/reports/{report_id}/csv")
async def report_csv(report_id: str, user: dict = Depends(resolve_current_user)):
    doc = await db.period_reports.find_one(
        {"tenant_id": user["tenant_id"], "id": report_id}, {"_id": 0})
    if not doc:
        raise HTTPException(HTTP_404_NOT_FOUND, "Report not found")
    biz = await _get_business_or_403(user["tenant_id"], doc["business_id"])
    csv_bytes = render_csv(doc, biz)
    from fastapi.responses import Response as FR
    filename = f"{biz['name'].replace(' ', '_')}_{doc['period']}_report.csv"
    await audit(user["tenant_id"], "reports.export.csv", actor_kind="user",
                actor_user_id=user["id"], business_id=biz["id"],
                metadata={"report_id": report_id})
    return FR(content=csv_bytes, media_type="text/csv",
              headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/api/businesses/{business_id}/report-schedules")
async def report_schedules_get(business_id: str,
                               user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    await admin_svc.flags_enforce(user["tenant_id"], "reports")
    return {"schedules": await list_report_schedules(user["tenant_id"], business_id),
            "demo_label": SCHEDULE_DEMO_LABEL}


class SchedulePayload(BaseModel):
    period: str
    cadence: str
    recipients: list[str] = []
    enabled: bool = False


@app.put("/api/businesses/{business_id}/report-schedules")
async def report_schedules_put(business_id: str, payload: SchedulePayload,
                               user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    await admin_svc.flags_enforce(user["tenant_id"], "reports")
    if payload.period not in PERIODS:
        raise HTTPException(HTTP_400_BAD_REQUEST, "Invalid period")
    doc = await upsert_report_schedule(user["tenant_id"], business_id,
                                        payload.period, payload.cadence,
                                        payload.recipients, payload.enabled)
    return {"schedule": doc, "demo_label": SCHEDULE_DEMO_LABEL}


# ---------- Super Admin Console ----------

@app.get("/api/admin/overview")
async def admin_overview(user: dict = Depends(resolve_current_user)):
    admin_svc.require_super_admin(user)
    return await admin_svc.platform_overview()


@app.get("/api/admin/tenants")
async def admin_tenants(user: dict = Depends(resolve_current_user)):
    admin_svc.require_super_admin(user)
    return {"tenants": await admin_svc.list_tenants()}


@app.get("/api/admin/users")
async def admin_users(user: dict = Depends(resolve_current_user)):
    admin_svc.require_super_admin(user)
    return {"users": await admin_svc.list_users()}


@app.get("/api/admin/audit-log")
async def admin_audit_log(limit: int = 100, tenant_id: Optional[str] = None,
                          actor_kind: Optional[str] = None,
                          user: dict = Depends(resolve_current_user)):
    admin_svc.require_super_admin(user)
    return {"logs": await admin_svc.global_audit_log(limit, tenant_id, actor_kind)}


@app.get("/api/admin/ai-usage")
async def admin_ai_usage(limit: int = 100, tenant_id: Optional[str] = None,
                         user: dict = Depends(resolve_current_user)):
    admin_svc.require_super_admin(user)
    return await admin_svc.ai_usage_logs(limit, tenant_id)


class FeatureFlagPayload(BaseModel):
    module: str
    enabled: bool


@app.put("/api/admin/tenants/{tenant_id}/flags")
async def admin_set_flag(tenant_id: str, payload: FeatureFlagPayload,
                         user: dict = Depends(resolve_current_user)):
    admin_svc.require_super_admin(user)
    flags = await admin_svc.set_flag(tenant_id, payload.module,
                                      payload.enabled, user["id"])
    await audit(tenant_id, "admin.flag.updated", actor_kind="user",
                actor_user_id=user["id"],
                metadata={"module": payload.module, "enabled": payload.enabled})
    return {"flags": flags}


@app.get("/api/admin/tenants/{tenant_id}/flags")
async def admin_get_flag(tenant_id: str,
                         user: dict = Depends(resolve_current_user)):
    admin_svc.require_super_admin(user)
    return {"flags": await admin_svc.get_or_create_flags(tenant_id)}


@app.get("/api/admin/modules")
async def admin_modules(user: dict = Depends(resolve_current_user)):
    admin_svc.require_super_admin(user)
    return {"modules": admin_svc.MODULES}


# ===========================================================================
# PHASE 5 — Real Discovery + Confirmation + Company Profile + Completeness
# ===========================================================================

class DiscoverPayload(BaseModel):
    name: str
    city: Optional[str] = None
    description: Optional[str] = None


@app.get("/api/discovery/providers")
async def discovery_providers(user: dict = Depends(resolve_current_user)):
    """Which lookup providers are configured (Google Places, search API)."""
    return discovery_providers_status()


@app.post("/api/discovery/search")
async def discovery_search(payload: DiscoverPayload,
                            user: dict = Depends(resolve_current_user)):
    """Detect website / GBP / Instagram / Facebook / LinkedIn / phone / address.

    Nothing persisted — the user approves fields, then calls /api/discovery/confirm.
    """
    if not payload.name.strip():
        raise HTTPException(HTTP_400_BAD_REQUEST, "Company name is required")
    result = await v2_discover(payload.name, payload.city, payload.description)
    await audit(user["tenant_id"], "discovery.search", actor_kind="ai",
                actor_user_id=user["id"],
                metadata={"name": payload.name[:60], "city": payload.city,
                          "status": result.get("status"),
                          "found": [f for f, v in result.get("fields", {}).items() if v.get("value")],
                          "candidates": len(result.get("candidates", []))})
    return result


class RefinePayload(BaseModel):
    name: str
    city: Optional[str] = None
    description: Optional[str] = None
    field: str
    exclude_urls: list[str] = []
    feedback: Optional[str] = None


@app.post("/api/discovery/refine")
async def discovery_refine(payload: RefinePayload,
                           user: dict = Depends(resolve_current_user)):
    return await v2_refine_field(payload.name, payload.city, payload.field,
                                  payload.exclude_urls, payload.feedback,
                                  payload.description)


class VerifyUrlPayload(BaseModel):
    url: str
    field: str
    name: str


@app.post("/api/discovery/verify-url")
async def discovery_verify(payload: VerifyUrlPayload,
                           user: dict = Depends(resolve_current_user)):
    return await v2_verify_url(payload.url, payload.field, payload.name)


class ConfirmPayload(BaseModel):
    name: str
    city: Optional[str] = None
    website_url: Optional[str] = None
    google_business_url: Optional[str] = None
    google_place_id: Optional[str] = None
    instagram_url: Optional[str] = None
    facebook_url: Optional[str] = None
    linkedin_url: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    business_category: Optional[str] = None
    business_description: Optional[str] = None
    logo_url: Optional[str] = None
    discovery_confidence: dict = {}
    discovery_reasons: dict = {}
    confirmed_fields: list[str] = []
    rejected_urls: list[str] = []
    start_analysis: bool = True


@app.post("/api/discovery/confirm")
async def discovery_confirm(payload: ConfirmPayload,
                             user: dict = Depends(resolve_current_user)):
    """Create a Business from the user-approved fields, then start the analysis."""
    from db import Business as BusinessModel, AIMemory
    import handles as handle_utils
    if not payload.name.strip():
        raise HTTPException(HTTP_400_BAD_REQUEST, "Business name required")
    tid = user["tenant_id"]
    now = utcnow()

    # Canonicalise approved handle URLs (strip tracking params, post links, etc.).
    # Anything that isn't a valid link for its platform is refused, never stored raw.
    def canon(field: str, url: Optional[str]) -> Optional[str]:
        if not url or not url.strip():
            return None
        n = handle_utils.normalize(field, url)
        if not n:
            raise HTTPException(HTTP_400_BAD_REQUEST, f"Invalid {field.replace('_', ' ')} link: {url[:120]}")
        if field == "google_business":
            return (n.get("original") if n.get("kind") == "maps_link" else n["url"]) or n["url"]
        return n["url"]

    import re as _re
    if payload.google_place_id and not _re.fullmatch(r"[A-Za-z0-9_\-]{10,300}", payload.google_place_id):
        raise HTTPException(HTTP_400_BAD_REQUEST, "Invalid Google place id")

    gbp_norm = handle_utils.normalize_google_business(payload.google_business_url or "") or {}
    biz = BusinessModel(
        tenant_id=tid,
        name=payload.name.strip(),
        category=payload.business_category or "General",
        website_url=canon("website", payload.website_url),
        google_business_url=canon("google_business", payload.google_business_url),
        google_place_id=payload.google_place_id or gbp_norm.get("place_id"),
        instagram_url=canon("instagram", payload.instagram_url),
        facebook_url=canon("facebook", payload.facebook_url),
        linkedin_url=canon("linkedin", payload.linkedin_url),
        phone=payload.phone,
        address=payload.address,
        city=payload.city,
        business_category=payload.business_category,
        business_description=payload.business_description,
        logo_url=payload.logo_url,
        discovery_confidence=payload.discovery_confidence,
        discovery_reasons=payload.discovery_reasons,
        confirmed_by_user=True,
        confirmed_at=now.isoformat(),
        confirmed_fields=payload.confirmed_fields or list(payload.discovery_confidence.keys()),
        rejected_urls=payload.rejected_urls or [],
    )
    if biz.instagram_url:
        biz.instagram_username = (handle_utils.normalize_instagram(biz.instagram_url) or {}).get(
            "handle") or biz.instagram_url.rstrip("/").split("/")[-1]
    await db.businesses.insert_one(biz.to_mongo())

    # Keep the legacy profile collection in sync — audit / SEO / WhatsApp read it.
    await db.business_profiles.update_one(
        {"business_id": biz.id},
        {"$set": {"business_id": biz.id, "tenant_id": tid,
                  "website": biz.website_url, "phone": biz.phone, "address": biz.address,
                  "description": biz.business_description, "instagram": biz.instagram_url,
                  "facebook": biz.facebook_url, "linkedin": biz.linkedin_url,
                  "google_business": biz.google_business_url, "logo_url": biz.logo_url,
                  "provenance": {"source": "discovery_v3", "confirmed_fields": biz.confirmed_fields},
                  "updated_at": now.isoformat()}},
        upsert=True,
    )
    if biz.address:
        await db.locations.insert_one(Location(
            tenant_id=tid, business_id=biz.id, name="Main Location",
            address=biz.address, phone=biz.phone or "").to_mongo())
    mem = AIMemory(
        tenant_id=tid, business_id=biz.id,
        brand_voice="friendly, warm, concise",
        phone_numbers=[biz.phone] if biz.phone else [],
        keywords=[k for k in (payload.business_category, payload.city) if k],
        approved_claims=[], forbidden_phrases=[],
        signature=f"— The {biz.name} team",
    )
    await db.ai_memories.insert_one(mem.to_mongo())
    if not await db.autonomy.find_one({"business_id": biz.id}):
        await db.autonomy.insert_one(Autonomy(tenant_id=tid, business_id=biz.id).to_mongo())
    await audit(tid, "discovery.confirmed", actor_kind="user",
                actor_user_id=user["id"], business_id=biz.id,
                metadata={"name": payload.name[:60],
                          "fields_confirmed": len(payload.confirmed_fields)})
    analysis = None
    if payload.start_analysis:
        analysis = await presence_svc.start_analysis(tid, biz.id, triggered_by="onboarding",
                                                     run_audit_after=True)
    business_doc = biz.to_mongo()
    business_doc.pop("_id", None)
    return {"business": business_doc,
            "analysis": {"id": analysis["id"], "status": analysis["status"]} if analysis else None}


# ---- Presence analysis (per-handle + AI) -----------------------------------

class PresenceRunPayload(BaseModel):
    run_audit: bool = False


@app.post("/api/businesses/{business_id}/presence/analyse")
async def presence_analyse(business_id: str, payload: Optional[PresenceRunPayload] = None,
                           user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    doc = await presence_svc.start_analysis(
        user["tenant_id"], business_id, triggered_by="user",
        run_audit_after=bool(payload and payload.run_audit))
    await audit(user["tenant_id"], "presence.analysis.started", actor_kind="user",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"analysis_id": doc["id"]})
    return {"analysis": doc}


@app.get("/api/businesses/{business_id}/presence/latest")
async def presence_latest(business_id: str, user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    return {"analysis": await presence_svc.latest_analysis(user["tenant_id"], business_id),
            "providers": discovery_providers_status()}


@app.get("/api/businesses/{business_id}/presence/analyses/{analysis_id}")
async def presence_get(business_id: str, analysis_id: str,
                       user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    doc = await presence_svc.get_analysis(user["tenant_id"], analysis_id)
    if not doc or doc.get("business_id") != business_id:
        raise HTTPException(HTTP_404_NOT_FOUND, "Analysis not found")
    return {"analysis": doc}


# ---- Company Profile page ------------------------------------------------

@app.get("/api/businesses/{business_id}/profile")
async def company_profile_get(business_id: str,
                              user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    return await get_company_profile(user["tenant_id"], business_id)


class UpdateFieldPayload(BaseModel):
    field: str
    value: Any


@app.put("/api/businesses/{business_id}/profile/field")
async def company_profile_update(business_id: str,
                                  payload: UpdateFieldPayload,
                                  user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    r = await update_profile_field(user["tenant_id"], business_id,
                                    payload.field, payload.value, user["id"])
    if r.get("error"):
        raise HTTPException(HTTP_400_BAD_REQUEST, r["error"])
    await audit(user["tenant_id"], "profile.field.updated",
                actor_kind="user", actor_user_id=user["id"],
                business_id=business_id,
                metadata={"field": payload.field})
    return r


class VerifyPlatformPayload(BaseModel):
    platform: str


@app.post("/api/businesses/{business_id}/profile/verify")
async def company_profile_verify(business_id: str,
                                  payload: VerifyPlatformPayload,
                                  user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    return await verify_profile_field(user["tenant_id"], business_id,
                                       payload.platform)


@app.post("/api/businesses/{business_id}/profile/rediscover")
async def company_profile_rediscover(business_id: str,
                                     user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    return await rediscover_profile(user["tenant_id"], business_id)


class AcceptChangePayload(BaseModel):
    field: str
    value: Any


@app.post("/api/businesses/{business_id}/profile/rediscover/accept")
async def company_profile_accept(business_id: str,
                                  payload: AcceptChangePayload,
                                  user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    return await accept_rediscover_change(user["tenant_id"], business_id,
                                           payload.field, payload.value)


@app.get("/api/businesses/{business_id}/profile/completeness")
async def profile_completeness_get(business_id: str,
                                    user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    return await profile_completeness(user["tenant_id"], business_id)


class FixWithAIPayload(BaseModel):
    platform: str
    item: str
    fix_kind: str
    context: dict = {}


@app.post("/api/businesses/{business_id}/profile/fix-with-ai")
async def profile_fix_with_ai(business_id: str, payload: FixWithAIPayload,
                              user: dict = Depends(resolve_current_user)):
    """Draft an AI-generated fix for a completeness item; route via Approval."""
    from db import Approval as ApprovalModel
    biz = await _get_business_or_403(user["tenant_id"], business_id)
    now = utcnow()
    memory = await db.ai_memories.find_one({"business_id": business_id}, {"_id": 0}) or {}
    draft = await draft_profile_fix(biz, memory, payload.platform, payload.item, payload.fix_kind)
    ap = ApprovalModel(
        tenant_id=user["tenant_id"], business_id=business_id,
        type="profile_fix",
        subject_id=f"{payload.platform}:{payload.fix_kind}",
        subject_summary=f"{payload.platform.title()} · {payload.item}",
        proposed_payload={"platform": payload.platform, "item": payload.item,
                           "fix_kind": payload.fix_kind,
                           "context": payload.context,
                           "proposed_value": draft["proposed_value"],
                           "draft_source": draft["source"]},
        reason=f"AI-drafted profile improvement requires human review",
        status="pending",
    )
    await db.approvals.insert_one(ap.to_mongo())
    await audit(user["tenant_id"], "profile.fix_with_ai", actor_kind="ai",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"platform": payload.platform, "item": payload.item,
                          "fix_kind": payload.fix_kind, "approval_id": ap.id})
    return {"approval": ap.to_mongo()}


# ===========================================================================
# PHASE 6 — WhatsApp Business + AI Inbox
# ===========================================================================
import whatsapp as wa
from fastapi import Request


class WaCredentialsPayload(BaseModel):
    phone_number_id: str
    business_account_id: str
    access_token: str
    display_number: Optional[str] = None
    webhook_url_hint: Optional[str] = None
    app_secret: Optional[str] = None


@app.get("/api/businesses/{business_id}/whatsapp/connection")
async def wa_connection_get(business_id: str,
                            user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    conn = await wa.get_connection_public(user["tenant_id"], business_id)
    return {"connection": conn}


@app.put("/api/businesses/{business_id}/whatsapp/connection")
async def wa_connection_save(business_id: str, payload: WaCredentialsPayload,
                             user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    if not payload.phone_number_id.strip() or not payload.access_token.strip():
        raise HTTPException(HTTP_400_BAD_REQUEST,
                             "phone_number_id and access_token are required")
    conn = await wa.save_credentials(
        user["tenant_id"], business_id,
        payload.phone_number_id.strip(),
        payload.business_account_id.strip(),
        payload.access_token.strip(),
        (payload.display_number or "").strip() or None,
        webhook_url_hint=(payload.webhook_url_hint or "").strip() or None,
        app_secret=(payload.app_secret or "").strip() or None,
    )
    await audit(user["tenant_id"], "whatsapp.credentials_saved",
                actor_kind="user", actor_user_id=user["id"],
                business_id=business_id,
                metadata={"phone_number_id": payload.phone_number_id[:6] + "***"})
    return {"connection": conn}


@app.post("/api/businesses/{business_id}/whatsapp/verify")
async def wa_verify(business_id: str,
                    user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    result = await wa.verify_connection(user["tenant_id"], business_id)
    await audit(user["tenant_id"], "whatsapp.verify_attempted",
                actor_kind="user", actor_user_id=user["id"],
                business_id=business_id,
                metadata={"ok": result.get("ok"),
                          "http_status": result.get("http_status")})
    conn = await wa.get_connection_public(user["tenant_id"], business_id)
    return {"result": result, "connection": conn}


@app.post("/api/businesses/{business_id}/whatsapp/disconnect")
async def wa_disconnect(business_id: str,
                        user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    conn = await wa.disconnect(user["tenant_id"], business_id)
    await audit(user["tenant_id"], "whatsapp.disconnected",
                actor_kind="user", actor_user_id=user["id"],
                business_id=business_id)
    return {"connection": conn}


# ---- Webhook (Meta Cloud API standard) -------------------------------------

@app.get("/api/webhooks/whatsapp/{business_id}")
async def wa_webhook_verify(business_id: str, request: Request):
    params = dict(request.query_params)
    mode = params.get("hub.mode", "")
    token = params.get("hub.verify_token", "")
    challenge = params.get("hub.challenge", "")
    challenge_response = await wa.verify_webhook_challenge(
        business_id, mode, token, challenge)
    if challenge_response is None:
        raise HTTPException(HTTP_403_FORBIDDEN, "verify_token mismatch")
    # Return the challenge as plain text — Meta requirement
    return Response(content=challenge_response, media_type="text/plain")


@app.post("/api/webhooks/whatsapp/{business_id}")
async def wa_webhook_event(business_id: str, request: Request):
    """Meta signs every webhook with the app secret (X-Hub-Signature-256).
    Unsigned or wrongly signed events are refused; without a secret we fail closed."""
    import hashlib
    import hmac
    raw = await request.body()
    secret = await wa.webhook_secret(business_id) or os.environ.get("META_APP_SECRET", "")
    if not secret:
        raise HTTPException(503, "whatsapp_app_secret_not_configured")
    sig = request.headers.get("X-Hub-Signature-256", "")
    digest = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, digest):
        raise HTTPException(HTTP_403_FORBIDDEN, "invalid signature")
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        body = {}
    r = await wa.handle_webhook_event(business_id, body)
    return r


@app.get("/api/instagram/oauth/callback")
async def instagram_oauth_callback(code: str = "", state: str = "", error: str = ""):
    from urllib.parse import quote
    base = (os.environ.get("APP_URL") or "").rstrip("/")
    if error:
        return RedirectResponse(url=f"{base}/settings?tab=integrations&instagram=cancelled",
                                status_code=303)
    try:
        await instagram_live.oauth_callback(code, state)
    except HTTPException as exc:
        reason = quote(str(exc.detail)[:80])
        return RedirectResponse(url=f"{base}/settings?tab=integrations&instagram=error&reason={reason}",
                                status_code=303)
    except Exception:
        logger.exception("instagram oauth callback failed")
        return RedirectResponse(url=f"{base}/settings?tab=integrations&instagram=error&reason=unexpected_error",
                                status_code=303)
    return RedirectResponse(url=f"{base}/settings?tab=integrations&instagram=connected",
                            status_code=303)


async def _signed_request(request: Request) -> dict:
    form = await request.form()
    payload = instagram_live.parse_signed_request(str(form.get("signed_request", "")))
    if not payload or not payload.get("user_id"):
        raise HTTPException(HTTP_400_BAD_REQUEST, "invalid signed_request")
    return payload


@app.post("/api/instagram/deauthorize")
async def instagram_deauthorize(request: Request):
    payload = await _signed_request(request)
    await instagram_live.deauthorize(payload["user_id"])
    return {"status": "ok"}


@app.get("/api/instagram/data-deletion/status")
async def instagram_data_deletion_status(code: str = ""):
    doc = await db.instagram_deletion_requests.find_one(
        {"code": code[:64]}, {"_id": 0, "status": 1, "completed_at": 1}) if code else None
    if not doc:
        raise HTTPException(HTTP_404_NOT_FOUND, "Unknown confirmation code")
    done = doc.get("completed_at")
    return {"status": doc.get("status"),
            "completed_at": done.isoformat() if hasattr(done, "isoformat") else done}


@app.post("/api/instagram/data-deletion")
async def instagram_data_deletion(request: Request):
    payload = await _signed_request(request)
    code = await instagram_live.delete_user_data(payload["user_id"])
    base = (os.environ.get("APP_URL") or "").rstrip("/")
    return {"url": f"{base}/data-deletion?code={code}", "confirmation_code": code}


@app.get("/api/businesses/{business_id}/instagram/accounts")
async def instagram_accounts(business_id: str, user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    docs = await db.instagram_accounts.find(
        {"tenant_id": user["tenant_id"], "business_id": business_id},
        {"_id": 0, "token_ciphertext": 0}).to_list(50)
    return {"accounts": docs}


# ---- Instagram webhook (Meta standard) -------------------------------------
# Paste into Meta App Dashboard: callback URL = {REACT_APP_BACKEND_URL}/api/webhooks/instagram,
# verify token = META_WEBHOOK_VERIFY_TOKEN from backend/.env.

@app.get("/api/webhooks/instagram")
async def ig_webhook_verify(request: Request):
    import hmac
    params = request.query_params
    expected = os.environ.get("META_WEBHOOK_VERIFY_TOKEN", "")
    token = params.get("hub.verify_token", "")
    if (params.get("hub.mode") != "subscribe" or not expected
            or not hmac.compare_digest(token, expected)):
        raise HTTPException(HTTP_403_FORBIDDEN, "verify_token mismatch")
    return Response(content=params.get("hub.challenge", ""), media_type="text/plain")


@app.post("/api/webhooks/instagram")
async def ig_webhook_event(request: Request):
    import hashlib
    import hmac
    raw = await request.body()
    # Fail closed if webhook authentication cannot be performed.
    secret = os.environ.get("META_APP_SECRET", "")
    if not secret:
        raise HTTPException(503, "meta_app_secret_not_configured")
    sig = request.headers.get("X-Hub-Signature-256", "")
    digest = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, digest):
        raise HTTPException(HTTP_403_FORBIDDEN, "invalid signature")
    try:
        payload = json.loads(raw or b"{}")
    except ValueError:
        payload = {"raw": raw.decode("utf-8", "replace")}
    await instagram_live.ingest_verified_webhook(payload)
    return {"status": "received"}


# ---- Threads + messages ----------------------------------------------------

@app.get("/api/businesses/{business_id}/whatsapp/threads")
async def wa_threads_list(business_id: str, status: Optional[str] = None,
                          user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    threads = await wa.list_threads(user["tenant_id"], business_id, status=status)
    return {"threads": threads}


@app.get("/api/businesses/{business_id}/whatsapp/threads/{thread_id}")
async def wa_thread_get(business_id: str, thread_id: str,
                        user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    thread = await wa.get_thread(user["tenant_id"], business_id, thread_id)
    if not thread:
        raise HTTPException(HTTP_404_NOT_FOUND, "Thread not found")
    return {"thread": thread}


class WaSimulatePayload(BaseModel):
    customer_phone: str
    customer_name: Optional[str] = None
    text: str


@app.post("/api/businesses/{business_id}/whatsapp/simulate-incoming")
async def wa_simulate_incoming(business_id: str, payload: WaSimulatePayload,
                                user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    result = await wa.process_incoming_message(
        user["tenant_id"], business_id,
        payload.customer_phone.strip(), payload.text.strip(),
        customer_name=(payload.customer_name or "").strip() or None,
        is_simulated=True,
    )
    return result


class WaStaffReplyPayload(BaseModel):
    text: str


@app.post("/api/whatsapp/threads/{thread_id}/reply")
async def wa_staff_reply(thread_id: str, payload: WaStaffReplyPayload,
                          user: dict = Depends(resolve_current_user)):
    thread = await db.wa_threads.find_one(
        {"tenant_id": user["tenant_id"], "id": thread_id}, {"_id": 0})
    if not thread:
        raise HTTPException(HTTP_404_NOT_FOUND, "Thread not found")
    result = await wa.staff_reply(
        user["tenant_id"], thread["business_id"], thread_id,
        payload.text.strip(), user["id"], user.get("name", "Staff"),
    )
    await audit(user["tenant_id"], "whatsapp.staff_reply",
                actor_kind="user", actor_user_id=user["id"],
                business_id=thread["business_id"],
                metadata={"thread_id": thread_id})
    return result


@app.post("/api/whatsapp/threads/{thread_id}/return-to-ai")
async def wa_return_to_ai_ep(thread_id: str,
                              user: dict = Depends(resolve_current_user)):
    thread = await db.wa_threads.find_one(
        {"tenant_id": user["tenant_id"], "id": thread_id}, {"_id": 0})
    if not thread:
        raise HTTPException(HTTP_404_NOT_FOUND, "Thread not found")
    r = await wa.return_to_ai(user["tenant_id"], thread["business_id"],
                               thread_id, user["id"])
    return r


@app.post("/api/whatsapp/threads/{thread_id}/resolve")
async def wa_resolve_ep(thread_id: str,
                         user: dict = Depends(resolve_current_user)):
    thread = await db.wa_threads.find_one(
        {"tenant_id": user["tenant_id"], "id": thread_id}, {"_id": 0})
    if not thread:
        raise HTTPException(HTTP_404_NOT_FOUND, "Thread not found")
    return await wa.resolve_thread(user["tenant_id"],
                                    thread["business_id"], thread_id)


# ---- Autonomy per intent ---------------------------------------------------

@app.get("/api/businesses/{business_id}/whatsapp/autonomy")
async def wa_autonomy_get(business_id: str,
                          user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    aut = await wa.get_autonomy(user["tenant_id"], business_id)
    return {"autonomy": aut}


class WaAutonomyPatch(BaseModel):
    rules: Optional[dict] = None
    # Also accept flat updates
    class Config:
        extra = "allow"


@app.put("/api/businesses/{business_id}/whatsapp/autonomy")
async def wa_autonomy_update(business_id: str, payload: dict,
                              user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    updates = payload.get("rules") if isinstance(payload.get("rules"), dict) else payload
    aut = await wa.update_autonomy(user["tenant_id"], business_id, updates or {})
    return {"autonomy": aut}


# ---- NL Rules --------------------------------------------------------------

@app.get("/api/businesses/{business_id}/whatsapp/rules")
async def wa_rules_list(business_id: str,
                        user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    return {"rules": await wa.list_rules(user["tenant_id"], business_id)}


class WaRuleParsePayload(BaseModel):
    natural_language: str


@app.post("/api/businesses/{business_id}/whatsapp/rules/parse")
async def wa_rule_parse(business_id: str, payload: WaRuleParsePayload,
                        user: dict = Depends(resolve_current_user)):
    biz = await _get_business_or_403(user["tenant_id"], business_id)
    parsed = await wa.parse_rule_nl(payload.natural_language.strip(), biz)
    return {"parsed": parsed}


class WaRuleSavePayload(BaseModel):
    parsed: dict
    enabled: bool = True


@app.post("/api/businesses/{business_id}/whatsapp/rules")
async def wa_rule_save(business_id: str, payload: WaRuleSavePayload,
                        user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    r = await wa.save_rule(user["tenant_id"], business_id, payload.parsed,
                            enabled=payload.enabled)
    await audit(user["tenant_id"], "whatsapp.rule_saved", actor_kind="user",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"rule_id": r["id"], "title": r.get("title")})
    return {"rule": r}


class WaRuleTogglePayload(BaseModel):
    enabled: bool


@app.patch("/api/whatsapp/rules/{rule_id}")
async def wa_rule_toggle(rule_id: str, payload: WaRuleTogglePayload,
                          user: dict = Depends(resolve_current_user)):
    r = await db.wa_rules.find_one(
        {"tenant_id": user["tenant_id"], "id": rule_id}, {"_id": 0})
    if not r:
        raise HTTPException(HTTP_404_NOT_FOUND, "Rule not found")
    await db.wa_rules.update_one({"id": rule_id},
                                  {"$set": {"enabled": payload.enabled}})
    return {"ok": True}


@app.delete("/api/whatsapp/rules/{rule_id}")
async def wa_rule_delete(rule_id: str,
                          user: dict = Depends(resolve_current_user)):
    r = await db.wa_rules.find_one(
        {"tenant_id": user["tenant_id"], "id": rule_id}, {"_id": 0})
    if not r:
        raise HTTPException(HTTP_404_NOT_FOUND, "Rule not found")
    await db.wa_rules.delete_one({"id": rule_id})
    return {"ok": True}


# ---- Reporting -------------------------------------------------------------

@app.get("/api/businesses/{business_id}/whatsapp/report")
async def wa_report(business_id: str, days: int = 30,
                     user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    r = await wa.whatsapp_report(user["tenant_id"], business_id,
                                   days=max(1, min(days, 90)))
    return {"report": r}


# ===========================================================================
# PHASE 7 — Real Website Crawler + Evidence-Based SEO Engine
# ===========================================================================
import seo_engine as seo
import google_svc as google_svc


class SeoScanStart(BaseModel):
    kind: str = "quick"  # quick | full
    website_url: Optional[str] = None


@app.post("/api/businesses/{business_id}/seo/scan")
async def seo_scan_start(business_id: str, payload: SeoScanStart,
                          user: dict = Depends(resolve_current_user)):
    biz = await _get_business_or_403(user["tenant_id"], business_id)
    profile = await db.business_profiles.find_one({"business_id": business_id}, {"_id": 0}) or {}
    url = (payload.website_url or biz.get("website_url")
            or profile.get("website"))
    if not url:
        raise HTTPException(HTTP_400_BAD_REQUEST,
                             "No website URL configured for this business.")
    import handles as handle_utils
    probe_target = url if url.startswith(("http://", "https://")) else f"https://{url}"
    if not await handle_utils.is_public_url(probe_target):
        raise HTTPException(HTTP_400_BAD_REQUEST,
                             "That address isn't a public website, so it can't be scanned.")
    kind = payload.kind if payload.kind in ("quick", "full") else "quick"
    scan_id = await seo.start_scan(user["tenant_id"], business_id, kind, url)
    await audit(user["tenant_id"], "seo.scan_started", actor_kind="ai",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"scan_id": scan_id, "kind": kind, "url": url})
    return {"scan_id": scan_id, "kind": kind}


@app.get("/api/businesses/{business_id}/seo/scans/{scan_id}")
async def seo_scan_get(business_id: str, scan_id: str,
                        include_pages: bool = True,
                        user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    scan = await seo.get_scan(user["tenant_id"], business_id, scan_id)
    if not scan:
        raise HTTPException(HTTP_404_NOT_FOUND, "Scan not found")
    if not include_pages:
        scan = {k: v for k, v in scan.items() if k != "pages"}
    return {"scan": scan}


@app.get("/api/businesses/{business_id}/seo/latest")
async def seo_scan_latest(business_id: str,
                           user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    latest = await seo.latest_scan(user["tenant_id"], business_id)
    prev = None
    if latest:
        prev_cur = db.seo_scans.find(
            {"tenant_id": user["tenant_id"], "business_id": business_id,
             "status": "completed", "id": {"$ne": latest["id"]}},
            {"_id": 0}).sort("started_at", -1).limit(1)
        prev_list = await prev_cur.to_list(1)
        if prev_list:
            prev = prev_list[0]
    diff = seo.diff_scans(latest or {}, prev) if latest else {"has_previous": False}
    return {"scan": latest, "diff": diff}


@app.get("/api/businesses/{business_id}/seo/scans")
async def seo_scans_list(business_id: str,
                          user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    scans = await seo.list_scans(user["tenant_id"], business_id)
    return {"scans": scans}


class SeoFixPayload(BaseModel):
    scan_id: str
    issue_id: str
    sample_url: Optional[str] = None


@app.post("/api/businesses/{business_id}/seo/fix-with-ai")
async def seo_fix_with_ai(business_id: str, payload: SeoFixPayload,
                           user: dict = Depends(resolve_current_user)):
    biz = await _get_business_or_403(user["tenant_id"], business_id)
    scan = await seo.get_scan(user["tenant_id"], business_id, payload.scan_id)
    if not scan:
        raise HTTPException(HTTP_404_NOT_FOUND, "Scan not found")
    issue = next((i for i in scan.get("issues", []) if i["id"] == payload.issue_id), None)
    if not issue:
        raise HTTPException(HTTP_404_NOT_FOUND, "Issue not found")
    sample_page = None
    target_url = payload.sample_url or (issue.get("affected_pages") or [None])[0]
    if target_url:
        sample_page = next((p for p in scan.get("pages", [])
                             if p.get("url") == target_url), None)
    memory = await db.ai_memories.find_one({"business_id": business_id}, {"_id": 0}) or {}
    fix = await seo.ai_seo_fix(issue, sample_page, biz, memory)

    # Route through Approval Inbox (type=seo_fix). Autonomy for review_replies
    # AUTOPILOT does NOT auto-apply SEO edits — SEO always needs review because
    # there is no live CMS. Applied state honestly labeled.
    ap = Approval(
        tenant_id=user["tenant_id"], business_id=business_id,
        type="seo_fix", subject_id=payload.issue_id,
        subject_summary=f"SEO · {issue.get('category', '').title()} — {issue.get('title')}",
        proposed_payload={
            "scan_id": payload.scan_id,
            "issue_id": payload.issue_id,
            "issue_title": issue.get("title"),
            "category": issue.get("category"),
            "fix_kind": issue.get("fix_kind"),
            "sample_url": target_url,
            "current": fix.get("current", ""),
            "proposed": fix.get("proposed", ""),
            "notes": fix.get("notes", ""),
            "applied_state": "Copy-paste / CMS-ready (no live CMS connection)",
        },
        reason="SEO improvement drafted by AI — human review required before applying.",
    )
    await db.approvals.insert_one(ap.to_mongo())
    await audit(user["tenant_id"], "seo.fix_with_ai", actor_kind="ai",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"scan_id": payload.scan_id, "issue_id": payload.issue_id,
                          "approval_id": ap.id, "fix_kind": issue.get("fix_kind")})
    return {"approval": ap.to_mongo(), "fix": fix}


# ---- Google Search Console + Analytics --------------------------------------

@app.get("/api/businesses/{business_id}/google/status")
async def google_status(business_id: str,
                         user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    return {"google": await google_svc.get_status_public(user["tenant_id"], business_id)}


@app.get("/api/businesses/{business_id}/google/oauth-url")
async def google_oauth_url(business_id: str, provider: str, redirect_uri: str,
                            user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    try:
        url = await google_svc.create_auth_url(user["tenant_id"], business_id, provider,
                                               redirect_uri, user.get("id"))
        return {"url": url, "configured": True}
    except ValueError as e:
        if str(e) == "google_oauth_not_configured":
            return {"configured": False,
                    "message": ("Google OAuth is not configured on this server. "
                                 "Set GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET "
                                 "environment variables (from Google Cloud Console → Credentials) "
                                 "and restart the backend.")}
        raise HTTPException(HTTP_400_BAD_REQUEST, str(e))


class GoogleExchangeCode(BaseModel):
    code: str
    state: str
    # Older clients sent these; the values stored with the state are used instead.
    provider: Optional[str] = None
    redirect_uri: Optional[str] = None


@app.post("/api/businesses/{business_id}/google/exchange-code")
async def google_exchange_code(business_id: str, payload: GoogleExchangeCode,
                                user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    rec = await google_svc.consume_state(user["tenant_id"], business_id, payload.state)
    if not rec:
        raise HTTPException(HTTP_400_BAD_REQUEST,
                            "This Google sign-in link has expired or was already used. "
                            "Click Connect again.")
    r = await google_svc.exchange_code(user["tenant_id"], business_id,
                                         rec["provider"], payload.code[:4096],
                                         rec["redirect_uri"])
    await audit(user["tenant_id"], "google.connect", actor_kind="user",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"provider": rec["provider"], "ok": bool(r.get("ok"))})
    return {"result": r, "provider": rec["provider"],
            "google": await google_svc.get_status_public(user["tenant_id"], business_id)}


@app.get("/api/businesses/{business_id}/google/insights")
async def google_insights(business_id: str, user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    gsc, ga4 = await asyncio.gather(
        google_svc.gsc_insights(user["tenant_id"], business_id),
        google_svc.ga4_insights(user["tenant_id"], business_id))
    return {"gsc": gsc, "ga4": ga4}


class GoogleSelect(BaseModel):
    value: str


@app.put("/api/businesses/{business_id}/google/{provider}/select")
async def google_select(business_id: str, provider: str, payload: GoogleSelect,
                        user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    try:
        google = await google_svc.select_source(user["tenant_id"], business_id,
                                                provider, payload.value)
    except ValueError as e:
        raise HTTPException(HTTP_400_BAD_REQUEST, str(e))
    return {"google": google}


@app.post("/api/businesses/{business_id}/google/{provider}/verify")
async def google_verify(business_id: str, provider: str,
                         user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    r = await google_svc.verify_connection(user["tenant_id"], business_id, provider)
    return {"result": r,
            "google": await google_svc.get_status_public(user["tenant_id"], business_id)}


@app.post("/api/businesses/{business_id}/google/{provider}/disconnect")
async def google_disconnect(business_id: str, provider: str,
                             user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    await google_svc.disconnect(user["tenant_id"], business_id, provider)
    return {"google": await google_svc.get_status_public(user["tenant_id"], business_id)}


# ===========================================================================
# PHASE 8 — AEO / GEO / AI Visibility / Competitors
# ===========================================================================
import visibility as vis


class CompetitorPayload(BaseModel):
    name: str
    website: Optional[str] = None
    reason: Optional[str] = None


@app.get("/api/businesses/{business_id}/competitors")
async def competitors_list(business_id: str,
                            user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    rows = await db.competitors.find(
        {"tenant_id": user["tenant_id"], "business_id": business_id},
        {"_id": 0}).sort("created_at", -1).to_list(30)
    return {"competitors": rows}


@app.post("/api/businesses/{business_id}/competitors")
async def competitors_add(business_id: str, payload: CompetitorPayload,
                           user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    now = utcnow().isoformat()
    doc = {"id": new_id("cmp"), "tenant_id": user["tenant_id"],
            "business_id": business_id, "name": payload.name.strip(),
            "website": (payload.website or "").strip() or None,
            "reason": payload.reason or "",
            "auto_suggested": False, "source": "user_added",
            "created_at": now}
    await db.competitors.insert_one(doc)
    doc.pop("_id", None)
    return {"competitor": doc}


@app.delete("/api/businesses/{business_id}/competitors/{cid}")
async def competitors_delete(business_id: str, cid: str,
                              user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    r = await db.competitors.delete_one(
        {"tenant_id": user["tenant_id"], "business_id": business_id, "id": cid})
    if r.deleted_count == 0:
        raise HTTPException(HTTP_404_NOT_FOUND, "Competitor not found")
    return {"ok": True}


@app.post("/api/businesses/{business_id}/competitors/suggest")
async def competitors_suggest(business_id: str,
                                user: dict = Depends(resolve_current_user)):
    biz = await _get_business_or_403(user["tenant_id"], business_id)
    memory = await db.ai_memories.find_one({"business_id": business_id}, {"_id": 0}) or {}
    suggested = await vis.suggest_competitors(biz, memory, count=5)
    return {"suggested": suggested}


@app.post("/api/businesses/{business_id}/competitors/analyse")
async def competitors_analyse(business_id: str,
                                user: dict = Depends(resolve_current_user)):
    biz = await _get_business_or_403(user["tenant_id"], business_id)
    memory = await db.ai_memories.find_one({"business_id": business_id}, {"_id": 0}) or {}
    profile = await db.business_profiles.find_one({"business_id": business_id}, {"_id": 0}) or {}
    # Analyse business itself against same pipeline for fair compare
    website = biz.get("website_url") or profile.get("website")
    if not website:
        raise HTTPException(HTTP_400_BAD_REQUEST,
                             "Business website not configured — cannot compare.")
    biz_analysis = await vis.analyse_competitor({
        "id": "self", "name": biz["name"], "website": website})
    comps = await db.competitors.find(
        {"tenant_id": user["tenant_id"], "business_id": business_id},
        {"_id": 0}).to_list(10)
    comp_analyses = await asyncio.gather(*[vis.analyse_competitor(c) for c in comps])
    narrative = await vis.build_competitor_comparison(biz_analysis, list(comp_analyses))
    return {"business": biz_analysis, "competitors": list(comp_analyses),
             "narrative": narrative}


class VisibilityTestPayload(BaseModel):
    queries: list[str]
    engines: Optional[list[str]] = None  # optional filter: ["openai_gpt", "gemini_flash"]


@app.post("/api/businesses/{business_id}/visibility/test")
async def visibility_test_run(business_id: str, payload: VisibilityTestPayload,
                                user: dict = Depends(resolve_current_user)):
    biz = await _get_business_or_403(user["tenant_id"], business_id)
    comps = await db.competitors.find(
        {"tenant_id": user["tenant_id"], "business_id": business_id},
        {"_id": 0}).to_list(20)
    comp_names = [c.get("name") for c in comps if c.get("name")]
    engines = vis.AI_ENGINES
    if payload.engines:
        engines = [e for e in vis.AI_ENGINES if e["key"] in payload.engines]
    probes = await vis.run_visibility_probes(biz, payload.queries, comp_names, engines)
    # Persist
    now = utcnow().isoformat()
    for p in probes:
        await db.visibility_tests.insert_one({
            "id": new_id("vt"),
            "tenant_id": user["tenant_id"],
            "business_id": business_id,
            **p,
            "created_at": now,
        })
    return {"probes": probes,
             "disclaimer": vis.AI_VISIBILITY_DISCLAIMER}


@app.get("/api/businesses/{business_id}/visibility/history")
async def visibility_history(business_id: str, limit: int = 60,
                              user: dict = Depends(resolve_current_user)):
    await _get_business_or_403(user["tenant_id"], business_id)
    rows = await db.visibility_tests.find(
        {"tenant_id": user["tenant_id"], "business_id": business_id},
        {"_id": 0}).sort("created_at", -1).limit(min(limit, 200)).to_list(200)
    return {"tests": rows, "disclaimer": vis.AI_VISIBILITY_DISCLAIMER}


class AeoAnswerPayload(BaseModel):
    scan_id: str
    question_id: str


@app.post("/api/businesses/{business_id}/aeo/generate-answer")
async def aeo_generate_answer(business_id: str, payload: AeoAnswerPayload,
                               user: dict = Depends(resolve_current_user)):
    biz = await _get_business_or_403(user["tenant_id"], business_id)
    scan = await seo.get_scan(user["tenant_id"], business_id, payload.scan_id)
    if not scan:
        raise HTTPException(HTTP_404_NOT_FOUND, "Scan not found")
    q = next((x for x in scan.get("questions", []) if x["id"] == payload.question_id), None)
    if not q:
        raise HTTPException(HTTP_404_NOT_FOUND, "Question not found")
    memory = await db.ai_memories.find_one({"business_id": business_id}, {"_id": 0}) or {}
    ans = await vis.ai_answer_content(q, biz, memory)
    # Route through Approval Inbox as aeo_fix
    ap = Approval(
        tenant_id=user["tenant_id"], business_id=business_id,
        type="aeo_fix", subject_id=payload.question_id,
        subject_summary=f"AEO answer · {q['question'][:80]}",
        proposed_payload={
            "scan_id": payload.scan_id,
            "question_id": payload.question_id,
            "question": q["question"],
            "current_coverage": q.get("coverage", {}),
            "proposed_heading": ans["suggested_heading"],
            "proposed_answer": ans["answer"],
            "applied_state": "Copy-paste / CMS-ready (no live CMS connection)",
        },
        reason=f"AI-drafted answer for AEO question '{q['question'][:80]}'",
    )
    await db.approvals.insert_one(ap.to_mongo())
    await audit(user["tenant_id"], "aeo.generate_answer", actor_kind="ai",
                actor_user_id=user["id"], business_id=business_id,
                metadata={"scan_id": payload.scan_id,
                          "question_id": payload.question_id,
                          "approval_id": ap.id})
    return {"answer": ans, "approval": ap.to_mongo()}

