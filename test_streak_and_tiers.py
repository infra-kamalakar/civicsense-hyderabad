"""
Tests for StreakManager and tier resolution logic.
Uses fakeredis — no real Redis needed.
"""

import pytest
import fakeredis.aioredis as fakeredis
from datetime import datetime, timezone, timedelta

from streak_manager import StreakManager, STREAK_KEY, LAST_EVENT_KEY, MULT_KEY
from main import resolve_tier, TierLevel


pytestmark = pytest.mark.asyncio

UID = "user-streak-test-001"


@pytest.fixture
async def redis():
    r = fakeredis.FakeRedis()
    yield r
    await r.aclose()


@pytest.fixture
def mgr(redis):
    return StreakManager(redis, UID)


# ── Multiplier thresholds ─────────────────────────────────────────────────────

class TestMultiplier:

    async def test_base_multiplier_below_3_days(self, mgr, redis):
        await redis.set(STREAK_KEY.format(uid=UID), 2)
        assert await mgr.get_multiplier() == 1.0

    async def test_silver_multiplier_at_3_days(self, mgr, redis):
        await redis.set(STREAK_KEY.format(uid=UID), 3)
        mult_key = MULT_KEY.format(uid=UID)
        await redis.set(mult_key, "1.5")
        assert await mgr.get_multiplier() == 1.5

    async def test_gold_multiplier_at_7_days(self, mgr, redis):
        await redis.set(STREAK_KEY.format(uid=UID), 7)
        mult_key = MULT_KEY.format(uid=UID)
        await redis.set(mult_key, "2.0")
        assert await mgr.get_multiplier() == 2.0

    async def test_no_streak_returns_base_multiplier(self, mgr):
        streak, mult = await mgr.get_streak_state()
        assert streak == 0
        assert mult == 1.0


# ── Streak progression ────────────────────────────────────────────────────────

class TestStreakProgression:

    async def test_first_compliance_sets_streak_to_1(self, mgr):
        streak, mult = await mgr.record_event(is_violation=False)
        assert streak == 1
        assert mult == 1.0

    async def test_consecutive_day_increments_streak(self, mgr, redis):
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        await redis.set(STREAK_KEY.format(uid=UID), 2)
        await redis.set(LAST_EVENT_KEY.format(uid=UID), yesterday)
        streak, _ = await mgr.record_event(is_violation=False)
        assert streak == 3

    async def test_same_day_event_is_idempotent(self, mgr, redis):
        today = datetime.now(timezone.utc).isoformat()
        await redis.set(STREAK_KEY.format(uid=UID), 4)
        await redis.set(LAST_EVENT_KEY.format(uid=UID), today)
        streak, _ = await mgr.record_event(is_violation=False)
        assert streak == 4   # no increment

    async def test_gap_resets_streak_to_1(self, mgr, redis):
        three_days_ago = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
        await redis.set(STREAK_KEY.format(uid=UID), 5)
        await redis.set(LAST_EVENT_KEY.format(uid=UID), three_days_ago)
        streak, _ = await mgr.record_event(is_violation=False)
        assert streak == 1

    async def test_violation_decrements_streak(self, mgr, redis):
        await redis.set(STREAK_KEY.format(uid=UID), 4)
        streak, _ = await mgr.record_event(is_violation=True)
        assert streak == 3

    async def test_violation_on_zero_streak_stays_zero(self, mgr):
        streak, _ = await mgr.record_event(is_violation=True)
        assert streak == 0

    async def test_violation_wipes_keys_when_streak_hits_zero(self, mgr, redis):
        await redis.set(STREAK_KEY.format(uid=UID), 1)
        await mgr.record_event(is_violation=True)
        assert await redis.get(STREAK_KEY.format(uid=UID)) is None
        assert await redis.get(LAST_EVENT_KEY.format(uid=UID)) is None

    async def test_streak_7_gives_2x_multiplier(self, mgr, redis):
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        await redis.set(STREAK_KEY.format(uid=UID), 6)
        await redis.set(LAST_EVENT_KEY.format(uid=UID), yesterday)
        streak, mult = await mgr.record_event(is_violation=False)
        assert streak == 7
        assert mult == 2.0


# ── Tier resolution ───────────────────────────────────────────────────────────

class TestTierResolution:

    def test_zero_score_is_local_legend(self):
        assert resolve_tier(0) == TierLevel.LOCAL_LEGEND

    def test_499_is_local_legend(self):
        assert resolve_tier(499) == TierLevel.LOCAL_LEGEND

    def test_500_is_civic_guardian(self):
        assert resolve_tier(500) == TierLevel.CIVIC_GUARDIAN

    def test_1999_is_civic_guardian(self):
        assert resolve_tier(1999) == TierLevel.CIVIC_GUARDIAN

    def test_2000_is_area_captain(self):
        assert resolve_tier(2000) == TierLevel.AREA_CAPTAIN

    def test_4999_is_area_captain(self):
        assert resolve_tier(4999) == TierLevel.AREA_CAPTAIN

    def test_5000_is_heritage_hero(self):
        assert resolve_tier(5000) == TierLevel.HERITAGE_HERO

    def test_high_score_stays_heritage_hero(self):
        assert resolve_tier(99999) == TierLevel.HERITAGE_HERO
