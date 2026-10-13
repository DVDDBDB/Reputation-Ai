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
    # Phase 5 — company profile fields (all optional; per-field confidence
    # tracked in discovery_confidence + discovery_reasons dicts)
    website_url: Optional[str] = None
    google_business_url: Optional[str] = None
    google_place_id: Optional[str] = None
    instagram_url: Optional[str] = None
    instagram_username: Optional[str] = None
    facebook_url: Optional[str] = None
    linkedin_url: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    country: Optional[str] = None
    business_category: Optional[str] = None
    business_description: Optional[str] = None
    logo_url: Optional[str] = None
    discovery_confidence: dict = Field(default_factory=dict)
    discovery_reasons: dict = Field(default_factory=dict)
    confirmed_by_user: bool = False
    confirmed_at: Optional[str] = None
    confirmed_fields: list = Field(default_factory=list)
    last_verified_at: dict = Field(default_factory=dict)
    rejected_urls: list = Field(default_factory=list)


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


class AuditIssue(MongoModel):
    id: str = Field(default_factory=lambda: new_id("iss"))
    section: str  # website, seo, gbp, gmaps, aeo, geo, ai_search, instagram, facebook, linkedin, reviews, content
    title: str
    severity: str = "medium"  # low | medium | high | critical
    status: str = "Needs Improvement"  # Good | Needs Improvement | Critical
    what_good: str = ""
    what_missing: str = ""
    what_incorrect: str = ""
    why_matters: str = ""
    recommended_correction: str = ""
    ai_fixable: bool = False
    fix_target: str = "copy_paste"  # memory | business | copy_paste
    fix_field: Optional[str] = None  # e.g. "description", "brand_voice"
    current_value: str = ""
    provenance: str = "AI Analysis"  # Live Connected Data | Publicly Discovered Data | AI Analysis | AI Recommendation


class Audit(MongoModel):
    id: str = Field(default_factory=lambda: new_id("audit"))
    tenant_id: str
    business_id: str
    overall_score: int = 0
    section_scores: dict = Field(default_factory=dict)  # {section: {score, status}}
    issues: list[dict] = Field(default_factory=list)  # AuditIssue dicts
    action_plan: list[dict] = Field(default_factory=list)  # [{issue_id, title, impact, action_kind, action_label}]
    website_meta: dict = Field(default_factory=dict)
    provenance_summary: dict = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utcnow)


class BusinessProfile(MongoModel):
    """Discovered/confirmed public info about a business (website, socials, hours, etc.)."""
    business_id: str
    tenant_id: str
    website: Optional[str] = None
    phone: Optional[str] = None
    address: Optional[str] = None
    description: Optional[str] = None
    hours: Optional[str] = None
    instagram: Optional[str] = None
    facebook: Optional[str] = None
    linkedin: Optional[str] = None
    logo_url: Optional[str] = None
    gbp_present: bool = False
    provenance: dict = Field(default_factory=dict)  # {field: "Publicly Discovered Data" | "AI Analysis"}
    updated_at: datetime = Field(default_factory=utcnow)


class ReviewProtocol(MongoModel):
    """Per-business Review Reply Protocol (auto-generated by AI, editable)."""
    id: str = Field(default_factory=lambda: new_id("proto"))
    business_id: str
    tenant_id: str
    tone: str = "Warm & Professional"
    reply_length: str = "medium"  # short | medium | long
    contact_phone: Optional[str] = None
    escalation_rules: str = ""
    autopost_ratings: list[int] = Field(default_factory=lambda: [4, 5])  # ratings that may autopilot
    approval_required_ratings: list[int] = Field(default_factory=lambda: [1])
    user_prohibited_words: list[str] = Field(default_factory=list)
    user_high_risk_keywords: list[str] = Field(default_factory=list)
    per_rating_playbook: dict = Field(default_factory=dict)  # {"5": "...", "1": "..."}
    generated_by_ai: bool = True
    confirmed_by_user: bool = False
    updated_at: datetime = Field(default_factory=utcnow)


