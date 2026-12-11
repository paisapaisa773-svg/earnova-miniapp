import os
from pathlib import Path

import psycopg
from flask import Flask, jsonify, send_from_directory
from psycopg.rows import dict_row

app = Flask(__name__, static_folder=".", static_url_path="")

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS app_users (
    telegram_user_id BIGINT PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    last_name TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS ad_events (
    id BIGSERIAL PRIMARY KEY,
    provider TEXT NOT NULL,
    provider_event_id TEXT NOT NULL UNIQUE,
    telegram_user_id BIGINT NOT NULL REFERENCES app_users(telegram_user_id),
    ad_number INTEGER,
    reward_amount NUMERIC(12,2) NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'verified', 'rejected')),
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    verified_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS wallet_transactions (
    id BIGSERIAL PRIMARY KEY,
    telegram_user_id BIGINT NOT NULL REFERENCES app_users(telegram_user_id),
    amount NUMERIC(12,2) NOT NULL,
    transaction_type TEXT NOT NULL,
    reference_id TEXT NOT NULL UNIQUE,
    note TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS user_ad_counters (
    telegram_user_id BIGINT PRIMARY KEY REFERENCES app_users(telegram_user_id),
    verified_ad_count INTEGER NOT NULL DEFAULT 0 CHECK (verified_ad_count >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS referrals (
    id BIGSERIAL PRIMARY KEY,
    inviter_telegram_id BIGINT NOT NULL REFERENCES app_users(telegram_user_id),
    referred_telegram_id BIGINT NOT NULL UNIQUE REFERENCES app_users(telegram_user_id),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'verified', 'rejected')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    verified_at TIMESTAMPTZ,
    CHECK (inviter_telegram_id <> referred_telegram_id)
);

CREATE INDEX IF NOT EXISTS idx_ad_events_user_time
    ON ad_events (telegram_user_id, received_at DESC);
CREATE INDEX IF NOT EXISTS idx_wallet_transactions_user_time
    ON wallet_transactions (telegram_user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_referrals_inviter_status
    ON referrals (inviter_telegram_id, status);
"""

def database_url():
    value = os.getenv("DATABASE_URL", "").strip()
    if value.startswith("postgres://"):
        value = "postgresql://" + value[len("postgres://"):]
    return value

def initialize_database():
    url = database_url()
    if not url:
        raise RuntimeError("DATABASE_URL is not configured")
    with psycopg.connect(url, connect_timeout=10) as conn:
        conn.execute(SCHEMA_SQL)

@app.after_request
def prevent_webapp_cache(response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response

@app.get("/")
def home():
    return send_from_directory(Path(__file__).parent, "index.html")

@app.get("/health")
def health():
    try:
        initialize_database()
        with psycopg.connect(database_url(), connect_timeout=8, row_factory=dict_row) as conn:
            row = conn.execute("SELECT current_database() AS database_name, NOW() AS checked_at").fetchone()
        return jsonify({
            "status": "ok",
            "database": "connected",
            "schema": "ready",
            "database_name": row["database_name"],
            "checked_at": row["checked_at"].isoformat()
        })
    except Exception as exc:
        app.logger.exception("Health/database check failed")
        return jsonify({
            "status": "degraded",
            "database": "not_connected",
            "error": str(exc)[:240]
        }), 503

@app.get("/api/status")
def api_status():
    try:
        initialize_database()
        return jsonify({"database": "connected", "schema": "ready"})
    except Exception:
        app.logger.exception("API status check failed")
        return jsonify({"database": "not_connected", "schema": "not_confirmed"}), 503
