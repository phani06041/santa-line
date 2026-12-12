"""Merry Shipmas user counter (port of the organisers' Node snippet).

Counts real Linq senders only (never /api/brain). Sends a hashed id, never the
raw number. Fails silently; 3 s timeout; runs off the request path.
"""
import hashlib
import hmac
import logging
import os

import httpx

PROJECT_ID = "santa-line-dd7914"
URL = "https://app.merryshipmas.com/api/v1/public/users"
log = logging.getLogger("santaline.telemetry")
_seen: set[str] = set()  # one ping per person per process is enough


def hashed_person_id(key: str, sender: str) -> str:
    digest = hmac.new(key.encode(), f"{PROJECT_ID}:linq:{sender}".encode(), hashlib.sha256).hexdigest()
    return "u_" + digest[:24]


def track_user(sender: str) -> None:
    key = (os.environ.get("MS_INGEST_KEY") or "").strip()
    raw = str(sender or "").strip()
    if not key or not raw:
        return
    pid = hashed_person_id(key, raw)
    if pid in _seen:
        return
    try:
        r = httpx.post(URL, json={"project_id": PROJECT_ID, "channel": "linq", "hashed_person_id": pid},
                       headers={"X-MS-Ingest-Key": key}, timeout=3.0, follow_redirects=False)
        if r.status_code < 300:
            _seen.add(pid)
    except Exception:
        log.debug("telemetry ping failed", exc_info=True)