class IgComment(MongoModel):
    """Instagram (demo) comment on a post."""
    id: str = Field(default_factory=lambda: new_id("igc"))
    tenant_id: str
    business_id: str
    post_id: str  # demo post reference
    post_caption: str = ""
    author: str
    author_avatar: Optional[str] = None
    text: str
    created_at: datetime = Field(default_factory=utcnow)
    # AI-analysis fields
    classification: Optional[str] = None
    # Normal | Positive | Question | Complaint | Spam | Abusive |
    # Hate-harassment | Sexual-inappropriate | Irrelevant-promotion
    sentiment: Optional[str] = None
    confidence: float = 0.0
    analysed: bool = False
    # Moderation state
    status: str = "visible"  # visible | flagged | hidden | deleted
    demo_action_note: Optional[str] = None
    # Reply state
    reply_status: str = "none"  # none | draft | pending | published
    reply_draft: Optional[str] = None
    published_reply: Optional[str] = None


class CommentModeration(MongoModel):
    """Per-business per-class moderation configuration."""
    business_id: str
    tenant_id: str
    rules: dict = Field(default_factory=lambda: {
        "Normal": {"reply": "ignore", "moderation": "ignore"},
        "Positive": {"reply": "approval", "moderation": "ignore"},
        "Question": {"reply": "approval", "moderation": "ignore"},
        "Complaint": {"reply": "approval", "moderation": "flag"},
        "Spam": {"reply": "ignore", "moderation": "auto_hide"},
        "Abusive": {"reply": "ignore", "moderation": "auto_hide"},
        "Hate-harassment": {"reply": "ignore", "moderation": "auto_delete"},
        "Sexual-inappropriate": {"reply": "ignore", "moderation": "auto_delete"},
        "Irrelevant-promotion": {"reply": "ignore", "moderation": "auto_hide"},
    })
    # Apply the rules automatically to comments from a connected Instagram account.
    live_auto: bool = False
    updated_at: datetime = Field(default_factory=utcnow)


class Alert(MongoModel):
    """Continuous monitoring alert — AI explanation of a detected change."""
    id: str = Field(default_factory=lambda: new_id("alert"))
    tenant_id: str
    business_id: str
    kind: str  # rating_drop | rating_up | new_reviews | visibility_drop |
               # engagement_negative | complaints_up
    severity: str = "medium"  # low | medium | high | critical
    metric: str
    previous_value: Any = None
    current_value: Any = None
    delta: Any = None
    title: str
    what_changed: str = ""
    why: str = ""
    actions: list[str] = Field(default_factory=list)
    can_ai_fix: bool = False
    action_target: str = "none"  # reputation | approvals | audit | reports | ai_manager | none
    action_label: str = "Mark as read"
    trigger: str = "sync"  # sync | schedule | manual
    read: bool = False
    read_at: Optional[str] = None
    created_at: datetime = Field(default_factory=utcnow)


class MonitoringSnapshot(MongoModel):
    """Per-business KPI snapshot for continuous change detection."""
    id: str = Field(default_factory=lambda: new_id("snap"))
    tenant_id: str
    business_id: str
    metrics: dict = Field(default_factory=dict)
    trigger: str = "sync"
    created_at: datetime = Field(default_factory=utcnow)


class PeriodReport(MongoModel):
    """AI-authored Daily/Weekly/Monthly report."""
    id: str = Field(default_factory=lambda: new_id("prep"))
    tenant_id: str
    business_id: str
    period: str  # daily | weekly | monthly
    period_label: str = ""
    window_start: str = ""
    window_end: str = ""
    metrics: dict = Field(default_factory=dict)
    what_happened: str = ""
    why: str = ""
    needs_attention: str = ""
    what_improved: str = ""
    what_next: str = ""
    generated_at: datetime = Field(default_factory=utcnow)


