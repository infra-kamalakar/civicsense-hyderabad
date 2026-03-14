"""
Tests for POST /api/v1/events — the core civic event ingest endpoint.
"""

import pytest
from tests.conftest import auth_headers, TEST_USER_ID, TEST_ZONE_ID, TEST_DEVICE_ID


pytestmark = pytest.mark.asyncio


class TestEventIngest:

    async def test_compliance_event_adds_score(self, client, compliance_payload):
        resp = await client.post(
            "/api/v1/events",
            json=compliance_payload,
            headers=auth_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["delta"] > 0
        assert data["new_score"] > 0
        assert data["streak"] == 1
        assert data["multiplier"] == 1.0
        assert data["tier"] == "Local Legend"

    async def test_violation_event_reduces_score(self, client, db_pool, violation_payload):
        # Give user some score first
        async with db_pool.acquire() as conn:
            await conn.execute(
                "UPDATE users SET total_score = 100 WHERE user_id = $1", TEST_USER_ID
            )
        resp = await client.post(
            "/api/v1/events",
            json=violation_payload,
            headers=auth_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["delta"] < 0
        assert data["new_score"] == 70   # 100 - 30

    async def test_score_never_goes_below_zero(self, client, violation_payload):
        """Score floors at 0 even if delta exceeds current score."""
        resp = await client.post(
            "/api/v1/events",
            json=violation_payload,
            headers=auth_headers(),
        )
        assert resp.status_code == 200
        assert resp.json()["new_score"] == 0

    async def test_low_confidence_rejected(self, client, compliance_payload):
        compliance_payload["confidence"] = 0.50
        resp = await client.post(
            "/api/v1/events",
            json=compliance_payload,
            headers=auth_headers(),
        )
        assert resp.status_code == 422

    async def test_missing_auth_header_rejected(self, client, compliance_payload):
        resp = await client.post("/api/v1/events", json=compliance_payload)
        assert resp.status_code == 403

    async def test_invalid_token_rejected(self, client, compliance_payload):
        resp = await client.post(
            "/api/v1/events",
            json=compliance_payload,
            headers={"X-Device-Token": "wrong-token"},
        )
        assert resp.status_code == 401

    async def test_missing_user_id_rejected(self, client, compliance_payload):
        compliance_payload["user_id"] = ""
        resp = await client.post(
            "/api/v1/events",
            json=compliance_payload,
            headers=auth_headers(),
        )
        assert resp.status_code == 400

    async def test_unknown_user_returns_404(self, client, compliance_payload):
        compliance_payload["user_id"] = "99999999-0000-0000-0000-000000000000"
        resp = await client.post(
            "/api/v1/events",
            json=compliance_payload,
            headers=auth_headers(),
        )
        assert resp.status_code == 404

    async def test_event_written_to_db(self, client, db_pool, compliance_payload):
        await client.post(
            "/api/v1/events",
            json=compliance_payload,
            headers=auth_headers(),
        )
        async with db_pool.acquire() as conn:
            count = await conn.fetchval(
                "SELECT COUNT(*) FROM civic_events WHERE user_id = $1", TEST_USER_ID
            )
        assert count == 1

    async def test_compliance_multiplier_applied(self, client, fake_redis, compliance_payload):
        """After 3 compliance days streak = 3 → multiplier = 1.5× → delta is multiplied."""
        import fakeredis.aioredis as fr
        from streak_manager import STREAK_KEY
        from datetime import datetime, timezone, timedelta

        key = STREAK_KEY.format(uid=TEST_USER_ID)
        # Simulate 3-day streak already in Redis
        await fake_redis.set(key, 3)
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
        from streak_manager import LAST_EVENT_KEY
        await fake_redis.set(LAST_EVENT_KEY.format(uid=TEST_USER_ID), yesterday)

        resp = await client.post(
            "/api/v1/events",
            json=compliance_payload,
            headers=auth_headers(),
        )
        data = resp.json()
        # Base for compliance_stop_line = 15, multiplier 1.5 → 22 (int)
        assert data["delta"] == 22
        assert data["multiplier"] == 1.5
