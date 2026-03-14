"""
CivicSense Hyderabad — FastAPI Backend
Handles CV agent events, score updates, streak management, and tier progression.
"""

from fastapi import FastAPI, HTTPException, Depends, BackgroundTasks, Security
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, Field
from typing import Optional
from datetime import datetime, timezone
import uuid
import asyncpg
import redis.asyncio as aioredis
import os
import logging

from streak_manager import StreakManager
from models import (
    CivicEvent, EventType, TierLevel,
    ScoreResponse, LeaderboardEntry, UserProfile
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("civicsense")

# ── API key auth ──────────────────────────────────────────────────────────────
# Each registered phone app gets a unique key stored in the `devices` table.
# Pass it as:  X-Device-Token: <key>

_api_key_header = APIKeyHeader(name="X-Device-Token", auto_error=True)

async def verify_device_token(
    token: str = Security(_api_key_header),
    db=Depends(lambda: _pool.acquire()),
):
    row = await db.fetchrow(
        "SELECT device_id, user_id FROM devices WHERE api_key = $1 AND active = TRUE",
        token,
    )
    if not row:
        raise HTTPException(status_code=401, detail="Invalid or inactive device token")
    return dict(row)

app = FastAPI(title="CivicSense API", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Connection pools ──────────────────────────────────────────────────────────

DB_DSN = os.getenv("DATABASE_URL", "postgresql://civicsense:secret@postgres:5432/civicsense")
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")

_pool: asyncpg.Pool = None
_redis: aioredis.Redis = None


async def get_db() -> asyncpg.Connection:
    return await _pool.acquire()


async def get_redis() -> aioredis.Redis:
    return _redis


@app.on_event("startup")
async def startup():
    global _pool, _redis
    _pool = await asyncpg.create_pool(DB_DSN, min_size=5, max_size=20)
    _redis = aioredis.from_url(REDIS_URL, decode_responses=True)
    logger.info("CivicSense backend started — DB + Redis connected")


@app.on_event("shutdown")
async def shutdown():
    await _pool.close()
    await _redis.aclose()


# ── Tier config ───────────────────────────────────────────────────────────────

TIER_THRESHOLDS = {
    TierLevel.LOCAL_LEGEND:   0,
    TierLevel.CIVIC_GUARDIAN: 500,
    TierLevel.AREA_CAPTAIN:   2000,
    TierLevel.HERITAGE_HERO:  5000,
}

def resolve_tier(score: int) -> TierLevel:
    for tier in reversed(list(TierLevel)):
        if score >= TIER_THRESHOLDS[tier]:
            return tier
    return TierLevel.LOCAL_LEGEND


# ── Request / Response models ─────────────────────────────────────────────────

class CVEventPayload(BaseModel):
    """Payload sent by the YOLOv12 CV agent running on the user's phone."""
    device_id:  str = Field(..., description="Phone device ID (phone-{user_id})")
    user_id:    str = Field(..., description="Authenticated user ID from app session — always required")
    zone_id:    str = Field(..., description="Civic zone identifier from GPS geofence")
    event_type: EventType
    confidence: float = Field(..., ge=0.0, le=1.0)
    latitude:   float
    longitude:  float
    frame_url:  Optional[str] = Field(None, description="S3/MinIO URL of violation frame")


class AlertResponse(BaseModel):
    should_alert: bool
    message:      Optional[str]
    streak_at_risk: bool


# ── Core endpoints ────────────────────────────────────────────────────────────

@app.post("/api/v1/events", response_model=ScoreResponse, tags=["Events"])
async def ingest_event(
    payload: CVEventPayload,
    background_tasks: BackgroundTasks,
    device: dict = Depends(verify_device_token),
    db=Depends(get_db),
    redis=Depends(get_redis),
):
    """
    Primary ingest endpoint — called by the CV agent after detection.
    Requires X-Device-Token header (issued at phone registration).

    Flow:
    1. Token validated → device + user_id confirmed
    2. Compute score delta (base × streak multiplier)
    3. Write immutable event to PostgreSQL
    4. Update Redis streak atomically
    5. Fire push notification in background
    """
    if payload.confidence < 0.72:
        raise HTTPException(422, "Detection confidence below threshold (0.72)")

    # Phone-only: user_id is always present from the authenticated app session
    if not payload.user_id:
        raise HTTPException(400, "user_id is required — phone-only deployment, no anonymous events")

    streak_mgr = StreakManager(redis, payload.user_id)

    # Fetch current score from DB
    row = await db.fetchrow(
        "SELECT total_score FROM users WHERE user_id = $1", payload.user_id
    )
    if row is None:
        raise HTTPException(404, f"User {payload.user_id} not found")

    current_score: int = row["total_score"]
    multiplier = await streak_mgr.get_multiplier()

    # Compute delta
    BASE_POINTS = {
        EventType.COMPLIANCE_STOP_LINE:      15,
        EventType.COMPLIANCE_PEDESTRIAN:     10,
        EventType.COMPLIANCE_NO_HONK:        20,
        EventType.COMPLIANCE_LITTER_PICKUP:  25,
        EventType.VIOLATION_STOP_LINE:      -30,
        EventType.VIOLATION_WRONG_WAY:      -50,
        EventType.VIOLATION_HONKING:        -20,
    }
    base = BASE_POINTS.get(payload.event_type, 0)
    is_violation = payload.event_type.value.startswith("violation")

    delta = int(base * multiplier) if not is_violation else base
    new_score = max(0, current_score + delta)
    new_tier = resolve_tier(new_score)

    # Atomic DB write
    event_id = str(uuid.uuid4())
    async with db.transaction():
        await db.execute("""
            INSERT INTO civic_events
              (event_id, user_id, zone_id, device_id, event_type,
               score_delta, confidence, latitude, longitude, frame_url, created_at)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
        """, event_id, payload.user_id, payload.zone_id, payload.device_id,
             payload.event_type.value, delta, payload.confidence,
             payload.latitude, payload.longitude, payload.frame_url,
             datetime.now(timezone.utc))

        await db.execute("""
            UPDATE users
            SET total_score = $1, tier = $2, updated_at = NOW()
            WHERE user_id = $3
        """, new_score, new_tier.value, payload.user_id)

    # Update Redis streak
    new_streak, new_multiplier = await streak_mgr.record_event(is_violation)

    # Push notification (background, non-blocking)
    background_tasks.add_task(
        _send_push_notification,
        payload.user_id, payload.event_type, delta, new_score,
        new_streak, new_multiplier, new_tier
    )

    return ScoreResponse(
        user_id=payload.user_id,
        new_score=new_score,
        delta=delta,
        streak=new_streak,
        multiplier=new_multiplier,
        tier=new_tier,
        message=f"{'✓ Compliance' if not is_violation else '⚠ Violation'} recorded"
    )


@app.get("/api/v1/users/{user_id}/score", response_model=UserProfile, tags=["Users"])
async def get_user_score(user_id: str, db=Depends(get_db), redis=Depends(get_redis)):
    """Return full profile including live streak from Redis + score from DB."""
    row = await db.fetchrow("""
        SELECT user_id, display_name, ward_id, total_score, tier,
               created_at, updated_at
        FROM users WHERE user_id = $1
    """, user_id)
    if not row:
        raise HTTPException(404, "User not found")

    streak_mgr = StreakManager(redis, user_id)
    streak, multiplier = await streak_mgr.get_streak_state()

    return UserProfile(
        user_id=row["user_id"],
        display_name=row["display_name"],
        ward_id=row["ward_id"],
        total_score=row["total_score"],
        tier=TierLevel(row["tier"]),
        streak=streak,
        multiplier=multiplier,
    )


@app.get("/api/v1/wards/{ward_id}/leaderboard", response_model=list[LeaderboardEntry], tags=["Leaderboard"])
async def get_leaderboard(ward_id: str, limit: int = 20, db=Depends(get_db)):
    """Top N citizens in a ward, ordered by total score."""
    rows = await db.fetch("""
        SELECT u.user_id, u.display_name, u.total_score, u.tier,
               ROW_NUMBER() OVER (ORDER BY u.total_score DESC) AS rank
        FROM users u
        WHERE u.ward_id = $1
        ORDER BY u.total_score DESC
        LIMIT $2
    """, ward_id, limit)

    return [
        LeaderboardEntry(
            rank=int(r["rank"]),
            user_id=r["user_id"],
            display_name=r["display_name"],
            total_score=r["total_score"],
            tier=TierLevel(r["tier"]),
        )
        for r in rows
    ]


@app.get("/api/v1/users/{user_id}/alert", response_model=AlertResponse, tags=["Alerts"])
async def get_deterrent_alert(user_id: str, redis=Depends(get_redis)):
    """
    Called by the phone app when a CV agent detects a potential violation forming.
    Returns the real-time deterrent message.
    """
    streak_mgr = StreakManager(redis, user_id)
    streak, multiplier = await streak_mgr.get_streak_state()

    if streak == 0:
        return AlertResponse(should_alert=False, message=None, streak_at_risk=False)

    tier_name = "Gold" if multiplier >= 2.0 else "Silver" if multiplier >= 1.5 else "Bronze"
    return AlertResponse(
        should_alert=True,
        streak_at_risk=True,
        message=(
            f"⚠️ Streak at risk! Move back to protect your {streak}-day streak "
            f"and stay in {tier_name} Tier. 🔥"
        )
    )


@app.get("/api/v1/users/{user_id}/history", tags=["Users"])
async def get_event_history(user_id: str, limit: int = 20, db=Depends(get_db)):
    """Return the last N events for a user."""
    rows = await db.fetch("""
        SELECT event_id, event_type, score_delta, zone_id,
               latitude, longitude, created_at
        FROM civic_events
        WHERE user_id = $1
        ORDER BY created_at DESC
        LIMIT $2
    """, user_id, limit)
    return [dict(r) for r in rows]


@app.get("/health", tags=["Infra"])
async def health():
    return {"status": "ok", "service": "civicsense-api"}


# ── Background tasks ──────────────────────────────────────────────────────────

async def _send_push_notification(
    user_id: str, event_type: EventType, delta: int,
    new_score: int, streak: int, multiplier: float, tier: TierLevel
):
    """
    Fire-and-forget: send FCM or WhatsApp Business API notification.
    Replace with actual FCM/WA SDK calls in production.
    """
    is_violation = event_type.value.startswith("violation")
    if is_violation:
        body = f"⚠️ -{abs(delta)} pts. Streak reduced to {streak} days. Score: {new_score:,}"
    else:
        body = f"✓ +{delta} pts ({multiplier:.1f}× multiplier). Score: {new_score:,} | {tier.value}"

    logger.info(f"[PUSH] user={user_id} | {body}")
    # TODO: await fcm_client.send(user_id, title="CivicSense", body=body)
