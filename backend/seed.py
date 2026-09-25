"""Seed data for LocalLift AI Phase 1.

Creates two tenants (Bright Smile Dental + Bistro 22), locations, reviews with
legal/medical/privacy risk examples, AI memory, autonomy, KPI history, and
a demo owner user for each tenant.
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone
from typing import Optional

from auth import hash_password
from db import (
    AIMemory,
    Autonomy,
    Business,
    KPIPoint,
    Location,
    Review,
    Tenant,
    User,
    db,
    new_id,
    utcnow,
)
from ai_service import analyse_review, detect_risk

DEMO_PASSWORD = "Demo!2026"

AVATARS = [
    "https://images.unsplash.com/photo-1534528741775-53994a69daeb?auto=format&fit=crop&w=150&q=80",
    "https://images.unsplash.com/photo-1507003211169-0a1dd7228f2d?auto=format&fit=crop&w=150&q=80",
    "https://images.unsplash.com/photo-1494790108377-be9c29b29330?auto=format&fit=crop&w=150&q=80",
    "https://images.unsplash.com/photo-1500648767791-00dcc994a43e?auto=format&fit=crop&w=150&q=80",
    "https://images.unsplash.com/photo-1544005313-94ddf0286df2?auto=format&fit=crop&w=150&q=80",
    "https://images.unsplash.com/photo-1531123897727-8f129e1688ce?auto=format&fit=crop&w=150&q=80",
]

REVIEWER_NAMES = [
    "Alex Morgan", "Priya Shah", "Marcus Chen", "Elena Rossi", "Jamal Wright",
    "Sofia Alvarez", "Ben O'Connor", "Yuki Tanaka", "Rachel Klein", "David Park",
    "Aisha Patel", "Liam Murphy", "Chloe Bennett", "Kwame Boateng", "Isabelle Fischer",
    "Noah Reyes", "Maya Iyer", "Ethan Wallace", "Grace Nakamura", "Diego Hernandez",
    "Fatima Al-Sayed", "Owen Gallagher", "Lena Petrova", "Samuel Okafor", "Anika Menon",
    "Julien Laurent", "Hannah Weiss", "Tomas Novak", "Ruby Anderson", "Nikhil Rao",
]


# ---- Bright Smile Dental (healthcare) ----

DENTAL_LOCATIONS = [
    ("Downtown Clinic", "212 Market St, Downtown", "+1 415 555 0110"),
    ("Westside Dental Hub", "44 Sunset Blvd, Westside", "+1 415 555 0122"),
    ("Northside Family Dental", "9 Oakridge Ave, Northside", "+1 415 555 0134"),
]

DENTAL_REVIEWS: list[tuple[int, str]] = [
    (5, "Dr. Patel was fantastic. My cleaning was quick and I felt genuinely cared for. Front desk was warm and professional."),
    (5, "Best dental visit I've had. The new office is beautiful and the hygienist explained everything."),
    (5, "Booked online, in and out in 45 minutes. Would recommend to any family."),
    (5, "Kids love coming here which is a miracle. Great pediatric touch."),
    (5, "Insurance handling was seamless. Genuinely painless experience."),
    (5, "Staff are lovely, the space is calming, and I finally feel comfortable at the dentist."),
    (4, "Really good experience overall. Slight wait for my appointment but the care was excellent."),
    (4, "Cleaning was thorough. Front desk could be a bit faster on check-in."),
    (4, "Solid practice. Would return."),
    (4, "Warm staff, modern equipment, only minor delays."),
    (4, "Enjoyable visit for something I normally dread."),
    (4, "The dental nurse was gentle and clear. Would come again."),
    (3, "Appointment was fine but I waited over 40 minutes past my slot at the Downtown Clinic."),
    (3, "Cleaning was decent but the reception ran late for everyone in the waiting room."),
    (3, "Reception was disorganised — my insurance paperwork wasn't ready. Care was ok."),
    (3, "Long waiting time at 5-8 PM. Care itself is fine."),
    (3, "Ok visit. Nothing special, nothing bad."),
    (3, "Front desk staff seemed overwhelmed. Rest was fine."),
    (2, "Wait time was unacceptable. Nearly two hours past my scheduled appointment at Westside."),
    (2, "Billing was confusing. I got charged for something I don't recall being told about."),
    (2, "The receptionist was rude when I asked about the delay. Care itself was ok."),
    (2, "Booked a cleaning, got upsold into extras I didn't want."),
    (1, "Absolutely awful. I'm considering legal action after what happened during my procedure — the dentist was clearly negligent."),
    (1, "I'm going to sue. My tooth was drilled without proper consent and now I'm in pain daily. My lawyer will be in touch."),
    (1, "Terrible experience. The billing feels like fraud — they charged me for services I never received."),
    (1, "I was injured during a routine cleaning. I had to go to the emergency room. This practice is dangerous."),
    (1, "They shared my personal medical information with someone else in the waiting room. HIPAA violation."),
    (1, "My root canal was botched. I'm still bleeding a week later. Filing a malpractice complaint."),
    (5, "Follow-up call from the practice was a nice touch. Great service."),
    (4, "Clean, modern, professional. Slight scheduling hiccup."),
    (5, "Excellent orthodontics consultation. Clear pricing."),
    (3, "Parking is a nightmare at Northside. Care was fine."),
    (2, "Was told my treatment plan cost X, ended up paying 40% more. Communication is poor."),
    (4, "Hygienist was patient with my anxiety. Appreciated it."),
    (5, "Emergency appointment same-day. Genuinely grateful."),
    (3, "Slow at 5 PM. Staff are friendly but pushed."),
    (5, "Whitening results are amazing. Worth every dollar."),
    (2, "Waiting time again. This happens every time at Downtown."),
    (4, "Front desk fixed a mix-up quickly. Would come back."),
    (1, "Harassment from a staff member during my visit. This behaviour is unacceptable and I will be reporting it."),
    (5, "Highly recommend. The team makes dentistry approachable."),
    (3, "Cleaning was rushed. Felt like I was being pushed through."),
]


# ---- Bistro 22 (restaurant) ----

RESTAURANT_LOCATIONS = [
    ("Main Street Bistro", "22 Main St, Riverside", "+1 617 555 0201"),
    ("Harbor View Cafe", "1 Pier Rd, Harbor", "+1 617 555 0215"),
]

RESTAURANT_REVIEWS: list[tuple[int, str]] = [
    (5, "The tasting menu was outstanding. Wine pairing was thoughtful."),
    (5, "Best pasta in the city. Service was warm and attentive."),
    (5, "Chef's special was unforgettable. Cannot wait to return."),
    (5, "Perfect date night. Atmosphere and food both nailed it."),
    (5, "The seafood at Harbor View is unreal."),
    (4, "Great meal. Slight delay between courses."),
    (4, "Loved the food. Bar can get loud on Friday nights."),
    (4, "Solid neighbourhood spot. Would return."),
    (4, "Very good. Small portion on one dish."),
    (3, "Wait time was long for a Tuesday. Food was fine."),
    (3, "Overpriced for what we got. Service was pleasant."),
    (3, "Music was too loud. Food was decent."),
    (3, "Kids menu is limited. Otherwise ok."),
    (2, "Waited 45 minutes for a table with a reservation. Frustrating."),
    (2, "Cold pasta arrived twice. Manager did fix it eventually."),
    (2, "Server ignored us for long stretches. Food ok."),
    (2, "The bill had items we didn't order. Had to argue for corrections."),
    (1, "Absolute disaster. Food never arrived after 90 minutes. Walked out."),
    (1, "I found a foreign object in my food. Nearly cracked a tooth. Very serious."),
    (1, "Rude staff, cold food, dirty bathroom."),
    (5, "Brunch is a dream. Get the eggs benedict."),
    (5, "Sommelier was brilliant. Recommended two wines I now buy at home."),
    (4, "Very good dinner. Slightly slow at the start."),
    (3, "Nothing special. Wouldn't rush back."),
    (4, "Nice patio in summer. Food is reliable."),
    (5, "Vegan menu is thoughtful and delicious."),
    (2, "The wait time between courses tonight was over 30 minutes each. Ruined a birthday."),
    (3, "Loud, cramped, but food is honest."),
    (5, "Best cocktails in Riverside."),
    (4, "Great service recovery when they got our order wrong."),
    (2, "Wait, wait, wait. I love this place but they cannot handle Fridays."),
    (5, "Owner came by to say hello. Felt like family."),
    (3, "Missed my dietary note on the reservation. Manager apologised."),
    (4, "Consistently good. Never a bad meal in 3 visits."),
    (5, "The tiramisu alone is worth the trip."),
]


DENTAL_MEMORY = {
    "brand_voice": "Warm, calming, professional. We speak like the friendly neighbourhood clinic.",
    "services": ["General cleaning", "Cosmetic dentistry", "Orthodontics", "Emergency dental care", "Whitening"],
    "tone": "Warm & Professional",
    "language": "en",
    "phone_numbers": ["+1 415 555 0110", "+1 415 555 0122", "+1 415 555 0134"],
    "competitors": ["City Dental Group", "Smile Studio SF"],
    "keywords": ["cleaning", "whitening", "orthodontics", "family dentist"],
    "business_goals": ["Grow monthly patient bookings", "Reduce wait-time complaints", "Improve Google rating to 4.8+"],
    "approved_claims": [
        "We accept most major dental insurance plans.",
        "We offer same-day emergency appointments when available.",
        "Our clinicians follow the latest infection-control guidelines.",
        "We're happy to discuss any billing questions directly.",
    ],
    "prohibited_claims": [
        "guaranteed pain-free",
        "cheapest",
        "best dentist in the world",
        "no risk",
        "your specific treatment",  # never confirm a specific procedure
    ],
    "review_response_style": "Empathetic, offer offline follow-up, never confirm treatment details.",
}

RESTAURANT_MEMORY = {
    "brand_voice": "Warm, playful, food-forward. We sound like a passionate chef-owner.",
    "services": ["Dinner service", "Sunday brunch", "Private events", "Wine pairings"],
    "tone": "Warm & Confident",
    "language": "en",
    "phone_numbers": ["+1 617 555 0201", "+1 617 555 0215"],
    "competitors": ["Fioretti", "Riverside Kitchen"],
    "keywords": ["pasta", "seafood", "wine pairing", "brunch", "patio"],
    "business_goals": ["Fill weekday dinner service", "Reduce wait-time complaints", "Grow private event bookings"],
    "approved_claims": [
        "We can accommodate most dietary requirements with advance notice.",
        "Reservations recommended for weekend service.",
        "We source seafood daily from local vendors.",
    ],
    "prohibited_claims": ["best restaurant in town", "guaranteed", "we never make mistakes"],
    "review_response_style": "Warm, specific, invite the guest back with a named point of contact.",
}


# ---------------------------------------------------------------------------

def _week_start_iso(dt: datetime) -> str:
    monday = dt - timedelta(days=dt.weekday())
    return monday.date().isoformat()


async def _clear() -> None:
    for coll in ["tenants", "users", "sessions", "businesses", "locations",
                 "reviews", "complaints", "approvals", "kpi_points",
                 "ai_memories", "autonomy", "audit_logs", "chat_messages",
                 "briefings", "weekly_reports", "alerts",
                 "monitoring_snapshots", "period_reports", "report_schedules",
                 "feature_flags"]:
        await db[coll].delete_many({})


async def _seed_tenant(name: str, category: str, email: str,
                      locations: list[tuple[str, str, str]],
                      reviews_data: list[tuple[int, str]],
                      memory_data: dict) -> dict:
    tenant = Tenant(name=name)
    await db.tenants.insert_one(tenant.to_mongo())

    user = User(
        email=email,
        name=f"Demo Owner ({name})",
        picture=None,
        password_hash=hash_password(DEMO_PASSWORD),
        tenant_id=tenant.id,
        role="owner",
        auth_providers=["password"],
    )
    await db.users.insert_one(user.to_mongo())

    business = Business(tenant_id=tenant.id, name=name, category=category)
    await db.businesses.insert_one(business.to_mongo())

    loc_ids = []
    for loc_name, addr, phone in locations:
        loc = Location(tenant_id=tenant.id, business_id=business.id,
                       name=loc_name, address=addr, phone=phone)
        await db.locations.insert_one(loc.to_mongo())
        loc_ids.append(loc.id)

    # Memory
    memory = AIMemory(tenant_id=tenant.id, business_id=business.id, **memory_data)
    await db.ai_memories.insert_one(memory.to_mongo())

    # Autonomy
    aut = Autonomy(tenant_id=tenant.id, business_id=business.id)
    await db.autonomy.insert_one(aut.to_mongo())

    # Reviews
    now = utcnow()
    for i, (rating, text) in enumerate(reviews_data):
        # spread reviews across last 8 weeks
        created = now - timedelta(days=(i * 60) // len(reviews_data) * 1 + random.randint(0, 3))
        risk_flag, risk_reasons = detect_risk(text)
        rev = Review(
            tenant_id=tenant.id,
            business_id=business.id,
            location_id=random.choice(loc_ids),
            reviewer_name=REVIEWER_NAMES[i % len(REVIEWER_NAMES)],
            reviewer_avatar=random.choice(AVATARS),
            rating=rating,
            text=text,
            created_at=created,
            risk_flag=risk_flag,
            risk_reasons=risk_reasons,
        )
        # Deterministic pre-analysis (avoid 40 LLM calls at seed time)
        if rating >= 4:
            rev.sentiment = "positive"
            rev.positive_category = "service" if "service" in text.lower() or "staff" in text.lower() else "quality"
            rev.severity = "low"
            rev.urgency = "low"
        elif rating == 3:
            rev.sentiment = "neutral"
            rev.complaint_category = "wait_time" if "wait" in text.lower() else "service"
            rev.severity = "low"
            rev.urgency = "low"
        else:
            rev.sentiment = "negative"
            low = text.lower()
            if any(k in low for k in ["bill", "charge", "price", "fraud", "scam"]):
                rev.complaint_category = "billing"
            elif "wait" in low:
                rev.complaint_category = "wait_time"
            elif any(k in low for k in ["cold", "food", "pasta", "seafood", "tooth", "root canal", "drilled"]):
                rev.complaint_category = "quality"
            elif any(k in low for k in ["rude", "harass", "attitude", "ignored"]):
                rev.complaint_category = "staff_behaviour"
            elif any(k in low for k in ["privacy", "hipaa", "shared my"]):
                rev.complaint_category = "privacy"
            else:
                rev.complaint_category = "general"
            rev.severity = "critical" if risk_flag else ("high" if rating == 1 else "medium")
            rev.urgency = "high" if rating <= 2 else "medium"
        rev.analysed = True
        await db.reviews.insert_one(rev.to_mongo())

        # Auto-create complaints for <=2 star
        if rating <= 2:
            from db import Complaint
            comp = Complaint(
                tenant_id=tenant.id,
                business_id=business.id,
                location_id=rev.location_id,
                source_review_id=rev.id,
                title=f"{rev.complaint_category.replace('_', ' ').title()} — {rev.reviewer_name}",
                category=rev.complaint_category or "general",
                severity=rev.severity or "medium",
                urgency=rev.urgency or "medium",
                status="open",
                suggested_response="Reach out via phone within 24h and offer a follow-up appointment.",
                created_at=created,
            )
            await db.complaints.insert_one(comp.to_mongo())

    # KPI points — 10 weeks
    base_rating = 4.5 if "Dental" in name else 4.3
    for w in range(10):
        wk_dt = now - timedelta(days=(9 - w) * 7)
        drift = (random.random() - 0.5) * 0.3
        pt = KPIPoint(
            tenant_id=tenant.id,
            business_id=business.id,
            week_start=_week_start_iso(wk_dt),
            rating=round(max(3.5, min(4.9, base_rating + drift)), 2),
            review_count=random.randint(3, 7),
            sentiment_score=round(random.uniform(0.3, 0.85), 2),
            visibility_score=random.randint(70, 92),
        )
        await db.kpi_points.insert_one(pt.to_mongo())

    return {"tenant_id": tenant.id, "business_id": business.id, "user_id": user.id,
            "email": email, "password": DEMO_PASSWORD}


async def seed_all() -> dict:
    await _clear()
    dental = await _seed_tenant(
        "Bright Smile Dental", "Healthcare / Dental Practice",
        "owner@brightsmile.demo", DENTAL_LOCATIONS, DENTAL_REVIEWS, DENTAL_MEMORY,
    )
    bistro = await _seed_tenant(
        "Bistro 22 Artisanal Kitchen", "Hospitality / Restaurant",
        "owner@bistro22.demo", RESTAURANT_LOCATIONS, RESTAURANT_REVIEWS, RESTAURANT_MEMORY,
    )
    # Seed Instagram demo comments per tenant
    from comments import seed_ig_comments, DENTAL_COMMENTS, RESTAURANT_COMMENTS
    await seed_ig_comments(dental["tenant_id"], dental["business_id"], DENTAL_COMMENTS)
    await seed_ig_comments(bistro["tenant_id"], bistro["business_id"], RESTAURANT_COMMENTS)
    # Seed WhatsApp demo threads per tenant (Phase 6)
    try:
        from whatsapp import seed_whatsapp_threads, DENTAL_SEED, BISTRO_SEED
        await seed_whatsapp_threads(dental["tenant_id"], dental["business_id"], DENTAL_SEED)
        await seed_whatsapp_threads(bistro["tenant_id"], bistro["business_id"], BISTRO_SEED)
    except Exception as e:
        import logging
        logging.getLogger("locallift.seed").warning("wa seed failed: %s", e)
    # Seed super admin
    admin = await _seed_super_admin()
    return {"dental": dental, "bistro": bistro, "super_admin": admin}


async def _seed_super_admin() -> dict:
    """Create a system tenant + super admin user."""
    admin_email = "admin@locallift.demo"
    admin_password = "Admin!2026"
    tenant = Tenant(name="LocalLift System")
    await db.tenants.insert_one(tenant.to_mongo())
    user = User(
        email=admin_email,
        name="LocalLift Super Admin",
        picture=None,
        password_hash=hash_password(admin_password),
        tenant_id=tenant.id,
        role="super_admin",
        auth_providers=["password"],
    )
    await db.users.insert_one(user.to_mongo())
    return {"tenant_id": tenant.id, "user_id": user.id,
            "email": admin_email, "password": admin_password}
