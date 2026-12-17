import os
import json
import hmac
import hashlib
import logging
import uuid
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from pathlib import Path
from urllib.parse import parse_qsl

import psycopg
from flask import Flask, jsonify, request, send_from_directory
from psycopg.rows import dict_row

app = Flask(__name__, static_folder=".", static_url_path="")
logging.basicConfig(level=logging.INFO)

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
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','verified','rejected')),
    received_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    verified_at TIMESTAMPTZ
);
ALTER TABLE ad_events ADD COLUMN IF NOT EXISTS ymid TEXT;
ALTER TABLE ad_events ADD COLUMN IF NOT EXISTS estimated_price NUMERIC(16,8) NOT NULL DEFAULT 0;
ALTER TABLE ad_events ADD COLUMN IF NOT EXISTS event_type TEXT;
ALTER TABLE ad_events ADD COLUMN IF NOT EXISTS zone_id TEXT;
ALTER TABLE ad_events ADD COLUMN IF NOT EXISTS request_var TEXT;
CREATE UNIQUE INDEX IF NOT EXISTS idx_ad_events_ymid ON ad_events(ymid) WHERE ymid IS NOT NULL;
CREATE TABLE IF NOT EXISTS wallet_transactions (
    id BIGSERIAL PRIMARY KEY,
    telegram_user_id BIGINT NOT NULL REFERENCES app_users(telegram_user_id),
    amount NUMERIC(12,2) NOT NULL,
    transaction_type TEXT NOT NULL,
    reference_id TEXT NOT NULL UNIQUE,
    note TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS app_migrations (
    migration_key TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
WITH first_coin_migration AS (
    INSERT INTO app_migrations(migration_key)
    VALUES ('wallet_amounts_to_coins_v1')
    ON CONFLICT DO NOTHING
    RETURNING migration_key
)
UPDATE wallet_transactions
SET amount = amount * 100
WHERE EXISTS (SELECT 1 FROM first_coin_migration);
CREATE TABLE IF NOT EXISTS user_ad_counters (
    telegram_user_id BIGINT PRIMARY KEY REFERENCES app_users(telegram_user_id),
    verified_ad_count INTEGER NOT NULL DEFAULT 0 CHECK (verified_ad_count >= 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS referrals (
    id BIGSERIAL PRIMARY KEY,
    inviter_telegram_id BIGINT NOT NULL REFERENCES app_users(telegram_user_id),
    referred_telegram_id BIGINT NOT NULL UNIQUE REFERENCES app_users(telegram_user_id),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','verified','rejected')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    verified_at TIMESTAMPTZ,
    CHECK (inviter_telegram_id <> referred_telegram_id)
);
CREATE INDEX IF NOT EXISTS idx_ad_events_user_time ON ad_events(telegram_user_id, received_at DESC);
CREATE INDEX IF NOT EXISTS idx_wallet_transactions_user_time ON wallet_transactions(telegram_user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_referrals_inviter_status ON referrals(inviter_telegram_id, status);
CREATE TABLE IF NOT EXISTS referral_test_events (id BIGSERIAL PRIMARY KEY, owner_telegram_id BIGINT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
"""

def database_url():
    value = os.getenv("DATABASE_URL", "").strip()
    if value.startswith("postgres://"):
        value = "postgresql://" + value[len("postgres://"):]
    return value

def db_connect():
    url = database_url()
    if not url:
        raise RuntimeError("DATABASE_URL is not configured")
    return psycopg.connect(url, connect_timeout=10, row_factory=dict_row)

def initialize_database():
    with db_connect() as conn:
        conn.execute(SCHEMA_SQL)

_schema_ready = False
def ensure_schema():
    global _schema_ready
    if not _schema_ready:
        initialize_database()
        _schema_ready = True

def validate_init_data(raw):
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("Telegram authentication is not configured")
    if not raw or len(raw) > 12000:
        raise ValueError("Missing Telegram initData")
    pairs = dict(parse_qsl(raw, keep_blank_values=True, strict_parsing=True))
    received_hash = pairs.pop("hash", "")
    if not received_hash or len(received_hash) != 64:
        raise ValueError("Invalid Telegram signature")
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    calculated = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(calculated, received_hash):
        raise ValueError("Telegram signature check failed")
    try:
        auth_date = int(pairs.get("auth_date", "0"))
    except ValueError:
        raise ValueError("Invalid auth date")
    import time
    if auth_date <= 0 or abs(int(time.time()) - auth_date) > 86400:
        raise ValueError("Telegram session expired. Reopen the Mini App.")
    user_raw = pairs.get("user", "")
    try:
        user = json.loads(user_raw)
        user_id = int(user["id"])
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        raise ValueError("Telegram user information missing")
    if user_id <= 0:
        raise ValueError("Invalid Telegram user")
    return user, pairs.get("start_param", "")

def authenticated_user():
    raw = request.headers.get("X-Telegram-Init-Data", "")
    return validate_init_data(raw)

def register_user(user, start_param=""):
    user_id = int(user["id"])
    with db_connect() as conn:
        conn.execute(
            """INSERT INTO app_users(telegram_user_id, username, first_name, last_name, last_seen_at)
               VALUES (%s,%s,%s,%s,NOW())
               ON CONFLICT (telegram_user_id) DO UPDATE SET
                 username=EXCLUDED.username, first_name=EXCLUDED.first_name,
                 last_name=EXCLUDED.last_name, last_seen_at=NOW()""",
            (user_id, user.get("username"), user.get("first_name"), user.get("last_name"))
        )
        if start_param.startswith("ref_"):
            try:
                inviter_id = int(start_param[4:])
                if inviter_id > 0 and inviter_id != user_id:
                    conn.execute(
                        """INSERT INTO referrals(inviter_telegram_id,referred_telegram_id)
                           SELECT %s,%s WHERE EXISTS
                           (SELECT 1 FROM app_users WHERE telegram_user_id=%s)
                           ON CONFLICT (referred_telegram_id) DO NOTHING""",
                        (inviter_id, user_id, inviter_id)
                    )
            except ValueError:
                pass
    return user_id

def user_summary(user_id):
    with db_connect() as conn:
        row = conn.execute(
            """SELECT
                 COALESCE((SELECT SUM(amount) FROM wallet_transactions WHERE telegram_user_id=%s),0) AS balance,
                 COALESCE((SELECT SUM(amount) FROM wallet_transactions WHERE telegram_user_id=%s AND amount>0),0) AS total_earned,
                 COALESCE((SELECT verified_ad_count FROM user_ad_counters WHERE telegram_user_id=%s),0) AS ads,
                 (SELECT COUNT(*) FROM referrals WHERE inviter_telegram_id=%s AND status='verified') AS referrals""",
            (user_id, user_id, user_id, user_id)
        ).fetchone()
    leaderboard = []
    leaderboard_error = None
    try:
        with db_connect() as conn:
            leaders = conn.execute(
                """SELECT u.first_name, u.username, COUNT(r.id)::int AS referrals
                   FROM referrals r JOIN app_users u ON u.telegram_user_id=r.inviter_telegram_id
                   WHERE r.status='verified'
                     AND r.verified_at >= date_trunc('week', NOW())
                   GROUP BY u.telegram_user_id,u.first_name,u.username
                   ORDER BY referrals DESC, u.telegram_user_id ASC LIMIT 10"""
            ).fetchall()
        leaderboard = [
            {"name": (x["first_name"] or x["username"] or "Telegram user"), "referrals": x["referrals"]}
            for x in leaders
        ]
    except Exception:
        app.logger.exception("Weekly leaderboard query failed")
        leaderboard_error = "Weekly leaderboard is temporarily unavailable"
    result = {
        "balance": str(Decimal(row["balance"]).quantize(Decimal("0.01"))),
        "total_earned": str(Decimal(row["total_earned"]).quantize(Decimal("0.01"))),
        "verified_ads": int(row["ads"]),
        "verified_referrals": int(row["referrals"]),
        "leaderboard": leaderboard,
        "leaderboard_error": leaderboard_error,
        "is_owner": bool(os.getenv("OWNER_TELEGRAM_ID", "").strip()) and str(user_id) == os.getenv("OWNER_TELEGRAM_ID", "").strip(),
        "test_referrals": 0,
        "test_leaderboard": []
    }
    if result["is_owner"]:
        with db_connect() as conn:
            test_count = conn.execute(
                "SELECT COUNT(*)::int AS n FROM referral_test_events WHERE owner_telegram_id=%s",
                (user_id,)
            ).fetchone()["n"]
            owner = conn.execute(
                "SELECT COALESCE(first_name, username, 'Owner') AS name FROM app_users WHERE telegram_user_id=%s",
                (user_id,)
            ).fetchone()
        result["test_referrals"] = test_count
        if test_count > 0:
            result["test_leaderboard"] = [{
                "name": (owner["name"] if owner else "Owner") + " (TEST)",
                "referrals": test_count
            }]
    return result

@app.after_request
def secure_headers(response):
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response

@app.get("/")
def home():
    return send_from_directory(Path(__file__).parent, "index.html")

@app.get("/health")
def health():
    try:
        initialize_database()
        with db_connect() as conn:
            row = conn.execute("SELECT current_database() AS database_name, NOW() AS checked_at").fetchone()
        return jsonify(status="ok", database="connected", schema="ready",
                       database_name=row["database_name"], checked_at=row["checked_at"].isoformat())
    except Exception:
        app.logger.exception("Health/database check failed")
        return jsonify(status="degraded", database="not_connected"), 503

@app.get("/api/status")
def api_status():
    try:
        initialize_database()
        return jsonify(database="connected", schema="ready")
    except Exception:
        app.logger.exception("API status check failed")
        return jsonify(error="Backend unavailable"), 503

@app.post("/api/me")
def api_me():
    try:
        ensure_schema()
        user, start_param = authenticated_user()
        user_id = register_user(user, start_param)
        return jsonify(ok=True, user={"id": user_id, "first_name": user.get("first_name", ""),
                                      "username": user.get("username", "")},
                       **user_summary(user_id))
    except RuntimeError:
        return jsonify(error="Telegram authentication setup is incomplete"), 503
    except ValueError as exc:
        return jsonify(error=str(exc)), 401
    except Exception:
        app.logger.exception("User sync failed")
        return jsonify(error="Could not load account"), 503

@app.post("/api/owner/test-referral")
def owner_test_referral():
    try:
        ensure_schema()
        user, _ = authenticated_user()
        owner_id = os.getenv("OWNER_TELEGRAM_ID", "").strip()
        if not owner_id or str(user.get("id")) != owner_id:
            return jsonify(error="Not authorized"), 403
        with db_connect() as conn:
            conn.execute("INSERT INTO referral_test_events(owner_telegram_id) VALUES (%s)", (int(owner_id),))
        return jsonify(ok=True, message="Test referral added. No coins were credited.")
    except RuntimeError:
        return jsonify(error="Telegram authentication is not configured"), 503
    except ValueError as exc:
        return jsonify(error=str(exc)), 401
    except Exception:
        app.logger.exception("Owner test referral failed")
        return jsonify(error="Could not add test referral"), 503

@app.post("/api/ad/start")
def api_ad_start():
    try:
        ensure_schema()
        user, start_param = authenticated_user()
        user_id = register_user(user, start_param)
        ymid = uuid.uuid4().hex
        with db_connect() as conn:
            count = conn.execute(
                "SELECT verified_ad_count FROM user_ad_counters WHERE telegram_user_id=%s",
                (user_id,)
            ).fetchone()
            ad_number = (count["verified_ad_count"] if count else 0) + 1
            conn.execute(
                """INSERT INTO ad_events(provider,provider_event_id,ymid,telegram_user_id,ad_number,status)
                   VALUES ('monetag',%s,%s,%s,%s,'pending')""",
                ("pending:" + ymid, ymid, user_id, ad_number)
            )
        return jsonify(ok=True, ymid=ymid,
                       verified_ads=(count["verified_ad_count"] if count else 0))
    except RuntimeError:
        return jsonify(error="Telegram authentication setup is incomplete"), 503
    except ValueError as exc:
        return jsonify(error=str(exc)), 401
    except Exception:
        app.logger.exception("Could not create ad session")
        return jsonify(error="Could not start ad"), 503

@app.get("/postback")
def monetag_postback():
    try:
        ensure_schema()
    except Exception:
        app.logger.exception('Database schema setup failed')
        return 'retry', 503
    expected = os.getenv("POSTBACK_SECRET", "")
    supplied = request.args.get("secret", "")
    if not expected or not supplied or not hmac.compare_digest(expected, supplied):
        return "forbidden", 403
    ymid = request.args.get("ymid", "").strip()
    event_type = request.args.get("event_type", "")
    reward_event_type = request.args.get("reward_event_type", "")
    zone_id = request.args.get("zone_id", "")
    telegram_id = request.args.get("telegram_id", "")
    if not ymid or len(ymid) > 100:
        return "bad ymid", 400
    # Click events are analytics only; a reward can be granted only once for an impression.
    if event_type != "impression":
        return "ok", 200
    expected_zone = os.getenv("MONETAG_ZONE_ID", "12183521")
    if zone_id and zone_id != expected_zone:
        return "wrong zone", 403
    try:
        estimated = Decimal(request.args.get("estimated_price", "0") or "0")
        if not estimated.is_finite() or estimated < 0:
            return "bad price", 400
    except InvalidOperation:
        return "bad price", 400
    try:
        with db_connect() as conn:
            event = conn.execute(
                "SELECT * FROM ad_events WHERE ymid=%s FOR UPDATE", (ymid,)
            ).fetchone()
            if not event:
                # Unknown or fabricated ymid: do not create a wallet entry.
                return "unknown event", 404
            if telegram_id and telegram_id.isdigit() and int(telegram_id) != event["telegram_user_id"]:
                return "user mismatch", 403
            if event["status"] != "pending":
                return "ok", 200
            if reward_event_type != "valued":
                conn.execute(
                    """UPDATE ad_events SET status='rejected',event_type=%s,zone_id=%s,
                       estimated_price=%s,verified_at=NOW() WHERE ymid=%s""",
                    (event_type, zone_id, estimated, ymid)
                )
                return "ok", 200
            # Fixed coin reward: 300 coins for each Monetag-valued impression.
            # The postback remains the sole credit trigger; browser close/clicks never pay.
            reward = Decimal("300.00")
            conn.execute(
                """UPDATE ad_events SET status='verified',event_type=%s,zone_id=%s,
                   estimated_price=%s,reward_amount=%s,verified_at=NOW(),provider_event_id=%s
                   WHERE ymid=%s""",
                (event_type, zone_id, estimated, reward, "monetag:" + ymid, ymid)
            )
            conn.execute(
                """INSERT INTO user_ad_counters(telegram_user_id,verified_ad_count)
                   VALUES (%s,1) ON CONFLICT(telegram_user_id) DO UPDATE
                   SET verified_ad_count=user_ad_counters.verified_ad_count+1,updated_at=NOW()""",
                (event["telegram_user_id"],)
            )
            if reward > 0:
                conn.execute(
                    """INSERT INTO wallet_transactions(telegram_user_id,amount,transaction_type,
                       reference_id,note) VALUES (%s,%s,'ad_reward',%s,'Monetag valued impression')""",
                    (event["telegram_user_id"], reward, "monetag:" + ymid)
                )
            qualified = conn.execute(
                """UPDATE referrals SET status='verified',verified_at=NOW()
                   WHERE referred_telegram_id=%s AND status='pending'
                   RETURNING inviter_telegram_id,referred_telegram_id""",
                (event["telegram_user_id"],)
            ).fetchone()
            if qualified:
                inviter_id = int(qualified["inviter_telegram_id"])
                referred_id = int(qualified["referred_telegram_id"])
                # ₹5 to each side, only after the referred user's first paid/valued ad.
                conn.execute(
                    """INSERT INTO wallet_transactions
                       (telegram_user_id,amount,transaction_type,reference_id,note)
                       VALUES (%s,500,'referral_reward',%s,'Verified referral reward in coins')
                       ON CONFLICT (reference_id) DO NOTHING""",
                    (inviter_id, "referral:" + str(referred_id) + ":inviter")
                )
                conn.execute(
                    """INSERT INTO wallet_transactions
                       (telegram_user_id,amount,transaction_type,reference_id,note)
                       VALUES (%s,500,'referral_reward',%s,'New user verified referral reward in coins')
                       ON CONFLICT (reference_id) DO NOTHING""",
                    (referred_id, "referral:" + str(referred_id) + ":referred")
                )
                milestone = conn.execute(
                    """SELECT COUNT(*)::int AS n FROM referrals
                       WHERE inviter_telegram_id=%s AND status='verified'""",
                    (inviter_id,)
                ).fetchone()["n"]
                if milestone >= 10:
                    conn.execute(
                        """INSERT INTO wallet_transactions
                           (telegram_user_id,amount,transaction_type,reference_id,note)
                           VALUES (%s,10000,'referral_milestone',%s,'10 verified referrals milestone in coins')
                           ON CONFLICT (reference_id) DO NOTHING""",
                        (inviter_id, "referral_milestone:" + str(inviter_id) + ":10")
                    )
        return "ok", 200
    except Exception:
        app.logger.exception("Monetag postback processing failed")
        return "retry", 503

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
