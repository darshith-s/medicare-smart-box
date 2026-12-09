"""SQLite database initialization, schema management, and seed data for MediCare."""

import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional

from backend.auth import hash_password
from backend.config import DEFAULT_DB_PATH


def utc_now_iso() -> str:
    """Return current UTC ISO-8601 timestamp without microseconds."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def get_connection(db_path: str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Open a SQLite connection configured with row factory and foreign keys."""
    parent = os.path.dirname(os.path.abspath(db_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('patient', 'guardian')),
    phone TEXT DEFAULT '',
    telegram_chat_id TEXT DEFAULT '',
    linked_patient_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    endpoint TEXT NOT NULL,
    keys_json TEXT DEFAULT '{}',
    device_label TEXT DEFAULT 'MediCare Mobile PWA',
    created_at TEXT NOT NULL,
    UNIQUE(user_id, endpoint)
);

CREATE TABLE IF NOT EXISTS devices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_uid TEXT NOT NULL UNIQUE,
    patient_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    api_key TEXT NOT NULL,
    wifi_ssid TEXT DEFAULT 'Home-WiFi',
    firmware_version TEXT DEFAULT '1.2.0-esp32',
    is_online INTEGER NOT NULL DEFAULT 1,
    last_seen_at TEXT NOT NULL,
    pending_command_json TEXT DEFAULT '{}',
    lcd_line1 TEXT DEFAULT 'MediCare Box OK',
    lcd_line2 TEXT DEFAULT 'All Compartments Ready',
    buzzer_active INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS compartments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    patient_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    compartment_number INTEGER NOT NULL CHECK(compartment_number >= 1 AND compartment_number <= 12),
    medicine_name TEXT NOT NULL,
    dosage_label TEXT DEFAULT '1 tablet',
    tablets_per_dose INTEGER NOT NULL DEFAULT 1 CHECK(tablets_per_dose >= 1),
    doses_per_day INTEGER NOT NULL DEFAULT 1 CHECK(doses_per_day >= 0),
    single_tablet_weight_g REAL NOT NULL DEFAULT 0.50 CHECK(single_tablet_weight_g > 0),
    tare_offset_g REAL NOT NULL DEFAULT 0.0,
    last_measured_weight_g REAL NOT NULL DEFAULT 0.0,
    estimated_tablets INTEGER NOT NULL DEFAULT 0 CHECK(estimated_tablets >= 0),
    min_threshold INTEGER NOT NULL DEFAULT 5 CHECK(min_threshold >= 0),
    max_capacity INTEGER NOT NULL DEFAULT 60 CHECK(max_capacity >= 1),
    led_state TEXT NOT NULL DEFAULT 'off' CHECK(led_state IN ('off', 'locate', 'reminder', 'low_stock', 'empty')),
    low_stock_alert_active INTEGER NOT NULL DEFAULT 0,
    empty_alert_active INTEGER NOT NULL DEFAULT 0,
    last_refill_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(device_id, compartment_number)
);

CREATE TABLE IF NOT EXISTS medicine_schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    compartment_id INTEGER NOT NULL REFERENCES compartments(id) ON DELETE CASCADE,
    scheduled_time TEXT NOT NULL,
    label TEXT DEFAULT 'Daily Dose',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dose_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    compartment_id INTEGER NOT NULL REFERENCES compartments(id) ON DELETE CASCADE,
    schedule_id INTEGER REFERENCES medicine_schedules(id) ON DELETE SET NULL,
    scheduled_for TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('taken', 'missed', 'pending')),
    source TEXT NOT NULL DEFAULT 'app' CHECK(source IN ('app', 'sensor', 'scheduler')),
    tablets_delta INTEGER NOT NULL DEFAULT 0,
    confirmed_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS stock_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    compartment_id INTEGER NOT NULL REFERENCES compartments(id) ON DELETE CASCADE,
    patient_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL CHECK(event_type IN ('sensor_reading', 'dose_taken', 'manual_correction', 'refill', 'offline_sync')),
    previous_tablets INTEGER NOT NULL,
    new_tablets INTEGER NOT NULL,
    delta_tablets INTEGER NOT NULL,
    raw_weight_g REAL,
    source TEXT NOT NULL DEFAULT 'app',
    idempotency_key TEXT,
    note TEXT DEFAULT '',
    recorded_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_stock_events_idempotency
ON stock_events(compartment_id, idempotency_key)
WHERE idempotency_key IS NOT NULL;