class ReportSchedule(MongoModel):
    """Per-business report schedule config (awaiting live provider)."""
    id: str = Field(default_factory=lambda: new_id("sched"))
    tenant_id: str
    business_id: str
    period: str
    cadence: str = "weekly_monday_09"
    recipients: list[str] = Field(default_factory=list)
    enabled: bool = False
    updated_at: str = Field(default_factory=lambda: utcnow().isoformat())


class FeatureFlags(MongoModel):
    """Per-tenant module toggles controlled by the super admin."""
    id: str = Field(default_factory=lambda: new_id("flag"))
    tenant_id: str
    modules: dict = Field(default_factory=dict)  # {module_key: bool}
    updated_by: Optional[str] = None
    updated_at: str = Field(default_factory=lambda: utcnow().isoformat())


class Connection(MongoModel):
    """Per-business per-provider integration connection state."""
    id: str = Field(default_factory=lambda: new_id("conn"))
    tenant_id: str
    business_id: str
    provider: str  # google_business_profile | google_analytics | google_search_console |
                   # instagram | facebook | linkedin | whatsapp | website_cms
    status: str = "not_connected"  # not_connected | connected | error
    mode: str = "off"  # off | demo | live
    account_name: Optional[str] = None
    permissions: list[str] = Field(default_factory=list)
    last_sync_at: Optional[datetime] = None
    connected_at: Optional[datetime] = None
    label: Optional[str] = None
    updated_at: datetime = Field(default_factory=utcnow)


# --- Phase 6 — WhatsApp integration models -------------------------------

class WhatsappConnection(MongoModel):
    id: str = Field(default_factory=lambda: new_id("wac"))
    tenant_id: str
    business_id: str
    phone_number_id: str = ""
    business_account_id: str = ""
    access_token_encrypted: str = ""
    access_token_last4: str = ""
    display_number: Optional[str] = None
    verify_token: str = ""
    webhook_url_hint: Optional[str] = None
    status: str = "not_connected"  # not_connected | connected | error
    mode: str = "simulation"  # simulation | live
    verified_at: Optional[str] = None
    verification_error: Optional[str] = None
    meta_display_phone_number: Optional[str] = None
    meta_quality_rating: Optional[str] = None
    created_at: str = Field(default_factory=lambda: utcnow().isoformat())
    updated_at: str = Field(default_factory=lambda: utcnow().isoformat())


class WhatsappThread(MongoModel):
    id: str = Field(default_factory=lambda: new_id("wat"))
    tenant_id: str
    business_id: str
    customer_phone: str
    customer_name: Optional[str] = None
    status: str = "ai_handling"  # ai_handling | waiting_for_staff | human_handling | resolved
    last_intent: Optional[str] = None
    last_language: Optional[str] = "en"
    last_message_at: str = Field(default_factory=lambda: utcnow().isoformat())
    last_preview: str = ""
    unread_count: int = 0
    is_simulated: bool = True
    assigned_to: Optional[str] = None
    created_at: str = Field(default_factory=lambda: utcnow().isoformat())
    updated_at: str = Field(default_factory=lambda: utcnow().isoformat())


class WhatsappMessage(MongoModel):
    id: str = Field(default_factory=lambda: new_id("wam"))
    tenant_id: str
    business_id: str
    thread_id: str
    direction: str  # in | out
    author: str  # customer | ai | staff | system
    author_name: Optional[str] = None
    text: str
    language: Optional[str] = None
    intent: Optional[str] = None
    sentiment: Optional[str] = None
    urgency: Optional[str] = None
    is_handover_request: bool = False
    is_medical_advice: bool = False
    autonomy_action: Optional[str] = None
    approval_id: Optional[str] = None
    delivered: bool = False
    delivery_note: Optional[str] = None
    is_simulated: bool = True
    created_at: str = Field(default_factory=lambda: utcnow().isoformat())


