-- ============================================================
-- CivicSense Hyderabad — PostgreSQL Schema
-- ============================================================
-- Run with: psql -U civicsense -d civicsense -f schema.sql

-- Extensions
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS postgis;   -- GPS-aware queries

-- ── Registered phone devices ─────────────────────────────────

CREATE TABLE devices (
    device_id   TEXT PRIMARY KEY,                        -- "phone-{user_id}"
    user_id     UUID NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    api_key     TEXT NOT NULL UNIQUE,                    -- UUID v4 issued at registration
    active      BOOLEAN NOT NULL DEFAULT TRUE,
    registered_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX devices_api_key_idx ON devices(api_key) WHERE active = TRUE;

-- ── Wards ────────────────────────────────────────────────────

CREATE TABLE wards (
    ward_id     TEXT PRIMARY KEY,                        -- e.g. "banjara-hills-ward-2"
    name        TEXT NOT NULL,                           -- "Banjara Hills"
    city        TEXT NOT NULL DEFAULT 'Hyderabad',
    zone_count  INTEGER NOT NULL DEFAULT 0,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ── Civic zones (junctions, parks, etc.) ─────────────────────

CREATE TABLE zones (
    zone_id     TEXT PRIMARY KEY,                        -- e.g. "bh-jubilee-junction"
    ward_id     TEXT NOT NULL REFERENCES wards(ward_id),
    name        TEXT NOT NULL,
    location    GEOGRAPHY(POINT, 4326),                  -- PostGIS point
    zone_type   TEXT NOT NULL CHECK (zone_type IN ('junction','park','hospital','school','market')),
    active      BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX zones_ward_idx ON zones(ward_id);
CREATE INDEX zones_location_idx ON zones USING GIST(location);

-- ── Users ────────────────────────────────────────────────────

CREATE TABLE users (
    user_id      UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    display_name TEXT NOT NULL,
    phone_hash   TEXT UNIQUE,                            -- SHA-256 of phone, PII-safe
    ward_id      TEXT NOT NULL REFERENCES wards(ward_id),
    total_score  INTEGER NOT NULL DEFAULT 0 CHECK (total_score >= 0),
    tier         TEXT NOT NULL DEFAULT 'Local Legend'
                     CHECK (tier IN ('Local Legend','Civic Guardian','Area Captain','Heritage Hero')),
    fcm_token    TEXT,                                   -- Firebase Cloud Messaging
    wa_phone     TEXT,                                   -- WhatsApp Business opt-in
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX users_ward_score_idx ON users(ward_id, total_score DESC);
CREATE INDEX users_tier_idx ON users(tier);

-- ── Immutable civic events ledger ────────────────────────────

CREATE TABLE civic_events (
    event_id    UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    user_id     UUID REFERENCES users(user_id) ON DELETE SET NULL,
    zone_id     TEXT REFERENCES zones(zone_id) ON DELETE SET NULL,
    device_id   TEXT NOT NULL,                          -- edge camera or phone ID
    event_type  TEXT NOT NULL,                          -- EventType enum value
    score_delta INTEGER NOT NULL,                       -- signed, e.g. +15 or -30
    confidence  NUMERIC(4,3) NOT NULL,                  -- YOLOv12 confidence 0.000–1.000
    location    GEOGRAPHY(POINT, 4326),
    latitude    DOUBLE PRECISION NOT NULL,
    longitude   DOUBLE PRECISION NOT NULL,
    frame_url   TEXT,                                   -- S3/MinIO reference frame
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Immutability: no UPDATE/DELETE allowed (enforced via trigger)
CREATE OR REPLACE FUNCTION prevent_event_mutation()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'civic_events is append-only';
END;
$$;

CREATE TRIGGER no_event_update
    BEFORE UPDATE OR DELETE ON civic_events
    FOR EACH ROW EXECUTE FUNCTION prevent_event_mutation();

-- Indexes for common queries
CREATE INDEX events_user_created_idx ON civic_events(user_id, created_at DESC);
CREATE INDEX events_zone_created_idx ON civic_events(zone_id, created_at DESC);
CREATE INDEX events_type_idx         ON civic_events(event_type);
CREATE INDEX events_location_idx     ON civic_events USING GIST(location);

-- ── Score snapshots (daily roll-up for analytics) ─────────────

CREATE TABLE score_snapshots (
    snapshot_id  BIGSERIAL PRIMARY KEY,
    user_id      UUID NOT NULL REFERENCES users(user_id),
    score_at_eod INTEGER NOT NULL,
    tier_at_eod  TEXT NOT NULL,
    snapshot_date DATE NOT NULL,
    UNIQUE(user_id, snapshot_date)
);

-- ── Leaderboard view ─────────────────────────────────────────

CREATE MATERIALIZED VIEW ward_leaderboard AS
SELECT
    u.ward_id,
    u.user_id,
    u.display_name,
    u.total_score,
    u.tier,
    RANK() OVER (PARTITION BY u.ward_id ORDER BY u.total_score DESC) AS ward_rank,
    COUNT(e.event_id) FILTER (WHERE e.event_type LIKE 'compliance%') AS total_compliances,
    COUNT(e.event_id) FILTER (WHERE e.event_type LIKE 'violation%')  AS total_violations,
    NOW() AS last_refreshed
FROM users u
LEFT JOIN civic_events e ON e.user_id = u.user_id
GROUP BY u.ward_id, u.user_id, u.display_name, u.total_score, u.tier;

CREATE UNIQUE INDEX lb_user_ward_idx ON ward_leaderboard(ward_id, user_id);

-- Refresh every 5 min via pg_cron:
-- SELECT cron.schedule('*/5 * * * *', $$REFRESH MATERIALIZED VIEW CONCURRENTLY ward_leaderboard$$);

-- ── Seed data ────────────────────────────────────────────────

INSERT INTO wards (ward_id, name) VALUES
    ('banjara-hills-ward-2', 'Banjara Hills'),
    ('hitec-city-ward-9',    'HITEC City'),
    ('jubilee-hills-ward-3', 'Jubilee Hills'),
    ('madhapur-ward-6',      'Madhapur');

INSERT INTO zones (zone_id, ward_id, name, zone_type, latitude, longitude) VALUES
    ('bh-jubilee-junction', 'banjara-hills-ward-2', 'Jubilee Hills Junction', 'junction', 17.4239, 78.4072),
    ('hitec-main-signal',   'hitec-city-ward-9',    'HITEC City Signal',      'junction', 17.4504, 78.3808),
    ('kondapur-hospital',   'hitec-city-ward-9',    'Kondapur Hospital Zone', 'hospital', 17.4599, 78.3647),
    ('kbr-park-east',       'jubilee-hills-ward-3', 'KBR Park East Gate',     'park',     17.4239, 78.4178);
