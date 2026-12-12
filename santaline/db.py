"""SQLite storage for Santa Line.

Raw phone numbers are never stored in plain text: members are keyed by an HMAC
hash, and the number needed for sending is kept Fernet-encrypted.
"""
import os
import sqlite3
import threading

SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY,
    code TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    budget TEXT,
    date TEXT,                -- exchange date as the organiser typed it / parsed ISO
    organiser_hash TEXT NOT NULL,
    drawn INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'linq',  -- 'linq' (real texts) or 'brain' (browser test)
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS members (
    id INTEGER PRIMARY KEY,
    group_id INTEGER NOT NULL REFERENCES groups(id),
    phone_hash TEXT NOT NULL,
    phone_enc TEXT NOT NULL,
    name TEXT NOT NULL,
    wishlist TEXT,
    santa_for_member_id INTEGER REFERENCES members(id),
    bought INTEGER NOT NULL DEFAULT 0,
    joined_at REAL NOT NULL,
    UNIQUE (group_id, phone_hash)
);
-- Which group a phone's commands apply to (people can be in several groups).
CREATE TABLE IF NOT EXISTS users (
    phone_hash TEXT PRIMARY KEY,
    active_group_id INTEGER REFERENCES groups(id),
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    direction TEXT NOT NULL,      -- 'in' or 'out'
    actor TEXT NOT NULL,          -- redacted label, e.g. 'Santa A'
    text_redacted TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'linq'
);
-- Webhook ids already processed, to drop retries and replays.
CREATE TABLE IF NOT EXISTS webhook_seen (
    id TEXT PRIMARY KEY,
    ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_members_group ON members(group_id);
CREATE INDEX IF NOT EXISTS idx_turns_ts ON turns(ts);
"""

_lock = threading.RLock()
_conn = None
_conn_path = None


def get_conn() -> sqlite3.Connection:
    """One shared connection, guarded by a lock (traffic is tiny)."""
    global _conn, _conn_path
    path = os.environ.get("SANTA_DB_PATH", "santaline.db")
    if _conn is None or _conn_path != path:
        _conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA foreign_keys = ON")
        if path != ":memory:":
            _conn.execute("PRAGMA journal_mode = WAL")
        _conn.executescript(SCHEMA)
        _conn_path = path
    return _conn


def reset_for_tests(path: str = ":memory:"):
    global _conn
    os.environ["SANTA_DB_PATH"] = path
    if _conn is not None:
        _conn.close()
    _conn = None
    return get_conn()


class tx:
    """`with tx() as c:` runs a block in one locked transaction."""

    def __enter__(self):
        _lock.acquire()
        self.c = get_conn()
        self.c.execute("BEGIN IMMEDIATE")
        return self.c

    def __exit__(self, exc_type, exc, tb):
        try:
            self.c.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            _lock.release()
        return False
