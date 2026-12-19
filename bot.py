import os
import json
import urllib.request
import urllib.error
import hmac
import hashlib
import logging
import uuid
import threading
import time
from datetime import timedelta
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
CREATE TABLE IF NOT EXISTS daily_ad_reward_settlements (
    settlement_date DATE PRIMARY KEY,
    settled_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS daily_ad_reward_config (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    campaign_started_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
INSERT INTO daily_ad_reward_config(id) VALUES (1) ON CONFLICT (id) DO NOTHING;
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
CREATE TABLE IF NOT EXISTS task_claims (
    id BIGSERIAL PRIMARY KEY,
    telegram_user_id BIGINT NOT NULL REFERENCES app_users(telegram_user_id),
    task_key TEXT NOT NULL,
    reward_amount NUMERIC(12,2) NOT NULL,
    claimed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    revoked_at TIMESTAMPTZ,
    UNIQUE (telegram_user_id, task_key)
);
ALTER TABLE task_claims ADD COLUMN IF NOT EXISTS revoked_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS broadcast_campaigns (
    id BIGSERIAL PRIMARY KEY,
    message TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'sending' CHECK (status IN ('sending','completed','failed')),
    total_count INTEGER NOT NULL DEFAULT 0,
    sent_count INTEGER NOT NULL DEFAULT 0,
    failed_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at TIMESTAMPTZ
);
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

def validate_init_data(raw, bot_token=None):
    token = (bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()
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

def authenticated_user(bot_token=None):
    raw = request.headers.get("X-Telegram-Init-Data", "")
    return validate_init_data(raw, bot_token=bot_token)

def telegram_api(method, payload, bot_token=None):
    token = (bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "")).strip()
    if not token:
        return {"ok": False, "description": "Bot token is not configured"}
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/{method}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=8) as response:
        return json.loads(response.read().decode("utf-8"))

def send_telegram_message(chat_id, message, reply_markup=None, bot_token=None):
    payload = {"chat_id": int(chat_id), "text": message}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        result = telegram_api("sendMessage", payload, bot_token=bot_token)
        if not result.get("ok"):
            app.logger.warning("Telegram message was not accepted: %s", result.get("description", "unknown error"))
        return bool(result.get("ok"))
    except Exception:
        app.logger.exception("Could not send Telegram message")
        return False

def telegram_webhook_secret():
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    return hashlib.sha256(("earnova-telegram-webhook:" + token).encode()).hexdigest() if token else ""

_webhook_setup_done = False
_admin_webhook_setup_done = False
def ensure_telegram_webhook():
    global _webhook_setup_done
    if _webhook_setup_done:
        return
    _webhook_setup_done = True
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        return
    base_url = os.getenv("RENDER_EXTERNAL_URL", "https://earnova-miniapp-qqgh.onrender.com").rstrip("/")
    try:
        result = telegram_api("setWebhook", {
            "url": base_url + "/telegram/webhook",
            "secret_token": telegram_webhook_secret(),
            "allowed_updates": ["message"],
            "drop_pending_updates": False
        })
        if not result.get("ok"):
            app.logger.warning("Telegram webhook setup failed: %s", result.get("description", "unknown error"))
        else:
            app.logger.info("Telegram referral webhook is configured")
    except Exception:
        app.logger.exception("Telegram webhook setup request failed")

def admin_telegram_webhook_secret():
    token = os.getenv("ADMIN_BOT_TOKEN", "").strip()
    return hashlib.sha256(("earnova-admin-webhook:" + token).encode()).hexdigest() if token else ""

def ensure_admin_telegram_webhook():
    global _admin_webhook_setup_done
    if _admin_webhook_setup_done:
        return
    _admin_webhook_setup_done = True
    token = os.getenv("ADMIN_BOT_TOKEN", "").strip()
    if not token:
        return
    base_url = os.getenv("RENDER_EXTERNAL_URL", "https://earnova-miniapp-qqgh.onrender.com").rstrip("/")
    try:
        result = telegram_api("setWebhook", {
            "url": base_url + "/telegram/admin-webhook",
            "secret_token": admin_telegram_webhook_secret(),
            "allowed_updates": ["message"],
            "drop_pending_updates": False
        }, bot_token=token)
        if not result.get("ok"):
            app.logger.warning("Admin Telegram webhook setup failed: %s", result.get("description", "unknown error"))
        else:
            app.logger.info("Admin Telegram webhook configured")
    except Exception:
        app.logger.exception("Could not configure Admin Telegram webhook")

def register_user(user, start_param=""):
    user_id = int(user["id"])
    referral = None
    with db_connect() as conn:
        # A referral can only be attributed on the user's first-ever registration.
        # Existing users pressing /start with a referral link must not become referrals.
        inserted = conn.execute(
            """INSERT INTO app_users(telegram_user_id, username, first_name, last_name, last_seen_at)
               VALUES (%s,%s,%s,%s,NOW())
               ON CONFLICT (telegram_user_id) DO NOTHING
               RETURNING telegram_user_id""",
            (user_id, user.get("username"), user.get("first_name"), user.get("last_name"))
        ).fetchone()
        is_new_user = bool(inserted)
        if not is_new_user:
            conn.execute(
                """UPDATE app_users SET username=%s, first_name=%s, last_name=%s, last_seen_at=NOW()
                   WHERE telegram_user_id=%s""",
                (user.get("username"), user.get("first_name"), user.get("last_name"), user_id)
            )
        if start_param.startswith("ref_"):
            try:
                inviter_id = int(start_param[4:])
                if inviter_id > 0 and inviter_id != user_id:
                    # Telegram may deliver start_param after the first Mini App
                    # initialization. Allow late attribution for a newly-created account
                    # for 24 hours, but never attach an older existing account.
                    recent_new_account = conn.execute(
                        """SELECT 1 FROM app_users
                           WHERE telegram_user_id=%s
                             AND created_at >= NOW() - INTERVAL '24 hours'""",
                        (user_id,)
                    ).fetchone()
                    existing_referral = conn.execute(
                        "SELECT 1 FROM referrals WHERE referred_telegram_id=%s",
                        (user_id,)
                    ).fetchone()
                    if (is_new_user or recent_new_account) and not existing_referral:
                        referral = conn.execute(
                            """INSERT INTO referrals(inviter_telegram_id,referred_telegram_id)
                               SELECT %s,%s WHERE EXISTS
                               (SELECT 1 FROM app_users WHERE telegram_user_id=%s)
                               ON CONFLICT (referred_telegram_id) DO NOTHING
                               RETURNING inviter_telegram_id""",
                            (inviter_id, user_id, inviter_id)
                        ).fetchone()
            except ValueError:
                pass
    return {"user_id": user_id, "is_new_user": is_new_user,
            "referral_created": bool(referral),
            "inviter_id": int(referral["inviter_telegram_id"]) if referral else None}

def settle_daily_ad_rewards():
    """Daily leaderboard prizes stay display-only until the owner funds and enables payouts.

    Completed days are marked processed so a later code change cannot accidentally
    back-pay unfunded historical leaderboard prizes.
    """
    with db_connect() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('earnova_daily_ads_settlement'))")
        config = conn.execute(
            """SELECT (campaign_started_at AT TIME ZONE 'Asia/Kolkata')::date AS start_date,
                      (NOW() AT TIME ZONE 'Asia/Kolkata')::date AS today
               FROM daily_ad_reward_config WHERE id=1"""
        ).fetchone()
        if not config:
            return
        day = config["start_date"]
        while day < config["today"]:
            conn.execute(
                """INSERT INTO daily_ad_reward_settlements(settlement_date)
                   VALUES (%s) ON CONFLICT (settlement_date) DO NOTHING""",
                (day,)
            )
            day += timedelta(days=1)

