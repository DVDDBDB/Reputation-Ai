"""Per-company Integrations: unified card model with realistic Connect / Sync
Now demo behaviour, honestly labelled.
"""
from __future__ import annotations

from typing import Optional

from db import Connection, db, new_id, utcnow


PROVIDERS = [
    ("google_business_profile", "Google Business Profile",
     ["Read reviews", "Post replies", "Read business info"]),
    ("google_analytics", "Google Analytics",
     ["Read metrics", "Read events"]),
    ("google_search_console", "Google Search Console",
     ["Read queries", "Read pages", "Read crawl status"]),
    ("instagram", "Instagram",
     ["Read comments", "Reply comments", "Hide/delete comments"]),
    ("facebook", "Facebook",
     ["Read posts", "Reply comments", "Publish posts"]),
    ("linkedin", "LinkedIn",
     ["Read company page", "Publish updates"]),
    ("whatsapp", "WhatsApp Business",
     ["Read inbox", "Send messages"]),
    ("website_cms", "Website / CMS",
     ["Read pages", "Update meta descriptions"]),
]

PROVIDER_MAP = {p[0]: {"label": p[1], "permissions": p[2]} for p in PROVIDERS}

DEMO_LABEL = "Demo connection — real enforcement requires OAuth with the provider"


async def list_connections(tenant_id: str, business_id: str) -> list[dict]:
    """Return the 8 provider cards with connection state for this business."""
    rows = await db.connections.find(
        {"tenant_id": tenant_id, "business_id": business_id}, {"_id": 0}
    ).to_list(50)
    by_provider = {r["provider"]: r for r in rows}
    biz = await db.businesses.find_one({"id": business_id}, {"_id": 0})
    biz_name = biz["name"] if biz else ""
    cards = []
    for pid, label, perms in PROVIDERS:
        row = by_provider.get(pid)
        if row:
            cards.append({
                "provider": pid,
                "label": label,
                "permissions_available": perms,
                "status": row.get("status", "not_connected"),
                "mode": row.get("mode", "off"),
                "account_name": row.get("account_name"),
                "connected_company": biz_name,
                "last_sync_at": row.get("last_sync_at"),
                "connected_at": row.get("connected_at"),
                "label_hint": row.get("label"),
                "permissions": row.get("permissions", []),
            })
        else:
            cards.append({
                "provider": pid,
                "label": label,
                "permissions_available": perms,
                "status": "not_connected",
                "mode": "off",
                "account_name": None,
                "connected_company": biz_name,
                "last_sync_at": None,
                "connected_at": None,
                "label_hint": None,
                "permissions": [],
            })
    return cards


async def demo_connect(tenant_id: str, business_id: str, provider: str) -> dict:
    if provider not in PROVIDER_MAP:
        return {"error": "unknown_provider"}
    account = f"demo-{provider}-{business_id[-6:]}"
    now = utcnow()
    doc = {
        "tenant_id": tenant_id, "business_id": business_id,
        "provider": provider, "status": "connected", "mode": "demo",
        "account_name": account,
        "permissions": PROVIDER_MAP[provider]["permissions"],
        "connected_at": now.isoformat(), "last_sync_at": now.isoformat(),
        "label": DEMO_LABEL,
        "updated_at": now.isoformat(),
    }
    await db.connections.update_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
        {"$set": doc, "$setOnInsert": {"id": new_id("conn")}},
        upsert=True,
    )
    return {"status": "connected", "demo": True, "label": DEMO_LABEL,
            "account_name": account}


async def demo_disconnect(tenant_id: str, business_id: str, provider: str) -> dict:
    await db.connections.update_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
        {"$set": {"status": "not_connected", "mode": "off",
                  "account_name": None, "last_sync_at": None,
                  "connected_at": None,
                  "updated_at": utcnow().isoformat()}},
    )
    return {"status": "not_connected"}


async def demo_sync_now(tenant_id: str, business_id: str, provider: str) -> dict:
    conn = await db.connections.find_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
        {"_id": 0},
    )
    if not conn or conn.get("status") != "connected":
        return {"error": "not_connected"}
    now = utcnow().isoformat()
    await db.connections.update_one(
        {"tenant_id": tenant_id, "business_id": business_id, "provider": provider},
        {"$set": {"last_sync_at": now, "updated_at": now}},
    )
    return {"status": "synced", "last_sync_at": now, "demo": True,
            "label": DEMO_LABEL}
