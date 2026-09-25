"""MongoDB connection + shared Pydantic models."""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, ConfigDict, Field

load_dotenv(Path(__file__).parent / ".env")

_client = AsyncIOMotorClient(os.environ["MONGO_URL"])
db = _client[os.environ["DB_NAME"]]


def new_id(prefix: str = "id") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


class MongoModel(BaseModel):
    """Base model that safely serialises to Mongo (datetime → iso str)."""

    model_config = ConfigDict(extra="ignore")

    def to_mongo(self) -> dict[str, Any]:
        doc = self.model_dump()
        for k, v in list(doc.items()):
            if isinstance(v, datetime):
                doc[k] = v.isoformat()
        return doc


# --- Domain models -----------------------------------------------------------

class Tenant(MongoModel):
    id: str = Field(default_factory=lambda: new_id("tenant"))
    name: str
    plan: str = "demo"
    created_at: datetime = Field(default_factory=utcnow)


class Business(MongoModel):
    id: str = Field(default_factory=lambda: new_id("biz"))
    tenant_id: str
    name: str
    category: str
    created_at: datetime = Field(default_factory=utcnow)


class Location(MongoModel):
    id: str = Field(default_factory=lambda: new_id("loc"))
    tenant_id: str
    business_id: str
    name: str
    address: str
    phone: str
    created_at: datetime = Field(default_factory=utcnow)


class User(MongoModel):
    id: str = Field(default_factory=lambda: new_id("user"))
    email: str
    name: str
    picture: Optional[str] = None
    password_hash: Optional[str] = None  # None if Google-only
    tenant_id: str
    role: str = "owner"  # owner | staff
    auth_providers: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utcnow)


class Session(MongoModel):
    id: str = Field(default_factory=lambda: new_id("sess"))
    session_token: str
    user_id: str
    tenant_id: str
    provider: str  # "password" | "google"
    expires_at: datetime
    created_at: datetime = Field(default_factory=utcnow)


class AIMemory(MongoModel):
    """Per-business AI memory profile (single doc per business)."""
    business_id: str
    tenant_id: str
    brand_voice: str = "Warm, professional, concise."
    services: list[str] = Field(default_factory=list)
    tone: str = "Warm & Professional"
    language: str = "en"
    phone_numbers: list[str] = Field(default_factory=list)
    competitors: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    business_goals: list[str] = Field(default_factory=list)
    approved_claims: list[str] = Field(default_factory=list)
    prohibited_claims: list[str] = Field(default_factory=list)
    review_response_style: str = "Empathetic, factual, action-oriented."
    updated_at: datetime = Field(default_factory=utcnow)


class Autonomy(MongoModel):
    """Autonomy modes per business."""
    business_id: str
    tenant_id: str
    review_replies: str = "APPROVAL"  # SUGGEST | APPROVAL | AUTOPILOT
    complaints: str = "AUTOPILOT"
    reports: str = "AUTOPILOT"
    memory_updates: str = "APPROVAL"


class Review(MongoModel):
    id: str = Field(default_factory=lambda: new_id("rev"))
    tenant_id: str
    business_id: str
    location_id: str
    source: str = "google"
    reviewer_name: str
    reviewer_avatar: Optional[str] = None
    rating: int
    text: str
    created_at: datetime = Field(default_factory=utcnow)
    # AI-analysis fields (nullable until analysed)
    sentiment: Optional[str] = None  # positive | neutral | negative
    complaint_category: Optional[str] = None
    positive_category: Optional[str] = None
    severity: Optional[str] = None  # low | medium | high | critical
    urgency: Optional[str] = None  # low | medium | high
    risk_flag: bool = False  # legal / medical / privacy risk
    risk_reasons: list[str] = Field(default_factory=list)
    analysed: bool = False
    reply_status: str = "unreplied"  # unreplied | draft | pending | published
    reply_draft: Optional[str] = None
    published_reply: Optional[str] = None
    published_at: Optional[datetime] = None