_daily_reward_scheduler_started = False
_daily_reward_scheduler_lock = threading.Lock()

def _daily_reward_scheduler_loop():
    while True:
        try:
            settle_daily_ad_rewards()
        except Exception:
            app.logger.exception("Automatic daily reward settlement check failed")
        time.sleep(30)

def start_daily_reward_scheduler():
    """Run a lightweight midnight settlement checker in the web worker."""
    global _daily_reward_scheduler_started
    with _daily_reward_scheduler_lock:
        if not _daily_reward_scheduler_started:
            thread = threading.Thread(
                target=_daily_reward_scheduler_loop,
                name="daily-reward-settlement",
                daemon=True
            )
            thread.start()
            _daily_reward_scheduler_started = True

def user_summary(user_id):
    start_daily_reward_scheduler()
    settle_daily_ad_rewards()
    with db_connect() as conn:
        row = conn.execute(
            """SELECT
                 COALESCE((SELECT SUM(amount) FROM wallet_transactions WHERE telegram_user_id=%s),0) AS balance,
                 COALESCE((SELECT SUM(amount) FROM wallet_transactions
                           WHERE telegram_user_id=%s
                             AND transaction_type NOT IN ('daily_ads_leaderboard','daily_ads_leaderboard_reversal')),0) AS total_earned,
                 COALESCE((SELECT verified_ad_count FROM user_ad_counters WHERE telegram_user_id=%s),0) AS ads,
                 (SELECT COUNT(*) FROM referrals WHERE inviter_telegram_id=%s AND status='verified') AS referrals,
                 ((SELECT COUNT(*) FROM ad_events WHERE telegram_user_id=%s AND status='verified') +
                  (SELECT COUNT(*) FROM task_claims WHERE telegram_user_id=%s AND revoked_at IS NULL))::int AS tasks_completed,
                 (SELECT COUNT(*) FROM referrals WHERE inviter_telegram_id=%s AND status='verified'
                    AND verified_at >= date_trunc('week', NOW()))::int AS weekly_verified_referrals""",
            (user_id, user_id, user_id, user_id, user_id, user_id, user_id)
        ).fetchone()
        referral_rows = conn.execute(
            """SELECT r.referred_telegram_id,
                      COALESCE(NULLIF(u.first_name,''), NULLIF(u.username,''), 'Telegram user') AS name,
                      r.status,
                      to_char(r.created_at AT TIME ZONE 'Asia/Kolkata', 'DD Mon YYYY · HH12:MI AM') AS joined_at,
                      (SELECT COUNT(*)::int FROM ad_events e
                       WHERE e.telegram_user_id=r.referred_telegram_id AND e.status='verified') AS verified_ads
               FROM referrals r JOIN app_users u ON u.telegram_user_id=r.referred_telegram_id
               WHERE r.inviter_telegram_id=%s
               ORDER BY r.created_at DESC LIMIT 100""",
            (user_id,)
        ).fetchall()
        incoming_referral = conn.execute(
            """SELECT r.status,
                      COALESCE(NULLIF(u.first_name,''), NULLIF(u.username,''), 'Friend') AS inviter_name,
                      (SELECT COUNT(*)::int FROM ad_events e
                       WHERE e.telegram_user_id=%s AND e.status='verified') AS verified_ads,
                      EXISTS(SELECT 1 FROM wallet_transactions wt
                             WHERE wt.reference_id=%s) AS reward_credited
               FROM referrals r JOIN app_users u ON u.telegram_user_id=r.inviter_telegram_id
               WHERE r.referred_telegram_id=%s LIMIT 1""",
            (user_id, "referral:" + str(user_id) + ":referred", user_id)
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
    with db_connect() as conn:
        daily_leaders = conn.execute(
            """SELECT u.telegram_user_id, u.first_name, u.username,
                      COUNT(e.id)::int - 10 AS ads
               FROM ad_events e JOIN app_users u ON u.telegram_user_id=e.telegram_user_id
               WHERE e.status='verified' AND e.event_type='impression'
                 AND (e.verified_at AT TIME ZONE 'Asia/Kolkata')::date
                     = (NOW() AT TIME ZONE 'Asia/Kolkata')::date
                 AND e.verified_at >= (SELECT campaign_started_at
                                       FROM daily_ad_reward_config WHERE id=1)
               GROUP BY u.telegram_user_id,u.first_name,u.username
               HAVING COUNT(e.id) >= 11
               ORDER BY ads DESC,u.telegram_user_id ASC LIMIT 10"""
        ).fetchall()
    with db_connect() as conn:
        my_daily_row = conn.execute(
            """SELECT COUNT(*)::int AS verified_ads
               FROM ad_events
               WHERE telegram_user_id=%s
                 AND status='verified' AND event_type='impression'
                 AND verified_at >= (SELECT campaign_started_at
                                      FROM daily_ad_reward_config WHERE id=1)
                 AND (verified_at AT TIME ZONE 'Asia/Kolkata')::date
                     = (NOW() AT TIME ZONE 'Asia/Kolkata')::date""",
            (user_id,)
        ).fetchone()
    today_daily_verified_ads = int(my_daily_row["verified_ads"] or 0)
    daily_rewards = [2500,1500,1000,750,500,400,300,200,150,100]
    daily_leaderboard = [
        {"user_id": int(x["telegram_user_id"]),
         "name": (x["first_name"] or x["username"] or "Telegram user"),
         "ads": int(x["ads"]), "reward": daily_rewards[i]}
        for i,x in enumerate(daily_leaders)
    ]
    with db_connect() as conn:
        transaction_rows = conn.execute(
            """SELECT amount, transaction_type, note,
                      to_char(created_at AT TIME ZONE 'Asia/Kolkata', 'DD Mon YYYY · HH12:MI AM') AS created_at
               FROM wallet_transactions
               WHERE telegram_user_id=%s
                 AND transaction_type NOT IN
                     ('daily_ads_leaderboard','daily_ads_leaderboard_reversal','task_reward_reversal')
                 AND (
                     transaction_type <> 'task_reward'
                     OR created_at > COALESCE(
                         (SELECT MAX(rev.created_at)
                          FROM wallet_transactions rev
                          WHERE rev.telegram_user_id=wallet_transactions.telegram_user_id
                            AND rev.transaction_type='task_reward_reversal'),
                         '-infinity'::timestamptz
                     )
                 )
               ORDER BY created_at DESC LIMIT 50""",
            (user_id,)
        ).fetchall()
    transaction_history = [
        {"amount": str(Decimal(x["amount"]).quantize(Decimal("0.01"))),
         "type": x["transaction_type"], "note": x["note"] or "",
         "created_at": x["created_at"]}
        for x in transaction_rows
    ]
    result = {
        "balance": str(Decimal(row["balance"]).quantize(Decimal("0.01"))),
        "total_earned": str(Decimal(row["total_earned"]).quantize(Decimal("0.01"))),
        "verified_ads": int(row["ads"]),
        "tasks_completed": int(row["tasks_completed"]),
        "verified_referrals": int(row["referrals"]),
        "weekly_verified_referrals": int(row["weekly_verified_referrals"]),
        "leaderboard": leaderboard,
        "daily_ads_leaderboard": daily_leaderboard,
        "today_daily_verified_ads": today_daily_verified_ads,
        "daily_qualification_ads": min(today_daily_verified_ads, 10),
        "daily_leaderboard_ads": max(0, today_daily_verified_ads - 10),
        "transaction_history": transaction_history,
        "leaderboard_error": leaderboard_error,
        "my_referrals": [
            {"name": x["name"], "status": x["status"], "joined_at": x["joined_at"],
             "verified_ads": int(x["verified_ads"] or 0)}
            for x in referral_rows
        ],
        "incoming_referral": ({
            "status": incoming_referral["status"],
            "inviter_name": incoming_referral["inviter_name"],
            "verified_ads": int(incoming_referral["verified_ads"] or 0),
            "reward_credited": bool(incoming_referral["reward_credited"])
        } if incoming_referral else None)
    }
    return result

@app.before_request
def configure_telegram_webhook_once():
    ensure_telegram_webhook()
    ensure_admin_telegram_webhook()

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

@app.post("/telegram/webhook")
def telegram_webhook():
    expected = telegram_webhook_secret()
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not expected or not hmac.compare_digest(expected, supplied):
        return jsonify(ok=False), 403
    update = request.get_json(silent=True) or {}
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    user = message.get("from") or {}
    text_value = (message.get("text") or "").strip()
    if chat.get("type") != "private" or not user.get("id") or not text_value.startswith("/start"):
        return jsonify(ok=True)
    parts = text_value.split(maxsplit=1)
    start_param = parts[1].split("@", 1)[0] if len(parts) > 1 else ""
    try:
        ensure_schema()
        registration = register_user(user, start_param)
        if registration["referral_created"]:
            referred_name = (user.get("first_name") or user.get("username") or "New User").strip()
            send_telegram_message(
                user["id"],
                "🎉 Welcome to EARNOVA! ❤️\n\n"
                "आपको एक दोस्त ने Refer किया है।\n"
                "🚀 Mini App खोलें और अपनी Earning शुरू करें।",
                {"inline_keyboard": [[{"text": "🚀 Open Mini App", "web_app": {"url": "https://earnova-miniapp-qqgh.onrender.com"}}]]}
            )
            send_telegram_message(
                registration["inviter_id"],
                "🎉 New User Joined!\n\n"
                "आपकी Referral Link से एक नया यूज़र EARNOVA में Join हुआ है। ❤️\n\n"
                f"👤 User: {referred_name}\n"
                f"🆔 Telegram ID: {int(user['id'])}\n"
                "🎁 Referral Status: Joined"
            )
        elif start_param.startswith("ref_"):
            # Existing accounts cannot be counted as a new referral.
            try:
                inviter_id = int(start_param[4:])
            except ValueError:
                inviter_id = 0
            if inviter_id > 0 and inviter_id != int(user["id"]):
                with db_connect() as conn:
                    inviter_exists = conn.execute(
                        "SELECT 1 FROM app_users WHERE telegram_user_id=%s",
                        (inviter_id,)
                    ).fetchone()
                if inviter_exists:
                    already_message = (
                        "⚠️ User Already Registered!\n\n"
                        "यह Telegram user पहले से EARNOVA इस्तेमाल कर रहा है।\n"
                        "इस referral को नया referral नहीं गिना जाएगा।"
                    )
                    send_telegram_message(user["id"], already_message)
                    send_telegram_message(inviter_id, already_message)
                else:
                    send_telegram_message(
                        user["id"],
                        "👋 Welcome to EARNOVA!\\nMini App खोलें और अपनी Earning शुरू करें।",
                        {"inline_keyboard": [[{"text": "🚀 Open Mini App", "web_app": {"url": "https://earnova-miniapp-qqgh.onrender.com"}}]]}
                    )
            else:
                send_telegram_message(
                    user["id"],
                    "👋 Welcome to EARNOVA!\\nMini App खोलें और अपनी Earning शुरू करें।",
                    {"inline_keyboard": [[{"text": "🚀 Open Mini App", "web_app": {"url": "https://earnova-miniapp-qqgh.onrender.com"}}]]}
                )
        else:
            send_telegram_message(
                user["id"],
                "👋 Welcome to EARNOVA!\\nMini App खोलें और अपनी Earning शुरू करें।",
                {"inline_keyboard": [[{"text": "🚀 Open Mini App", "web_app": {"url": "https://earnova-miniapp-qqgh.onrender.com"}}]]}
            )
    except Exception:
        app.logger.exception("Telegram /start update failed")
    return jsonify(ok=True)

def _admin_user_profile_text(target_user_id):
    """Build a compact owner-only report from provider-verified ad events."""
    with db_connect() as conn:
        p = conn.execute(
            """SELECT u.telegram_user_id,
                      COALESCE(NULLIF(u.first_name,''),NULLIF(u.username,''),'Telegram user') AS name,
                      u.username,u.created_at,u.last_seen_at,
                      COALESCE((SELECT SUM(amount) FROM wallet_transactions w WHERE w.telegram_user_id=u.telegram_user_id),0) AS wallet_balance,
                      (SELECT COUNT(*)::int FROM ad_events e WHERE e.telegram_user_id=u.telegram_user_id AND e.status='verified') AS verified_total,
                      (SELECT COUNT(*)::int FROM ad_events e WHERE e.telegram_user_id=u.telegram_user_id AND e.status='verified' AND e.event_type='impression' AND (e.verified_at AT TIME ZONE 'Asia/Kolkata')::date=(NOW() AT TIME ZONE 'Asia/Kolkata')::date) AS verified_today,
                      (SELECT COUNT(*)::int FROM ad_events e WHERE e.telegram_user_id=u.telegram_user_id AND e.status='pending' AND (e.received_at AT TIME ZONE 'Asia/Kolkata')::date=(NOW() AT TIME ZONE 'Asia/Kolkata')::date) AS pending_today,
                      (SELECT COUNT(*)::int FROM ad_events e WHERE e.telegram_user_id=u.telegram_user_id AND e.status='rejected' AND (e.received_at AT TIME ZONE 'Asia/Kolkata')::date=(NOW() AT TIME ZONE 'Asia/Kolkata')::date) AS rejected_today,
                      (SELECT COUNT(*)::int FROM ad_events e WHERE e.telegram_user_id=u.telegram_user_id AND e.status='pending') AS pending_total,
                      (SELECT COUNT(*)::int FROM ad_events e WHERE e.telegram_user_id=u.telegram_user_id AND e.status='rejected') AS rejected_total,
                      (SELECT COUNT(*)::int FROM referrals r WHERE r.inviter_telegram_id=u.telegram_user_id) AS referrals_total,
                      (SELECT COUNT(*)::int FROM referrals r WHERE r.inviter_telegram_id=u.telegram_user_id AND r.status='verified') AS referrals_verified,
                      (SELECT COUNT(*)::int FROM task_claims t WHERE t.telegram_user_id=u.telegram_user_id AND t.revoked_at IS NULL) AS tasks_done
               FROM app_users u WHERE u.telegram_user_id=%s""", (target_user_id,)
        ).fetchone()
        if not p:
            return "❌ इस Telegram ID का यूज़र नहीं मिला।"
        ads = conn.execute(
            """SELECT id,status,provider,event_type,reward_amount,
                      to_char(received_at AT TIME ZONE 'Asia/Kolkata','DD Mon · HH12:MI AM') AS event_time
               FROM ad_events WHERE telegram_user_id=%s ORDER BY received_at DESC LIMIT 12""",
            (target_user_id,)
        ).fetchall()
    joined=p["created_at"].strftime("%d %b %Y") if p["created_at"] else "—"
    last=p["last_seen_at"].strftime("%d %b %I:%M %p") if p["last_seen_at"] else "—"
    lines=[
        "👤 EARNOVA USER PROFILE","━━━━━━━━━━━━━━━━━━",
        "Name: "+str(p["name"]),
        "Username: @"+str(p["username"]) if p["username"] else "Username: —",
        "Telegram ID: "+str(p["telegram_user_id"]),
        "Joined: "+joined+" · Last active: "+last,"",
        "📺 ADS (IST)","Today verified: "+str(p["verified_today"]),
        "Today pending: "+str(p["pending_today"]),
        "Today rejected: "+str(p["rejected_today"]),
        "All-time verified: "+str(p["verified_total"]),
        "All-time pending: "+str(p["pending_total"]),
        "All-time rejected: "+str(p["rejected_total"]),"",
        "💰 WALLET & ACTIVITY",
        "Wallet: "+str(Decimal(p["wallet_balance"]).quantize(Decimal("0.01")))+" coins",
        "Referrals: "+str(p["referrals_total"])+" total / "+str(p["referrals_verified"])+" verified",
        "Tasks completed: "+str(p["tasks_done"]),"",
        "🕘 RECENT AD EVENTS (latest 12)"
    ]
    for ad in ads:
        lines.append("#"+str(ad["id"])+" · "+str(ad["status"]).upper()+" · "+str(ad["event_time"])+" · "+str(ad["provider"])+" · "+str(ad["event_type"] or "—")+" · "+str(ad["reward_amount"])+" coins")
    if not ads:
        lines.append("No ad events found.")
    lines.extend(["","⚠️ Verified का मतलब Monetag valued impression postback मिला। यह पूरे ad को देखने का प्रमाण नहीं है।"])
    return "\n".join(lines)


@app.post("/telegram/admin-webhook")
def admin_telegram_webhook():
    expected = admin_telegram_webhook_secret()
    supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not expected or not hmac.compare_digest(expected, supplied):
        return jsonify(ok=False), 403
    update = request.get_json(silent=True) or {}
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    user = message.get("from") or {}
    text_value = (message.get("text") or "").strip()
    if chat.get("type") == "private" and user.get("id") and str(user.get("id")) == os.getenv("ADMIN_TELEGRAM_ID", "7691713278") and text_value.split()[0].split("@")[0] == "/cancel_daily_rewards":
        try:
            with db_connect() as conn:
                rows = conn.execute(
                    """SELECT id,telegram_user_id,amount,reference_id
                       FROM wallet_transactions
                       WHERE transaction_type='daily_ads_leaderboard'
                         AND reference_id LIKE 'daily_ads:%'
                       ORDER BY id"""
                ).fetchall()
                reversed_count = 0
                reversed_total = Decimal("0")
                for row in rows:
                    result = conn.execute(
                        """INSERT INTO wallet_transactions
                           (telegram_user_id,amount,transaction_type,reference_id,note)
                           VALUES (%s,%s,'daily_ads_leaderboard_reversal',%s,%s)
                           ON CONFLICT (reference_id) DO NOTHING
                           RETURNING id""",
                        (row["telegram_user_id"], -Decimal(row["amount"]),
                         "daily_ads_reversal:" + str(row["id"]),
                         "Reversal of premature daily leaderboard reward transaction " + str(row["id"]))
                    ).fetchone()
                    if result:
                        reversed_count += 1
                        reversed_total += Decimal(row["amount"])
            send_telegram_message(user["id"],
                "✅ Daily Reward rollback complete.\\nReversed credits: " + str(reversed_count) +
                "\\nTotal coins reversed: " + str(reversed_total) +
                "\\nDaily Reward payouts are now paused.",
                bot_token=os.getenv("ADMIN_BOT_TOKEN", "").strip())
        except Exception as exc:
            app.logger.exception("Daily reward rollback failed")
            error_text = (str(exc) or exc.__class__.__name__)[:500]
            send_telegram_message(
                user["id"],
                "❌ Rollback failed: " + exc.__class__.__name__ + "\\n" + error_text +
                "\\nNo rollback confirmation was recorded. Please share this error with support.",
                bot_token=os.getenv("ADMIN_BOT_TOKEN", "").strip()
            )
        return jsonify(ok=True)

    if chat.get("type") == "private" and user.get("id") and str(user.get("id")) == os.getenv("ADMIN_TELEGRAM_ID", "7691713278"):
        command = text_value.split()[0].split("@")[0] if text_value else ""
        admin_token = os.getenv("ADMIN_BOT_TOKEN", "").strip()
        keyboard = {"keyboard":[[{"text":"👤 User Profile"},{"text":"👥 Referrals"}],[{"text":"🏆 Leaderboard"},{"text":"/help"}]],"resize_keyboard":True}
        if text_value == "👤 User Profile":
            send_telegram_message(user["id"], "👤 User Profile\\nअब Telegram User ID भेजें, जैसे 9298217535।\\nया /user 9298217535 लिखें।", keyboard, bot_token=admin_token)
            return jsonify(ok=True)
        if text_value == "👥 Referrals":
            command = "/referrals"
        elif text_value == "🏆 Leaderboard":
            command = "/leaderboard"
        if command == "/start":
            send_telegram_message(user["id"], "🛡️ EARNOVA Admin Menu\\nनीचे User Profile दबाकर यूज़र की रिपोर्ट देखो।\\nDirect: /user <telegram_id>", keyboard, bot_token=admin_token)
            return jsonify(ok=True)
        if command == "/user":
            parts = text_value.split()
            if len(parts) != 2 or not parts[1].isdigit() or not (5 <= len(parts[1]) <= 20):
                send_telegram_message(user["id"], "Format: /user 9298217535", keyboard, bot_token=admin_token)
            else:
                try:
                    send_telegram_message(user["id"], _admin_user_profile_text(int(parts[1])), keyboard, bot_token=admin_token)
                except Exception:
                    app.logger.exception("Admin user profile lookup failed")
                    send_telegram_message(user["id"], "❌ Profile load नहीं हो पाया।", keyboard, bot_token=admin_token)
            return jsonify(ok=True)
        if text_value.isdigit() and 5 <= len(text_value) <= 20:
            try:
                send_telegram_message(user["id"], _admin_user_profile_text(int(text_value)), keyboard, bot_token=admin_token)
            except Exception:
                app.logger.exception("Admin user profile lookup failed")
                send_telegram_message(user["id"], "❌ Profile load नहीं हो पाया।", keyboard, bot_token=admin_token)
            return jsonify(ok=True)
        if command == "/referrals":
            try:
                with db_connect() as conn:
                    pending = conn.execute(
                        """SELECT r.referred_telegram_id,r.inviter_telegram_id,
                                  COALESCE(NULLIF(ru.first_name,''),NULLIF(ru.username,''),'New user') AS referred_name,
                                  (SELECT COUNT(*)::int FROM ad_events e
                                   WHERE e.telegram_user_id=r.referred_telegram_id AND e.status='verified') AS ads,
                                  to_char(r.created_at AT TIME ZONE 'Asia/Kolkata','DD Mon HH12:MI AM') AS joined_at
                           FROM referrals r JOIN app_users ru ON ru.telegram_user_id=r.referred_telegram_id
                           WHERE r.status='pending' ORDER BY r.created_at DESC LIMIT 20"""
                    ).fetchall()
                    verified_count = conn.execute("SELECT COUNT(*)::int AS n FROM referrals WHERE status='verified'").fetchone()["n"]
                lines = ["👥 EARNOVA REFERRALS",
                         "Pending: " + str(len(pending)) + " shown",
                         "Verified total: " + str(verified_count), ""]
                if pending:
                    for item in pending:
                        lines.append("⏳ " + item["referred_name"] + " · ID " + str(item["referred_telegram_id"]))
                        lines.append("Inviter: " + str(item["inviter_telegram_id"]) +
                                     " · Verified ads: " + str(item["ads"]) + "/1")
                        lines.append("Joined: " + str(item["joined_at"]))
                else:
                    lines.append("No pending referrals right now.")
                lines.append("")
                lines.append("Auto-approval: the first Monetag-verified paid ad credits 500 coins to both users.")
                send_telegram_message(user["id"], "\n".join(lines), bot_token=admin_token)
            except Exception:
                app.logger.exception("Admin referrals command failed")
                send_telegram_message(user["id"], "Could not load referrals right now.", bot_token=admin_token)
            return jsonify(ok=True)
        if command == "/leaderboard":
            try:
                with db_connect() as conn:
                    leaders = conn.execute(
                        """SELECT u.telegram_user_id,
                                  COALESCE(NULLIF(u.first_name,''),NULLIF(u.username,''),'Telegram user') AS name,
                                  COUNT(r.id)::int AS referrals
                           FROM referrals r JOIN app_users u ON u.telegram_user_id=r.inviter_telegram_id
                           WHERE r.status='verified'
                             AND r.verified_at >= date_trunc('week', NOW())
                           GROUP BY u.telegram_user_id,u.first_name,u.username
                           ORDER BY referrals DESC,u.telegram_user_id ASC LIMIT 10"""
                    ).fetchall()
                lines = ["🏆 WEEKLY REFERRAL LEADERBOARD"]
                if leaders:
                    for rank, item in enumerate(leaders, 1):
                        lines.append(str(rank) + ". " + item["name"] + " — " + str(item["referrals"]) + " verified")
                else:
                    lines.append("No verified referrals yet this week.")
                send_telegram_message(user["id"], "\n".join(lines), bot_token=admin_token)
            except Exception:
                app.logger.exception("Admin leaderboard command failed")
                send_telegram_message(user["id"], "Could not load leaderboard right now.", bot_token=admin_token)
            return jsonify(ok=True)
        if command == "/help":
            send_telegram_message(user["id"],
                "🛡️ EARNOVA ADMIN COMMANDS\n/start — Open Admin Panel\n/referrals — Pending and verified referrals\n/leaderboard — Weekly referral leaderboard\n/help — This help",
                bot_token=admin_token)
            return jsonify(ok=True)
    if chat.get("type") == "private" and user.get("id") and text_value.startswith("/start"):
        admin_token = os.getenv("ADMIN_BOT_TOKEN", "").strip()
        send_telegram_message(
            user["id"],
            "🛡️ EARNOVA Admin Panel\\n\\nOwner dashboard खोलने के लिए नीचे बटन दबाएँ।",
            {"inline_keyboard": [[{"text": "🚀 Open Admin Panel", "web_app": {"url": "https://earnova-miniapp-qqgh.onrender.com/admin"}}]]},
            bot_token=admin_token
        )
    return jsonify(ok=True)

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

def sync_telegram_join_task(user_id):
    """Recheck membership for claimed users and reverse the one-time reward if they leave."""
    with db_connect() as conn:
        claim = conn.execute(
            """SELECT reward_amount, revoked_at FROM task_claims
               WHERE telegram_user_id=%s AND task_key='telegram_join_adsearning00'""",
            (user_id,)
        ).fetchone()
    if not claim:
        return {"state": "not_claimed"}
    if claim["revoked_at"] is not None:
        return {"state": "revoked"}
    channel = os.getenv("TELEGRAM_TASK_CHANNEL", "@adsearning00").strip()
    try:
        membership = telegram_api("getChatMember", {"chat_id": channel, "user_id": user_id})
    except Exception:
        app.logger.exception("Could not recheck Telegram channel membership")
        return {"state": "check_unavailable"}
    if not membership.get("ok"):
        app.logger.warning("Telegram membership recheck failed: %s", membership.get("description", "unknown"))
        return {"state": "check_unavailable"}
    member = membership.get("result") or {}
    status = member.get("status")
    is_member = status in ("creator", "administrator", "member") or (
        status == "restricted" and bool(member.get("is_member"))
    )
    if is_member:
        return {"state": "completed"}
    reward = Decimal(claim["reward_amount"])
    with db_connect() as conn:
        updated = conn.execute(
            """UPDATE task_claims SET revoked_at=NOW()
               WHERE telegram_user_id=%s AND task_key='telegram_join_adsearning00'
                 AND revoked_at IS NULL RETURNING reward_amount""",
            (user_id,)
        ).fetchone()
        if updated:
            conn.execute(
                """INSERT INTO wallet_transactions
                   (telegram_user_id,amount,transaction_type,reference_id,note)
                   VALUES (%s,%s,'task_reward_reversal',%s,
                           'Telegram channel membership removed; task reward reversed')
                   ON CONFLICT (reference_id) DO NOTHING""",
                (user_id, -Decimal(updated["reward_amount"]),
                 "task:telegram_join_adsearning00:reversal:" + str(user_id))
            )
    return {"state": "revoked"}



@app.get("/admin")
def admin_page():
    return send_from_directory(Path(__file__).parent, "admin.html")


@app.post("/api/admin/summary")
def api_admin_summary():
    try:
        ensure_schema()
        admin_token = os.getenv("ADMIN_BOT_TOKEN", "").strip()
        if not admin_token:
            return jsonify(error="Admin bot is not configured"), 503
        user, _ = authenticated_user(bot_token=admin_token)
        configured_admin = os.getenv("ADMIN_TELEGRAM_ID", "").strip()
        if not configured_admin:
            return jsonify(error="Admin access is not configured"), 503
        if str(user.get("id", "")) != configured_admin:
            return jsonify(error="Not authorized"), 403
        with db_connect() as conn:
            total_users = conn.execute("SELECT COUNT(*)::int AS n FROM app_users").fetchone()["n"]
            rows = conn.execute(
                """SELECT u.telegram_user_id,
                          COALESCE(NULLIF(u.first_name,''), NULLIF(u.username,''), 'Telegram user') AS name,
                          u.created_at AS joined_at,
                          COALESCE(w.wallet_balance,0) AS wallet_balance,
                          COALESCE(r.referrals,0)::int AS referrals,
                          COALESCE(p.pending_referrals,0)::int AS pending_referrals,
                          COALESCE(a.verified_ads,0)::int AS verified_ads
                   FROM app_users u
                   LEFT JOIN (
                       SELECT telegram_user_id, SUM(amount) AS wallet_balance
                       FROM wallet_transactions GROUP BY telegram_user_id
                   ) w ON w.telegram_user_id=u.telegram_user_id
                   LEFT JOIN (
                       SELECT inviter_telegram_id, COUNT(*) AS referrals
                       FROM referrals WHERE status='verified'
                       GROUP BY inviter_telegram_id
                   ) r ON r.inviter_telegram_id=u.telegram_user_id
                   LEFT JOIN (
                       SELECT inviter_telegram_id, COUNT(*) AS pending_referrals
                       FROM referrals WHERE status='pending'
                       GROUP BY inviter_telegram_id
                   ) p ON p.inviter_telegram_id=u.telegram_user_id
                   LEFT JOIN (
                       SELECT telegram_user_id, COUNT(*) AS verified_ads
                       FROM ad_events WHERE status='verified'
                       GROUP BY telegram_user_id
                   ) a ON a.telegram_user_id=u.telegram_user_id
                   ORDER BY u.created_at DESC"""
            ).fetchall()
        return jsonify(ok=True, total_users=total_users, users=[
            {"id": int(row["telegram_user_id"]), "name": row["name"],
             "wallet_balance": str(Decimal(row["wallet_balance"]).quantize(Decimal("0.01"))),
             "referrals": int(row["referrals"]),
             "pending_referrals": int(row["pending_referrals"]),
             "verified_ads": int(row["verified_ads"]),
             "joined_at": row["joined_at"].isoformat() if row["joined_at"] else None}
            for row in rows
        ])
    except RuntimeError:
        return jsonify(error="Telegram authentication setup is incomplete"), 503
    except ValueError as exc:
        return jsonify(error=str(exc)), 401
    except Exception:
        app.logger.exception("Admin summary request failed")
        return jsonify(error="Could not load admin data"), 503


def _run_broadcast_campaign(campaign_id):
    """Send one owner-approved broadcast to every registered Mini App user."""
    try:
        with db_connect() as conn:
            recipients = conn.execute(
                "SELECT telegram_user_id FROM app_users ORDER BY created_at ASC"
            ).fetchall()
            conn.execute(
                "UPDATE broadcast_campaigns SET total_count=%s WHERE id=%s",
                (len(recipients), campaign_id)
            )
            message = conn.execute(
                "SELECT message FROM broadcast_campaigns WHERE id=%s",
                (campaign_id,)
            ).fetchone()["message"]
        sent = failed = 0
        for recipient in recipients:
            if send_telegram_message(int(recipient["telegram_user_id"]), message):
                sent += 1
            else:
                failed += 1
            with db_connect() as conn:
                conn.execute(
                    """UPDATE broadcast_campaigns
                       SET sent_count=%s, failed_count=%s WHERE id=%s""",
                    (sent, failed, campaign_id)
                )
            time.sleep(0.05)
        with db_connect() as conn:
            conn.execute(
                """UPDATE broadcast_campaigns SET status='completed',completed_at=NOW()
                   WHERE id=%s""",
                (campaign_id,)
            )
    except Exception:
        app.logger.exception("Broadcast campaign %s failed", campaign_id)
        try:
            with db_connect() as conn:
                conn.execute(
                    "UPDATE broadcast_campaigns SET status='failed',completed_at=NOW() WHERE id=%s",
                    (campaign_id,)
                )
        except Exception:
            app.logger.exception("Could not mark broadcast campaign failed")


def _authenticate_admin_request():
    admin_token = os.getenv("ADMIN_BOT_TOKEN", "").strip()
    if not admin_token:
        raise RuntimeError("Admin bot is not configured")
    user, _ = authenticated_user(bot_token=admin_token)
    configured_admin = os.getenv("ADMIN_TELEGRAM_ID", "").strip()
    if not configured_admin or str(user.get("id", "")) != configured_admin:
        raise PermissionError("Not authorized")


@app.post("/api/admin/broadcast")
def api_admin_broadcast():
    try:
        ensure_schema()
        _authenticate_admin_request()
        data = request.get_json(silent=True) or {}
        message = str(data.get("message", "")).strip()
        if not message:
            return jsonify(error="Please enter a message."), 400
        if len(message) > 4000:
            return jsonify(error="Message must be 4000 characters or fewer."), 400
        with db_connect() as conn:
            active = conn.execute(
                "SELECT id FROM broadcast_campaigns WHERE status='sending' LIMIT 1"
            ).fetchone()
            if active:
                return jsonify(error="A broadcast is already running.", campaign_id=int(active["id"])), 409
            campaign = conn.execute(
                """INSERT INTO broadcast_campaigns(message,status)
                   VALUES (%s,'sending') RETURNING id""",
                (message,)
            ).fetchone()
            campaign_id = int(campaign["id"])
        threading.Thread(
            target=_run_broadcast_campaign,
            args=(campaign_id,),
            name=f"broadcast-{campaign_id}",
            daemon=True
        ).start()
        return jsonify(ok=True, campaign_id=campaign_id, status="sending"), 202
    except PermissionError as exc:
        return jsonify(error=str(exc)), 403
    except RuntimeError:
        return jsonify(error="Admin authentication setup is incomplete"), 503
    except ValueError as exc:
        return jsonify(error=str(exc)), 401
    except Exception:
        app.logger.exception("Could not start broadcast")
        return jsonify(error="Could not start broadcast."), 503


@app.post("/api/admin/broadcast/<int:campaign_id>")
def api_admin_broadcast_status(campaign_id):
    try:
        ensure_schema()
        _authenticate_admin_request()
        with db_connect() as conn:
            campaign = conn.execute(
                """SELECT id,status,total_count,sent_count,failed_count,created_at,completed_at
                   FROM broadcast_campaigns WHERE id=%s""",
                (campaign_id,)
            ).fetchone()
        if not campaign:
            return jsonify(error="Broadcast not found."), 404
        return jsonify(ok=True, campaign={
            "id": int(campaign["id"]), "status": campaign["status"],
            "total": int(campaign["total_count"]), "sent": int(campaign["sent_count"]),
            "failed": int(campaign["failed_count"]),
            "created_at": campaign["created_at"].isoformat(),
            "completed_at": campaign["completed_at"].isoformat() if campaign["completed_at"] else None
        })
    except PermissionError as exc:
        return jsonify(error=str(exc)), 403
    except RuntimeError:
        return jsonify(error="Admin authentication setup is incomplete"), 503
    except ValueError as exc:
        return jsonify(error=str(exc)), 401
    except Exception:
        app.logger.exception("Could not read broadcast status")
        return jsonify(error="Could not load broadcast status."), 503


@app.post("/api/admin/user/<int:target_user_id>")
def api_admin_user_detail(target_user_id):
    try:
        ensure_schema()
        admin_token = os.getenv("ADMIN_BOT_TOKEN", "").strip()
        if not admin_token:
            return jsonify(error="Admin bot is not configured"), 503
        user, _ = authenticated_user(bot_token=admin_token)
        if str(user.get("id", "")) != os.getenv("ADMIN_TELEGRAM_ID", "").strip():
            return jsonify(error="Not authorized"), 403
        with db_connect() as conn:
            profile = conn.execute(
                """SELECT u.telegram_user_id,
                          COALESCE(NULLIF(u.first_name,''),NULLIF(u.username,''),'Telegram user') AS name,
                          u.username,u.created_at,
                          COALESCE((SELECT SUM(amount) FROM wallet_transactions w
                                    WHERE w.telegram_user_id=u.telegram_user_id),0) AS wallet_balance,
                          (SELECT COUNT(*)::int FROM ad_events e
                           WHERE e.telegram_user_id=u.telegram_user_id AND e.status='verified') AS verified_ads,
                          (SELECT COUNT(*)::int FROM referrals r
                           WHERE r.inviter_telegram_id=u.telegram_user_id) AS total_referrals,
                          (SELECT COUNT(*)::int FROM referrals r
                           WHERE r.inviter_telegram_id=u.telegram_user_id AND r.status='verified') AS verified_referrals,
                          (SELECT COUNT(*)::int FROM referrals r
                           WHERE r.inviter_telegram_id=u.telegram_user_id AND r.status='pending') AS pending_referrals
                   FROM app_users u WHERE u.telegram_user_id=%s""",
                (target_user_id,)
            ).fetchone()
            if not profile:
                return jsonify(error="User not found"), 404
            ads = conn.execute(
                """SELECT id,provider,event_type,status,reward_amount,
                          to_char(received_at AT TIME ZONE 'Asia/Kolkata','DD Mon YYYY · HH12:MI:SS AM') AS received_at,
                          CASE WHEN verified_at IS NULL THEN NULL
                          ELSE to_char(verified_at AT TIME ZONE 'Asia/Kolkata','DD Mon YYYY · HH12:MI:SS AM') END AS verified_at
                   FROM ad_events WHERE telegram_user_id=%s
                   ORDER BY received_at DESC LIMIT 50""",
                (target_user_id,)
            ).fetchall()
            transactions = conn.execute(
                """SELECT amount,transaction_type,note,
                          to_char(created_at AT TIME ZONE 'Asia/Kolkata','DD Mon YYYY · HH12:MI:SS AM') AS created_at
                   FROM wallet_transactions WHERE telegram_user_id=%s
                   ORDER BY created_at DESC LIMIT 100""",
                (target_user_id,)
            ).fetchall()
            referrals = conn.execute(
                """SELECT r.referred_telegram_id,
                          COALESCE(NULLIF(u.first_name,''),NULLIF(u.username,''),'Telegram user') AS name,
                          r.status,
                          (SELECT COUNT(*)::int FROM ad_events e
                           WHERE e.telegram_user_id=r.referred_telegram_id AND e.status='verified') AS verified_ads,
                          to_char(r.created_at AT TIME ZONE 'Asia/Kolkata','DD Mon YYYY · HH12:MI AM') AS joined_at
                   FROM referrals r JOIN app_users u ON u.telegram_user_id=r.referred_telegram_id
                   WHERE r.inviter_telegram_id=%s ORDER BY r.created_at DESC LIMIT 100""",
                (target_user_id,)
            ).fetchall()
        return jsonify(ok=True,
            user={"id":int(profile["telegram_user_id"]),"name":profile["name"],
                  "username":profile["username"] or "",
                  "wallet_balance":str(Decimal(profile["wallet_balance"]).quantize(Decimal("0.01"))),
                  "verified_ads":int(profile["verified_ads"]),
                  "total_referrals":int(profile["total_referrals"]),
                  "verified_referrals":int(profile["verified_referrals"]),
                  "pending_referrals":int(profile["pending_referrals"]),
                  "joined_at":profile["created_at"].isoformat() if profile["created_at"] else None},
            ads=[{"id":int(x["id"]),"provider":x["provider"],"event_type":x["event_type"] or "—",
                  "status":x["status"],"reward":str(x["reward_amount"]),
                  "received_at":x["received_at"],"verified_at":x["verified_at"]} for x in ads],
            transactions=[{"amount":str(x["amount"]),"type":x["transaction_type"],
                           "note":x["note"] or "","created_at":x["created_at"]} for x in transactions],
            referrals=[{"id":int(x["referred_telegram_id"]),"name":x["name"],"status":x["status"],
                        "verified_ads":int(x["verified_ads"]),"joined_at":x["joined_at"]} for x in referrals])
    except RuntimeError:
        return jsonify(error="Telegram authentication setup is incomplete"), 503
    except ValueError as exc:
        return jsonify(error=str(exc)), 401
    except Exception:
        app.logger.exception("Admin user detail request failed")
        return jsonify(error="Could not load user history"), 503

@app.post("/api/me")
def api_me():
    try:
        ensure_schema()
        user, start_param = authenticated_user()
        registration = register_user(user, start_param)
        user_id = registration["user_id"]
        if start_param.startswith("ref_"):
            if registration["referral_created"]:
                inviter_id = registration["inviter_id"]
                referred_name = (user.get("first_name") or user.get("username") or "New User").strip()
                send_telegram_message(
                    user_id,
                    "🎉 Welcome to EARNOVA! ❤️\\n\\nआपको एक दोस्त ने Refer किया है।\\n🚀 Mini App खोलें और अपनी Earning शुरू करें।"
                )
                send_telegram_message(
                    inviter_id,
                    "🎉 New User Joined!\\n\\nआपकी Referral Link से एक नया यूज़र EARNOVA में Join हुआ है। ❤️\\n\\n"
                    f"👤 User: {referred_name}\\n🆔 Telegram ID: {user_id}\\n🎁 Referral Status: Pending\\n"
                    "📺 1 verified paid ad पूरा होने पर दोनों को 500 Coins मिलेंगे।"
                )
                send_telegram_message(
                    os.getenv("ADMIN_TELEGRAM_ID", "7691713278"),
                    "🆕 New referral registered\n"
                    f"👤 Referred user: {referred_name}\n🆔 ID: {user_id}\n"
                    f"👥 Inviter ID: {inviter_id}\n⏳ Status: Pending · Ads: 0/1",
                    bot_token=os.getenv("ADMIN_BOT_TOKEN", "").strip()
                )
            elif not registration["is_new_user"]:
                try:
                    inviter_id = int(start_param[4:])
                except ValueError:
                    inviter_id = 0
                if inviter_id > 0 and inviter_id != user_id:
                    with db_connect() as conn:
                        inviter_exists = conn.execute(
                            "SELECT 1 FROM app_users WHERE telegram_user_id=%s",
                            (inviter_id,)
                        ).fetchone()
                    if inviter_exists:
                        already_message = (
                            "⚠️ User Already Registered!\\n\\n"
                            "यह Telegram user पहले से EARNOVA इस्तेमाल कर रहा है।\\n"
                            "इस referral को नया referral नहीं गिना जाएगा।"
                        )
                        send_telegram_message(user_id, already_message)
                        send_telegram_message(inviter_id, already_message)
        join_task = sync_telegram_join_task(user_id)
        return jsonify(ok=True, user={"id": user_id, "first_name": user.get("first_name", ""),
                                      "username": user.get("username", "")},
                       referral_joined=registration["referral_created"],
                       telegram_join_task=join_task,
                       **user_summary(user_id))
    except RuntimeError:
        return jsonify(error="Telegram authentication setup is incomplete"), 503
    except ValueError as exc:
        return jsonify(error=str(exc)), 401
    except Exception:
        app.logger.exception("User sync failed")
        return jsonify(error="Could not load account"), 503

@app.post("/api/task/telegram-join/verify")
def api_verify_telegram_join():
    try:
        ensure_schema()
        user, _ = authenticated_user()
        user_id = int(user["id"])
        register_user(user)
        channel = os.getenv("TELEGRAM_TASK_CHANNEL", "@adsearning00").strip()
        membership = telegram_api("getChatMember", {
            "chat_id": channel,
            "user_id": user_id
        })
        if not membership.get("ok"):
            description = membership.get("description", "Membership could not be checked")
            app.logger.warning("Channel membership check failed: %s", description)
            return jsonify(error="Membership check unavailable. Please contact support if this continues."), 503
        member = membership.get("result") or {}
        status = member.get("status")
        is_member = status in ("creator", "administrator", "member") or (
            status == "restricted" and bool(member.get("is_member"))
        )
        if not is_member:
            return jsonify(error="Please join @adsearning00 first, then tap Verify Join."), 403
        with db_connect() as conn:
            claim = conn.execute(
                """SELECT id, reward_amount, revoked_at FROM task_claims
                   WHERE telegram_user_id=%s AND task_key='telegram_join_adsearning00'
                   FOR UPDATE""",
                (user_id,)
            ).fetchone()
            if claim and claim["revoked_at"] is None:
                return jsonify(ok=True, already_claimed=True, credited=False)
            if claim:
                # The user left the channel, the previous reward was reversed,
                # and they have now rejoined. Reactivate the same task claim.
                conn.execute(
                    """UPDATE task_claims SET revoked_at=NULL, claimed_at=NOW()
                       WHERE id=%s""",
                    (claim["id"],)
                )
            else:
                conn.execute(
                    """INSERT INTO task_claims(telegram_user_id,task_key,reward_amount)
                       VALUES (%s,'telegram_join_adsearning00',1000)""",
                    (user_id,)
                )
            conn.execute(
                """INSERT INTO wallet_transactions
                   (telegram_user_id,amount,transaction_type,reference_id,note)
                   VALUES (%s,1000,'task_reward',%s,'Telegram channel join task reward/reclaim')""",
                (user_id, "task:telegram_join_adsearning00:" + str(user_id) + ":" + uuid.uuid4().hex)
            )
        return jsonify(ok=True, credited=True, already_claimed=False, reward=1000)
    except RuntimeError:
        return jsonify(error="Telegram authentication setup is incomplete"), 503
    except ValueError as exc:
        return jsonify(error=str(exc)), 401
    except Exception:
        app.logger.exception("Telegram join task verification failed")
        return jsonify(error="Could not verify channel membership right now. Please try again."), 503


@app.post("/api/ad/start")
def api_ad_start():
    try:
        ensure_schema()
        user, start_param = authenticated_user()
        user_id = register_user(user, start_param)["user_id"]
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
                send_telegram_message(
                    inviter_id,
                    "✅ Referral Verified!\n"
                    f"New user ID: {referred_id}\n"
                    "First Monetag-verified paid ad completed. 500 Coins credited to your wallet."
                )
                send_telegram_message(
                    referred_id,
                    "🎉 Referral Bonus Unlocked!\n"
                    "Your first Monetag-verified paid ad is confirmed. 500 Coins credited to your wallet."
                )
                send_telegram_message(
                    os.getenv("ADMIN_TELEGRAM_ID", "7691713278"),
                    "✅ Referral auto-approved\n"
                    f"Referred user ID: {referred_id}\nInviter ID: {inviter_id}\n"
                    "Verified paid ad: 1/1 · 500 Coins credited to both users.",
                    bot_token=os.getenv("ADMIN_BOT_TOKEN", "").strip()
                )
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
