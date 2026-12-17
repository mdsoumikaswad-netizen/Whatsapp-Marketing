"""SQLite storage. One file, created automatically on first start."""
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from flask import g

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS companies(
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    country_code TEXT NOT NULL DEFAULT '880',
    timezone TEXT NOT NULL DEFAULT 'Asia/Dhaka',
    phone_number_id TEXT NOT NULL DEFAULT '',
    waba_id TEXT NOT NULL DEFAULT '',
    access_token_enc TEXT NOT NULL DEFAULT '',
    api_version TEXT NOT NULL DEFAULT 'v23.0',
    send_rate INTEGER NOT NULL DEFAULT 10,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users(
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('owner','admin','staff')),
    company_id INTEGER REFERENCES companies(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contacts(
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    phone TEXT NOT NULL,
    tags TEXT NOT NULL DEFAULT '',
    consent_at TEXT NOT NULL,
    consent_source TEXT NOT NULL,
    opted_in INTEGER NOT NULL DEFAULT 1,
    opted_out_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(company_id, phone)
);
CREATE TABLE IF NOT EXISTS templates(
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    language TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    parameter_format TEXT NOT NULL DEFAULT 'POSITIONAL',
    components_json TEXT NOT NULL DEFAULT '[]',
    synced_at TEXT NOT NULL,
    UNIQUE(company_id, name, language)
);
CREATE TABLE IF NOT EXISTS campaigns(
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    template_id INTEGER NOT NULL REFERENCES templates(id),
    audience_tag TEXT NOT NULL DEFAULT '',
    var_map_json TEXT NOT NULL DEFAULT '{}',
    header_media_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    scheduled_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    error TEXT NOT NULL DEFAULT '',
    created_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages(
    id INTEGER PRIMARY KEY,
    campaign_id INTEGER NOT NULL REFERENCES campaigns(id) ON DELETE CASCADE,
    company_id INTEGER NOT NULL,
    contact_id INTEGER NOT NULL REFERENCES contacts(id) ON DELETE CASCADE,
    phone TEXT NOT NULL,
    status TEXT NOT NULL,
    wa_message_id TEXT,
    error TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    UNIQUE(campaign_id, contact_id)
);
CREATE INDEX IF NOT EXISTS idx_messages_wamid ON messages(wa_message_id);
CREATE INDEX IF NOT EXISTS idx_messages_queue ON messages(campaign_id, status);
CREATE TABLE IF NOT EXISTS inbound(
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    phone TEXT NOT NULL,
    contact_id INTEGER,
    direction TEXT NOT NULL DEFAULT 'in',
    body TEXT NOT NULL,
    wa_message_id TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_inbound_company ON inbound(company_id, created_at);
"""


def utcnow():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def db_path():
    return Path(os.environ.get("DATABASE_PATH") or Path.cwd() / "data" / "campaigns.db")


def connect():
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    conn = connect()
    try:
        mode = os.environ.get("SQLITE_JOURNAL_MODE", "WAL").upper()
        if mode in ("WAL", "DELETE", "TRUNCATE"):
            conn.execute(f"PRAGMA journal_mode={mode}")
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


def close_db(_exc=None):
    conn = g.pop("db", None)
    if conn is not None:
        conn.commit()
        conn.close()


def get_setting(conn, key, default=""):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn, key, value):
    conn.execute(
        "INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