class Complaint(MongoModel):
    id: str = Field(default_factory=lambda: new_id("comp"))
    tenant_id: str
    business_id: str
    location_id: str
    source_review_id: Optional[str] = None
    title: str
    category: str
    severity: str
    urgency: str
    status: str = "open"  # open | in_progress | resolved
    suggested_response: str
    assigned_to: Optional[str] = None
    created_at: datetime = Field(default_factory=utcnow)


class KPIPoint(MongoModel):
    id: str = Field(default_factory=lambda: new_id("kpi"))
    tenant_id: str
    business_id: str
    week_start: str  # ISO date
    rating: float
    review_count: int
    sentiment_score: float  # -1..1
    visibility_score: int  # 0..100


class Approval(MongoModel):
    id: str = Field(default_factory=lambda: new_id("appr"))
    tenant_id: str
    business_id: str
    type: str  # review_reply | complaint_response | memory_update | report_publish
    subject_id: str  # e.g., review_id
    subject_summary: str  # short description shown in UI
    proposed_payload: dict = Field(default_factory=dict)
    reason: str  # why approval is required
    status: str = "pending"  # pending | approved | rejected | edited | stale
    created_at: datetime = Field(default_factory=utcnow)
    resolved_at: Optional[datetime] = None
    resolver_user_id: Optional[str] = None


class AuditLog(MongoModel):
    id: str = Field(default_factory=lambda: new_id("audit"))
    tenant_id: str
    business_id: Optional[str] = None
    actor_user_id: Optional[str] = None
    actor_kind: str = "user"  # user | ai | system
    action: str
    autonomy_mode: Optional[str] = None
    metadata: dict = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utcnow)


class ChatMessage(MongoModel):
    id: str = Field(default_factory=lambda: new_id("msg"))
    tenant_id: str
    business_id: str
    user_id: str
    session_id: str
    role: str  # user | assistant | tool
    content: str = ""
    tool_calls: list[dict] = Field(default_factory=list)
    tool_call_id: Optional[str] = None
    tool_name: Optional[str] = None
    action_cards: list[dict] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utcnow)


class Briefing(MongoModel):
    id: str = Field(default_factory=lambda: new_id("brief"))
    tenant_id: str
    business_id: str
    for_date: str  # ISO date
    headline: str
    narrative: str
    highlights: list[str] = Field(default_factory=list)
    recommendations: list[dict] = Field(default_factory=list)
    generated_at: datetime = Field(default_factory=utcnow)


class WeeklyReport(MongoModel):
    id: str = Field(default_factory=lambda: new_id("rep"))
    tenant_id: str
    business_id: str
    week_start: str
    what_happened: str
    why: str
    needs_attention: str
    what_improved: str
    what_next: str
    generated_at: datetime = Field(default_factory=utcnow)


async def ensure_indexes() -> None:
    await db.users.create_index("email", unique=True)
    await db.users.create_index("id", unique=True)
    await db.sessions.create_index("session_token", unique=True)
    await db.sessions.create_index("user_id")
    await db.tenants.create_index("id", unique=True)
    await db.businesses.create_index([("tenant_id", 1), ("id", 1)])
    await db.locations.create_index([("tenant_id", 1), ("business_id", 1)])
    await db.reviews.create_index([("tenant_id", 1), ("business_id", 1), ("created_at", -1)])
    await db.complaints.create_index([("tenant_id", 1), ("business_id", 1)])
    await db.approvals.create_index([("tenant_id", 1), ("business_id", 1), ("status", 1)])
    await db.kpi_points.create_index([("business_id", 1), ("week_start", 1)])
    await db.ai_memories.create_index("business_id", unique=True)
    await db.autonomy.create_index("business_id", unique=True)
    await db.audit_logs.create_index([("tenant_id", 1), ("created_at", -1)])
    await db.chat_messages.create_index([("tenant_id", 1), ("business_id", 1), ("created_at", 1)])
    await db.briefings.create_index([("business_id", 1), ("for_date", 1)])
    await db.weekly_reports.create_index([("business_id", 1), ("week_start", 1)])