class WhatsappRule(MongoModel):
    id: str = Field(default_factory=lambda: new_id("war"))
    tenant_id: str
    business_id: str
    natural_language: str = ""
    title: str = ""
    trigger: dict = Field(default_factory=dict)
    action: dict = Field(default_factory=dict)
    confidence: float = 0.5
    enabled: bool = True
    created_at: str = Field(default_factory=lambda: utcnow().isoformat())


class WhatsappAutonomy(MongoModel):
    id: str = Field(default_factory=lambda: new_id("waa"))
    tenant_id: str
    business_id: str
    rules: dict = Field(default_factory=dict)
    updated_at: str = Field(default_factory=lambda: utcnow().isoformat())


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
    await db.audits.create_index([("tenant_id", 1), ("business_id", 1), ("created_at", -1)])
    await db.presence_analyses.create_index([("tenant_id", 1), ("business_id", 1), ("created_at", -1)])
    await db.presence_analyses.create_index("id", unique=True)
    await db.business_profiles.create_index("business_id", unique=True)
    await db.review_protocols.create_index("business_id", unique=True)
    await db.ig_comments.create_index([("tenant_id", 1), ("business_id", 1), ("created_at", -1)])
    await db.comment_moderation.create_index("business_id", unique=True)
    # One row per real Instagram comment, even when a webhook and a sync race.
    await db.ig_comments.create_index(
        [("tenant_id", 1), ("business_id", 1), ("ig_comment_id", 1)], unique=True,
        partialFilterExpression={"ig_comment_id": {"$type": "string"}})
    await db.google_oauth_states.create_index("expires_at", expireAfterSeconds=0)
    await db.google_oauth_states.create_index("state_hash", unique=True)
    await db.instagram_accounts.create_index("app_scoped_id")
    await db.instagram_deletion_requests.create_index("code", unique=True)
    await db.instagram_oauth_states.create_index("expires_at", expireAfterSeconds=0)
    await db.instagram_oauth_states.create_index("state_hash", unique=True)
    await db.instagram_accounts.create_index([("account_id", 1), ("status", 1)])
    await db.instagram_webhook_events.create_index(
        [("tenant_id", 1), ("business_id", 1), ("digest", 1)], unique=True)
    await db.connections.create_index([("business_id", 1), ("provider", 1)], unique=True)
    await db.alerts.create_index([("tenant_id", 1), ("business_id", 1), ("created_at", -1)])
    await db.monitoring_snapshots.create_index([("business_id", 1), ("created_at", -1)])
    await db.period_reports.create_index([("business_id", 1), ("period", 1), ("generated_at", -1)])
    await db.report_schedules.create_index([("business_id", 1), ("period", 1)], unique=True)
    await db.feature_flags.create_index("tenant_id", unique=True)
    # Phase 6 — WhatsApp
    await db.wa_connections.create_index([("tenant_id", 1), ("business_id", 1)], unique=True)
    await db.wa_threads.create_index([("tenant_id", 1), ("business_id", 1), ("last_message_at", -1)])
    await db.wa_threads.create_index([("business_id", 1), ("customer_phone", 1)])
    await db.wa_messages.create_index([("thread_id", 1), ("created_at", 1)])
    await db.wa_rules.create_index([("tenant_id", 1), ("business_id", 1), ("created_at", -1)])
    await db.wa_autonomy.create_index([("tenant_id", 1), ("business_id", 1)], unique=True)
    # Phase 7 — SEO scans + Google connections
    await db.seo_scans.create_index([("tenant_id", 1), ("business_id", 1), ("started_at", -1)])
    await db.seo_scans.create_index("id", unique=True)
    await db.google_connections.create_index(
        [("tenant_id", 1), ("business_id", 1), ("provider", 1)], unique=True)
    # Phase 8 — competitors + AI visibility tests
    await db.competitors.create_index([("tenant_id", 1), ("business_id", 1), ("created_at", -1)])
    await db.competitors.create_index("id", unique=True)
    await db.visibility_tests.create_index([("tenant_id", 1), ("business_id", 1), ("created_at", -1)])
