"""SQLite storage for Santa Line.

Raw phone numbers are never stored in plain text: members are keyed by an HMAC
hash, and the number needed for sending is kept Fernet-encrypted.

Backends (same pattern as CityPulse):
  - plain local SQLite file (default)
  - Turso via a libsql embedded replica when TURSO_DATABASE_URL is set: reads
    come from a local copy, writes go to Turso, so groups survive Render
    free-tier restarts and redeploys.
"""
import os
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY,
    code TEXT UNIQUE NOT NULL,
    name TEXT NOT NULL,
    budget TEXT,
    date TEXT,                -- exchange date, ISO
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
-- One row per real iMessage sent, for the sandbox message budget.
CREATE TABLE IF NOT EXISTS send_log (
    id INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    phone_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_send_log_ts ON send_log(ts);
CREATE INDEX IF NOT EXISTS idx_members_group ON members(group_id);
CREATE INDEX IF NOT EXISTS idx_turns_ts ON turns(ts);
"""

_lock = threading.RLock()
_raw = None
_backend = ""


class Row(dict):
    """dict that also allows row[0], like sqlite3.Row."""

    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


class _Cursor:
    def __init__(self, cur):
        self._cur = cur

    @property
    def lastrowid(self):
        return self._cur.lastrowid

    def _row(self, t):
        if t is None:
            return None
        return Row(zip([d[0] for d in self._cur.description], t))

    def fetchone(self):
        return self._row(self._cur.fetchone())

    def fetchall(self):
        return [self._row(t) for t in self._cur.fetchall()]


class _Cached:
    """A finished SELECT result, replayable like a cursor."""

    def __init__(self, rows):
        self._rows = rows
        self.lastrowid = None

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _Conn:
    """Within one transaction, identical SELECTs are answered from memory until
    the next write. On Turso every statement can be a network round trip, so
    this matters more than it looks."""

    def __init__(self, raw):
        self.raw = raw
        self._cache = {}

    def execute(self, sql, params=()):
        params = tuple(params)
        is_read = sql.lstrip()[:6].upper() == "SELECT"
        if is_read:
            key = (sql, params)
            if key not in self._cache:
                self._cache[key] = _Cursor(self.raw.execute(sql, params)).fetchall()
            return _Cached(self._cache[key])
        self._cache.clear()
        return _Cursor(self.raw.execute(sql, params))

    def executemany(self, sql, seq):
        self._cache.clear()
        return self.raw.executemany(sql, list(seq))


def _path() -> str:
    return os.environ.get("SANTA_DB_PATH", "santaline.db")


def _open():
    global _backend
    path = _path()
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    url = os.environ.get("TURSO_DATABASE_URL", "").strip()
    if url:
        import libsql  # pip install libsql

        raw = libsql.connect(path, sync_url=url,
                             auth_token=os.environ.get("TURSO_AUTH_TOKEN", "").strip())
        raw.sync()
        _backend = "turso"
    else:
        raw = sqlite3.connect(path, timeout=10, check_same_thread=False)
        if path != ":memory:":
            raw.execute("PRAGMA journal_mode=WAL")
        _backend = "sqlite"
    raw.executescript(SCHEMA)
    raw.commit()
    return raw


def backend() -> str:
    return _backend


def reset_for_tests(path: str = ":memory:"):
    global _raw
    with _lock:
        os.environ["SANTA_DB_PATH"] = path
        if _raw is not None:
            try:
                _raw.close()
            except Exception:
                pass
        _raw = None


class tx:
    """`with tx() as c:` runs a block in one locked transaction."""

    def __enter__(self):
        global _raw
        _lock.acquire()
        try:
            if _raw is None:
                _raw = _open()
        except Exception:
            _lock.release()
            raise
        return _Conn(_raw)

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type:
                _raw.rollback()
            else:
                _raw.commit()
        finally:
            _lock.release()
        return False