CREATE TABLE IF NOT EXISTS refill_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    compartment_id INTEGER NOT NULL REFERENCES compartments(id) ON DELETE CASCADE,
    patient_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    refilled_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    quantity_added INTEGER NOT NULL CHECK(quantity_added > 0),
    previous_tablets INTEGER NOT NULL,
    new_tablets INTEGER NOT NULL,
    refill_date TEXT NOT NULL,
    notes TEXT DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    recipient_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    recipient_role TEXT NOT NULL CHECK(recipient_role IN ('patient', 'guardian')),
    category TEXT NOT NULL CHECK(category IN ('stock_alert', 'missed_medicine', 'dose_reminder')),
    alert_type TEXT NOT NULL CHECK(alert_type IN ('LOW_STOCK', 'OUT_OF_STOCK', 'MISSED_DOSE', 'DOSE_REMINDER')),
    compartment_id INTEGER REFERENCES compartments(id) ON DELETE SET NULL,
    compartment_number INTEGER,
    medicine_name TEXT NOT NULL,
    estimated_remaining INTEGER,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    push_sent INTEGER NOT NULL DEFAULT 1,
    telegram_sent INTEGER NOT NULL DEFAULT 0,
    telegram_error TEXT DEFAULT '',
    acknowledged INTEGER NOT NULL DEFAULT 0,
    acknowledged_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    acknowledged_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS telegram_settings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
    bot_token TEXT DEFAULT '',
    caretaker_chat_id TEXT DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    api_base TEXT DEFAULT 'https://api.telegram.org',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS telegram_delivery_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    patient_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    notification_id INTEGER REFERENCES notifications(id) ON DELETE SET NULL,
    chat_id TEXT NOT NULL,
    message_text TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('sent', 'skipped', 'failed')),
    response_detail TEXT DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reminder_dispatch_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    schedule_id INTEGER NOT NULL REFERENCES medicine_schedules(id) ON DELETE CASCADE,
    dispatch_date TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(schedule_id, dispatch_date)
);
"""


def _migrate_schema(conn: sqlite3.Connection) -> None:
    """Safely upgrade an existing medicare.db created by an earlier version."""
    user_cols = {row["name"] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
    if "telegram_chat_id" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN telegram_chat_id TEXT DEFAULT ''")

    tg_cols = {row["name"] for row in conn.execute("PRAGMA table_info(telegram_settings)").fetchall()}
    if "caretaker_chat_id" not in tg_cols:
        conn.execute("ALTER TABLE telegram_settings ADD COLUMN caretaker_chat_id TEXT DEFAULT ''")

    notif_sql_row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='notifications'").fetchone()
    if notif_sql_row and "DOSE_REMINDER" not in (notif_sql_row["sql"] or ""):
        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.executescript(
            """
            ALTER TABLE notifications RENAME TO _notifications_old;
            CREATE TABLE notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                patient_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                recipient_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                recipient_role TEXT NOT NULL CHECK(recipient_role IN ('patient', 'guardian')),
                category TEXT NOT NULL CHECK(category IN ('stock_alert', 'missed_medicine', 'dose_reminder')),
                alert_type TEXT NOT NULL CHECK(alert_type IN ('LOW_STOCK', 'OUT_OF_STOCK', 'MISSED_DOSE', 'DOSE_REMINDER')),
                compartment_id INTEGER REFERENCES compartments(id) ON DELETE SET NULL,
                compartment_number INTEGER,
                medicine_name TEXT NOT NULL,
                estimated_remaining INTEGER,
                title TEXT NOT NULL,
                message TEXT NOT NULL,
                push_sent INTEGER NOT NULL DEFAULT 1,
                telegram_sent INTEGER NOT NULL DEFAULT 0,
                telegram_error TEXT DEFAULT '',
                acknowledged INTEGER NOT NULL DEFAULT 0,
                acknowledged_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                acknowledged_at TEXT,
                created_at TEXT NOT NULL
            );
            INSERT INTO notifications (
                id, patient_id, recipient_user_id, recipient_role, category, alert_type,
                compartment_id, compartment_number, medicine_name, estimated_remaining,
                title, message, push_sent, acknowledged, acknowledged_by_user_id, acknowledged_at, created_at
            )
            SELECT
                id, patient_id, recipient_user_id, recipient_role, category, alert_type,
                compartment_id, compartment_number, medicine_name, estimated_remaining,
                title, message, push_sent, acknowledged, acknowledged_by_user_id, acknowledged_at, created_at
            FROM _notifications_old;
            DROP TABLE _notifications_old;
            """
        )
        conn.execute("PRAGMA foreign_keys = ON;")


def init_db(db_path: str = DEFAULT_DB_PATH, seed: bool = True) -> sqlite3.Connection:
    """Create tables if missing, migrate older DBs, and optionally populate realistic MediCare seed data."""
    conn = get_connection(db_path)
    conn.executescript(SCHEMA_SQL)
    _migrate_schema(conn)
    conn.commit()
    if seed:
        _seed_if_empty(conn)
    return conn


def _seed_if_empty(conn: sqlite3.Connection) -> None:
    row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
    if row["cnt"] > 0:
        return

    now_dt = datetime.now(timezone.utc).replace(microsecond=0)
    now = now_dt.isoformat()
    days_ago_12 = (now_dt - timedelta(days=12)).isoformat()
    days_ago_5 = (now_dt - timedelta(days=5)).isoformat()
    days_ago_20 = (now_dt - timedelta(days=20)).isoformat()

    # 1. Patient + Guardian accounts (same existing MediCare auth system)
    cur = conn.execute(
        "INSERT INTO users (name, email, password_hash, role, phone, linked_patient_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("Arjun Sharma", "patient@medicare.app", hash_password("medicare123"), "patient", "+1-555-0142", None, now),
    )
    patient_id = cur.lastrowid

    cur = conn.execute(
        "INSERT INTO users (name, email, password_hash, role, phone, telegram_chat_id, linked_patient_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("Meera Sharma", "guardian@medicare.app", hash_password("guardian123"), "guardian", "+1-555-0199", os.environ.get("MEDICARE_TELEGRAM_CHAT_ID", ""), patient_id, now),
    )
    guardian_id = cur.lastrowid

    conn.execute(
        "INSERT INTO telegram_settings (patient_id, bot_token, enabled, api_base, updated_at) VALUES (?, ?, 1, 'https://api.telegram.org', ?)",
        (patient_id, os.environ.get("MEDICARE_TELEGRAM_BOT_TOKEN", ""), now),
    )

    # 2. Connected ESP32 Smart Medicine Box
    cur = conn.execute(
        """INSERT INTO devices
           (device_uid, patient_id, name, api_key, wifi_ssid, firmware_version, is_online, last_seen_at,
            pending_command_json, lcd_line1, lcd_line2, buzzer_active, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            "MEDBOX-ESP32-001",
            patient_id,
            "Living Room MediCare Box",
            "medbox-dev-key-001",
            "Sharma_Home_WiFi",
            "1.2.0-esp32",
            1,
            now,
            json.dumps({}),
            "C1 Metformin: 18",
            "Next: 08:00 PM Dose",
            0,
            now,
        ),
    )
    device_id = cur.lastrowid

    # 3. Four physical compartments with load-cell calibration weights
    compartments_seed = [
        (1, "Metformin 500mg", "1 tablet after meal", 1, 2, 0.55, 18, 6, 60, "off", 0, 0, days_ago_12),
        (2, "Amlodipine 5mg", "1 tablet morning", 1, 1, 0.32, 4, 5, 30, "low_stock", 1, 0, days_ago_20),
        (3, "Atorvastatin 10mg", "1 tablet bedtime", 1, 1, 0.40, 22, 5, 30, "off", 0, 0, days_ago_5),
        (4, "Vitamin D3 1000IU", "1 softgel morning", 1, 1, 0.48, 0, 4, 30, "empty", 1, 1, days_ago_20),
    ]
    comp_ids = {}
    for num, name, dosage, per_dose, per_day, weight_g, qty, thresh, cap, led, low_act, emp_act, refill_at in compartments_seed:
        measured_g = round(qty * weight_g, 2)
        cur = conn.execute(
            """INSERT INTO compartments
               (device_id, patient_id, compartment_number, medicine_name, dosage_label,
                tablets_per_dose, doses_per_day, single_tablet_weight_g, tare_offset_g,
                last_measured_weight_g, estimated_tablets, min_threshold, max_capacity,
                led_state, low_stock_alert_active, empty_alert_active, last_refill_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                device_id, patient_id, num, name, dosage,
                per_dose, per_day, weight_g, 0.0,
                measured_g, qty, thresh, cap,
                led, low_act, emp_act, refill_at, now,
            ),
        )
        comp_ids[num] = cur.lastrowid
        conn.execute(
            """INSERT INTO refill_history
               (compartment_id, patient_id, refilled_by_user_id, quantity_added, previous_tablets,
                new_tablets, refill_date, notes, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (comp_ids[num], patient_id, patient_id, max(qty, 15), 0, max(qty, 15), refill_at, "Initial box load", refill_at),
        )

    # 4. Schedules for MediCare adherence tracking
    schedules_seed = [
        (comp_ids[1], "08:00", "Morning Metformin"),
        (comp_ids[1], "20:00", "Evening Metformin"),
        (comp_ids[2], "08:00", "Morning BP Tablet"),
        (comp_ids[3], "21:30", "Bedtime Cholesterol"),
        (comp_ids[4], "09:00", "Morning Vitamin D3"),
    ]
    sched_ids = []
    for cid, sched_time, label in schedules_seed:
        cur = conn.execute(
            "INSERT INTO medicine_schedules (patient_id, compartment_id, scheduled_time, label, active, created_at) VALUES (?, ?, ?, ?, 1, ?)",
            (patient_id, cid, sched_time, label, now),
        )
        sched_ids.append(cur.lastrowid)

    # 5. Historical dose logs (taken + 1 missed dose for Guardian dashboard)
    conn.execute(
        """INSERT INTO dose_logs
           (patient_id, compartment_id, schedule_id, scheduled_for, status, source, tablets_delta, confirmed_at, created_at)
           VALUES (?, ?, ?, ?, 'taken', 'sensor', -1, ?, ?)""",
        (patient_id, comp_ids[1], sched_ids[0], (now_dt - timedelta(hours=6)).isoformat(), (now_dt - timedelta(hours=6)).isoformat(), now),
    )
    conn.execute(
        """INSERT INTO dose_logs
           (patient_id, compartment_id, schedule_id, scheduled_for, status, source, tablets_delta, confirmed_at, created_at)
           VALUES (?, ?, ?, ?, 'missed', 'scheduler', 0, NULL, ?)""",
        (patient_id, comp_ids[3], sched_ids[3], (now_dt - timedelta(hours=14)).isoformat(), (now_dt - timedelta(hours=13)).isoformat()),
    )

    # 6. Initial notifications demonstrating both Guardian categories + Patient stock alerts
    seed_notifications = [
        (
            patient_id, patient_id, "patient", "stock_alert", "LOW_STOCK",
            comp_ids[2], 2, "Amlodipine 5mg", 4,
            "Low Stock: Amlodipine 5mg (Compartment #2)",
            "Amlodipine 5mg in Compartment #2 is running low: ~4 tablets remaining (threshold: 5).",
        ),
        (
            patient_id, guardian_id, "guardian", "stock_alert", "LOW_STOCK",
            comp_ids[2], 2, "Amlodipine 5mg", 4,
            "Patient Low Stock: Amlodipine 5mg (Compartment #2)",
            "Arjun Sharma's Amlodipine 5mg in Compartment #2 is running low (~4 tablets remaining). Refill needed.",
        ),
        (
            patient_id, patient_id, "patient", "stock_alert", "OUT_OF_STOCK",
            comp_ids[4], 4, "Vitamin D3 1000IU", 0,
            "Empty Compartment: Vitamin D3 1000IU (Compartment #4)",
            "Compartment #4 (Vitamin D3 1000IU) is empty (0 tablets remaining). Please refill immediately.",
        ),
        (
            patient_id, guardian_id, "guardian", "stock_alert", "OUT_OF_STOCK",
            comp_ids[4], 4, "Vitamin D3 1000IU", 0,
            "Patient Out of Stock: Vitamin D3 1000IU (Compartment #4)",
            "Arjun Sharma's Compartment #4 (Vitamin D3 1000IU) is empty (0 tablets remaining).",
        ),
        (
            patient_id, guardian_id, "guardian", "missed_medicine", "MISSED_DOSE",
            comp_ids[3], 3, "Atorvastatin 10mg", 22,
            "Missed Medicine: Atorvastatin 10mg (Compartment #3)",
            "Arjun Sharma missed the scheduled 21:30 dose of Atorvastatin 10mg (Compartment #3). No tablet removal detected.",
        ),
    ]
    for p_id, rec_id, role, cat, a_type, c_id, c_num, med_name, rem, title, msg in seed_notifications:
        conn.execute(
            """INSERT INTO notifications
               (patient_id, recipient_user_id, recipient_role, category, alert_type,
                compartment_id, compartment_number, medicine_name, estimated_remaining,
                title, message, push_sent, acknowledged, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?)""",
            (p_id, rec_id, role, cat, a_type, c_id, c_num, med_name, rem, title, msg, now),
        )

    conn.commit()
