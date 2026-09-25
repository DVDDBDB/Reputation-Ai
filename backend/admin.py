"""Super Admin Console backend.

Strict privacy boundary: metadata-only. Never returns raw review text,
AI memory content, or comment bodies. Aggregates counts / labels only.
"""
from __future__ import annotations

import logging
from typing import Optional

from fastapi import HTTPException

from db import FeatureFlags, db, new_id, utcnow

logger = logging.getLogger("locallift.admin")


# All modules that can be toggled per tenant.
MODULES = [
    "reputation",
    "comments",
    "audit",
    "reports",
    "ai_manager",
    "approvals",
    "monitoring",
    "integrations",
]

DEFAULT_FLAGS = {m: True for m in MODULES}


def require_super_admin(user: dict) -> None:
    if user.get("role") != "super_admin":
        raise HTTPException(status_code=403, detail="Super admin required")


async def get_or_create_flags(tenant_id: str) -> dict:
    doc = await db.feature_flags.find_one({"tenant_id": tenant_id}, {"_id": 0})
    if doc:
        # Fill any missing modules with default True
        modules = {**DEFAULT_FLAGS, **(doc.get("modules") or {})}
        return {**doc, "modules": modules}
    ff = FeatureFlags(tenant_id=tenant_id, modules=dict(DEFAULT_FLAGS))
    await db.feature_flags.insert_one(ff.to_mongo())
    return ff.to_mongo()


async def flags_enforce(tenant_id: str, module: str) -> None:
    """Raise HTTP 403 if a module is disabled for a tenant."""
    if module not in MODULES:
        return
    flags = await get_or_create_flags(tenant_id)
    if flags["modules"].get(module, True) is False:
        raise HTTPException(
            status_code=403,
            detail=f"Module '{module}' is disabled for this tenant by an administrator.",
        )


async def set_flag(tenant_id: str, module: str, enabled: bool,
                   actor_user_id: Optional[str]) -> dict:
    if module not in MODULES:
        raise HTTPException(400, f"Unknown module: {module}")
    flags = await get_or_create_flags(tenant_id)
    flags["modules"][module] = bool(enabled)
    await db.feature_flags.update_one(
        {"tenant_id": tenant_id},
        {"$set": {"modules": flags["modules"],
                  "updated_at": utcnow().isoformat(),
                  "updated_by": actor_user_id}},
        upsert=True,
    )
    return flags


# ---------------------------------------------------------------------------
# Aggregations (metadata-only)
# ---------------------------------------------------------------------------

async def platform_overview() -> dict:
    tenants = await db.tenants.count_documents({})
    users = await db.users.count_documents({})
    businesses = await db.businesses.count_documents({})
    total_reviews = await db.reviews.count_documents({})
    total_comments = await db.ig_comments.count_documents({})
    audits = await db.audits.count_documents({})
    approvals_pending = await db.approvals.count_documents({"status": "pending"})
    alerts_open = await db.alerts.count_documents({"read": False})

    # AI usage counts (metadata-only)
    ai_chat_msgs = await db.chat_messages.count_documents({"role": "assistant"})
    ai_audit_logs = await db.audit_logs.count_documents({"actor_kind": "ai"})

    return {
        "tenants": tenants,
        "users": users,
        "businesses": businesses,
        "total_reviews": total_reviews,
        "total_comments": total_comments,
        "audits_run": audits,
        "approvals_pending": approvals_pending,
        "alerts_open": alerts_open,
        "ai_chat_messages": ai_chat_msgs,
        "ai_activity_logs": ai_audit_logs,
    }


async def list_tenants() -> list[dict]:
    tenants = await db.tenants.find({}, {"_id": 0}).sort("created_at", -1).to_list(500)
    out = []
    for t in tenants:
        user_count = await db.users.count_documents({"tenant_id": t["id"]})
        biz_count = await db.businesses.count_documents({"tenant_id": t["id"]})
        review_count = await db.reviews.count_documents({"tenant_id": t["id"]})
        flags = await get_or_create_flags(t["id"])
        out.append({
            "id": t["id"],
            "name": t["name"],
            "plan": t.get("plan"),
            "created_at": t.get("created_at"),
            "user_count": user_count,
            "business_count": biz_count,
            "review_count": review_count,
            "modules": flags["modules"],
        })
    return out


async def list_users() -> list[dict]:
    users = await db.users.find({}, {"_id": 0}).sort("created_at", -1).to_list(500)
    tenant_map: dict[str, str] = {}
    for u in users:
        tid = u["tenant_id"]
        if tid not in tenant_map:
            t = await db.tenants.find_one({"id": tid}, {"_id": 0})
            tenant_map[tid] = (t or {}).get("name", "—")
    return [
        {
            "id": u["id"],
            "email": u["email"],
            "name": u["name"],
            "role": u.get("role", "owner"),
            "tenant_id": u["tenant_id"],
            "tenant_name": tenant_map.get(u["tenant_id"], "—"),
            "auth_providers": u.get("auth_providers", []),
            "created_at": u.get("created_at"),
        }
        for u in users
    ]


async def global_audit_log(limit: int = 100,
                           tenant_id: Optional[str] = None,
                           actor_kind: Optional[str] = None) -> list[dict]:
    q: dict = {}
    if tenant_id:
        q["tenant_id"] = tenant_id
    if actor_kind:
        q["actor_kind"] = actor_kind
    rows = await db.audit_logs.find(q, {"_id": 0}).sort(
        "created_at", -1).limit(min(limit, 500)).to_list(min(limit, 500))
    # Sanitise metadata — strip any potentially raw content fields
    sensitive_keys = {"reply_text", "text", "content", "raw", "review_text",
                      "body", "comment_text", "question", "message"}
    for r in rows:
        md = r.get("metadata") or {}
        r["metadata"] = {
            k: (v if k not in sensitive_keys else "[redacted — metadata only]")
            for k, v in md.items()
        }
    return rows


async def ai_usage_logs(limit: int = 100,
                       tenant_id: Optional[str] = None) -> list[dict]:
    q: dict = {"actor_kind": "ai"}
    if tenant_id:
        q["tenant_id"] = tenant_id
    rows = await db.audit_logs.find(q, {"_id": 0}).sort(
        "created_at", -1).limit(min(limit, 500)).to_list(min(limit, 500))
    # Aggregate action counts
    buckets: dict[str, int] = {}
    for r in rows:
        buckets[r["action"]] = buckets.get(r["action"], 0) + 1
    # Metadata-only rows
    for r in rows:
        r["metadata_summary"] = {
            "keys": list((r.get("metadata") or {}).keys()),
        }
        r.pop("metadata", None)
    return {
        "action_counts": [{"action": k, "count": v}
                          for k, v in sorted(buckets.items(), key=lambda kv: -kv[1])],
        "recent": rows,
    }
