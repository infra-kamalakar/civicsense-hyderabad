"""
Tests for GET endpoints — user score, leaderboard, deterrent alert, event history.
"""

import pytest
from tests.conftest import (
    auth_headers, TEST_USER_ID, TEST_WARD_ID, TEST_ZONE_ID
)

pytestmark = pytest.mark.asyncio


class TestUserScore:

    async def test_get_score_returns_user_profile(self, client):
        resp = await client.get(f"/api/v1/users/{TEST_USER_ID}/score")
        assert resp.status_code == 200
        data = resp.json()
        assert data["user_id"] == TEST_USER_ID
        assert data["total_score"] == 0
        assert data["tier"] == "Local Legend"
        assert data["streak"] == 0
        assert data["multiplier"] == 1.0

    async def test_unknown_user_returns_404(self, client):
        resp = await client.get("/api/v1/users/nonexistent-user/score")
        assert resp.status_code == 404

    async def test_score_reflects_after_event(self, client, compliance_payload):
        await client.post(
            "/api/v1/events",
            json=compliance_payload,
            headers=auth_headers(),
        )
        resp = await client.get(f"/api/v1/users/{TEST_USER_ID}/score")
        assert resp.json()["total_score"] > 0


class TestLeaderboard:

    async def test_leaderboard_returns_list(self, client):
        resp = await client.get(f"/api/v1/wards/{TEST_WARD_ID}/leaderboard")
        assert resp.status_code == 200
        data = resp.json()
        assert isinstance(data, list)
        assert len(data) == 1
        assert data[0]["user_id"] == TEST_USER_ID
        assert data[0]["rank"] == 1

    async def test_leaderboard_ordered_by_score(self, client, db_pool):
        # Add a second user with higher score
        second_user = "00000000-0000-0000-0000-000000000002"
        async with db_pool.acquire() as conn:
            await conn.execute("""
                INSERT INTO users (user_id, display_name, ward_id, total_score, tier)
                VALUES ($1, 'Top Scorer', $2, 9000, 'Heritage Hero')
            """, second_user, TEST_WARD_ID)

        resp = await client.get(f"/api/v1/wards/{TEST_WARD_ID}/leaderboard")
        data = resp.json()
        assert data[0]["user_id"] == second_user
        assert data[0]["rank"] == 1
        assert data[1]["rank"] == 2

    async def test_empty_ward_returns_empty_list(self, client):
        resp = await client.get("/api/v1/wards/nonexistent-ward/leaderboard")
        assert resp.status_code == 200
        assert resp.json() == []


class TestDeterrentAlert:

    async def test_no_streak_means_no_alert(self, client):
        resp = await client.get(f"/api/v1/users/{TEST_USER_ID}/alert")
        assert resp.status_code == 200
        data = resp.json()
        assert data["should_alert"] is False
        assert data["message"] is None

    async def test_active_streak_triggers_alert(self, client, fake_redis):
        from streak_manager import STREAK_KEY, MULT_KEY
        await fake_redis.set(STREAK_KEY.format(uid=TEST_USER_ID), 5)
        await fake_redis.set(MULT_KEY.format(uid=TEST_USER_ID), "1.5")

        resp = await client.get(f"/api/v1/users/{TEST_USER_ID}/alert")
        data = resp.json()
        assert data["should_alert"] is True
        assert data["streak_at_risk"] is True
        assert "5-day streak" in data["message"]
        assert "Silver" in data["message"]

    async def test_max_streak_shows_gold_tier(self, client, fake_redis):
        from streak_manager import STREAK_KEY, MULT_KEY
        await fake_redis.set(STREAK_KEY.format(uid=TEST_USER_ID), 8)
        await fake_redis.set(MULT_KEY.format(uid=TEST_USER_ID), "2.0")

        resp = await client.get(f"/api/v1/users/{TEST_USER_ID}/alert")
        assert "Gold" in resp.json()["message"]


class TestEventHistory:

    async def test_empty_history(self, client):
        resp = await client.get(f"/api/v1/users/{TEST_USER_ID}/history")
        assert resp.status_code == 200
        assert resp.json() == []

    async def test_history_after_events(self, client, compliance_payload, violation_payload):
        await client.post("/api/v1/events", json=compliance_payload, headers=auth_headers())
        await client.post("/api/v1/events", json=violation_payload, headers=auth_headers())

        resp = await client.get(f"/api/v1/users/{TEST_USER_ID}/history")
        data = resp.json()
        assert len(data) == 2
        # Most recent first
        assert data[0]["event_type"] == "violation_stop_line"
        assert data[1]["event_type"] == "compliance_stop_line"

    async def test_history_limit_respected(self, client, compliance_payload):
        for _ in range(5):
            await client.post("/api/v1/events", json=compliance_payload, headers=auth_headers())
        resp = await client.get(f"/api/v1/users/{TEST_USER_ID}/history?limit=3")
        assert len(resp.json()) == 3


class TestHealthCheck:

    async def test_health_returns_ok(self, client):
        resp = await client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
