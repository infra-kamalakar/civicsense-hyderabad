"""
Shared fixtures for CivicSense test suite.
Spins up real asyncpg + fakeredis instances — no mocking.
"""

import pytest
import pytest_asyncio
import asyncpg
import os
from httpx import AsyncClient, ASGITransport
from unittest.mock import AsyncMock, patch

# Use fakeredis so tests never need a real Redis instance
import fakeredis.aioredis as fakeredis

from main import app, _pool as _real_pool
import main

DB_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://civicsense:test_secret@localhost:5432/civicsense_test"
)

SCHEMA_PATH = os.path.join(os.path.dirname(__file__), "..", "schema.sql")

TEST_USER_ID  = "00000000-0000-0000-0000-000000000001"
TEST_WARD_ID  = "banjara-hills-ward-2"
TEST_ZONE_ID  = "bh-jubilee-junction"
TEST_API_KEY  = "test-device-api-key-abc123"
TEST_DEVICE_ID = f"phone-{TEST_USER_ID}"


@pytest_asyncio.fixture(scope="session")
async def db_pool():
    pool = await asyncpg.create_pool(DB_URL, min_size=2, max_size=5)

    # Apply schema
    with open(SCHEMA_PATH) as f:
        schema_sql = f.read()
    async with pool.acquire() as conn:
        await conn.execute(schema_sql)

    yield pool
    await pool.close()


@pytest_asyncio.fixture(autouse=True)
async def clean_db(db_pool):
    """Truncate test data before each test."""
    async with db_pool.acquire() as conn:
        await conn.execute("""
            TRUNCATE civic_events, devices, users, wards, zones
            RESTART IDENTITY CASCADE
        """)
        # Seed base ward and zone
        await conn.execute("""
            INSERT INTO wards (ward_id, name) VALUES ($1, $2)
        """, TEST_WARD_ID, "Banjara Hills")
        await conn.execute("""
            INSERT INTO zones (zone_id, ward_id, name, zone_type, latitude, longitude)
            VALUES ($1, $2, $3, $4, $5, $6)
        """, TEST_ZONE_ID, TEST_WARD_ID, "Jubilee Junction", "junction", 17.4239, 78.4072)
        await conn.execute("""
            INSERT INTO users (user_id, display_name, ward_id, total_score, tier)
            VALUES ($1, $2, $3, 0, 'Local Legend')
        """, TEST_USER_ID, "Test User", TEST_WARD_ID)
        await conn.execute("""
            INSERT INTO devices (device_id, user_id, api_key)
            VALUES ($1, $2, $3)
        """, TEST_DEVICE_ID, TEST_USER_ID, TEST_API_KEY)


@pytest_asyncio.fixture
async def fake_redis():
    r = fakeredis.FakeRedis()
    yield r
    await r.aclose()


@pytest_asyncio.fixture
async def client(db_pool, fake_redis):
    """AsyncClient wired to the FastAPI app with real DB and fake Redis."""
    main._pool = db_pool
    main._redis = fake_redis

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        yield ac


@pytest.fixture
def compliance_payload():
    return {
        "device_id":  TEST_DEVICE_ID,
        "user_id":    TEST_USER_ID,
        "zone_id":    TEST_ZONE_ID,
        "event_type": "compliance_stop_line",
        "confidence": 0.91,
        "latitude":   17.4239,
        "longitude":  78.4072,
        "frame_url":  None,
    }


@pytest.fixture
def violation_payload():
    return {
        "device_id":  TEST_DEVICE_ID,
        "user_id":    TEST_USER_ID,
        "zone_id":    TEST_ZONE_ID,
        "event_type": "violation_stop_line",
        "confidence": 0.85,
        "latitude":   17.4239,
        "longitude":  78.4072,
        "frame_url":  None,
    }


def auth_headers():
    return {"X-Device-Token": TEST_API_KEY}
