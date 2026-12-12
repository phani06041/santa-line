"""Outbound message budget for the Linq sandbox (100 messages total).

Only real texts (source='linq') go through this; /api/brain never sends.
Every limit is an env var so it can be tuned on Render without a deploy of
new code. Dropped messages get no reply at all, since a "slow down" reply
would itself spend a message.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass

from . import crypto, db
from .handler import parse_command


INVITE_ONLY_REPLY = ("🎅 Santa Line is invite-only right now. Ask your organiser for a "
                     "join code, then text JOIN <code> <your name>.")
OUT_OF_MESSAGES_REPLY = ("🎅 Santa Line is out of messages for today, so names can't be "
                         "drawn right now. Try DRAW again tomorrow!")


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def limits() -> dict:
    return {
        "total_cap": _int("SANTA_TOTAL_CAP", 90),         # lifetime sends (sandbox is 100)
        "daily_cap": _int("SANTA_DAILY_CAP", 40),         # sends per UTC day
        "reserve": _int("SANTA_RESERVE", 20),             # last N kept for people already in a group
        "phone_hourly": _int("SANTA_PHONE_HOURLY", 8),    # replies to one phone per hour
        "stranger_daily": _int("SANTA_STRANGER_DAILY", 2),  # replies per day to someone in no group
    }


def _organisers() -> set[str]:
    raw = os.environ.get("SANTA_ORGANISERS", "")
    return {crypto.phone_hash(p) for p in raw.split(",") if p.strip()}


def _day_start(now: float) -> float:
    return now - (now % 86400)


def usage(now: float | None = None) -> dict:
    now = now or time.time()
    lim = limits()
    with db.tx() as c:
        total = c.execute("SELECT COUNT(*) AS n FROM send_log").fetchone()["n"]
        today = c.execute("SELECT COUNT(*) AS n FROM send_log WHERE ts>=?", (_day_start(now),)).fetchone()["n"]
    return {"sent_total": total, "sent_today": today,
            "left_total": max(0, lim["total_cap"] - total),
            "left_today": max(0, lim["daily_cap"] - today),
            "invite_only": bool(_organisers())}


def _left(c, now, lim) -> int:
    total = c.execute("SELECT COUNT(*) AS n FROM send_log").fetchone()["n"]
    today = c.execute("SELECT COUNT(*) AS n FROM send_log WHERE ts>=?", (_day_start(now),)).fetchone()["n"]
    return max(0, min(lim["total_cap"] - total, lim["daily_cap"] - today))


@dataclass
class Decision:
    action: str            # 'handle', 'drop', or 'canned'
    reason: str = ""
    text: str = ""         # for 'canned'


def check(sender: str, text: str, now: float | None = None) -> Decision:
    """Decide, before running the handler, whether this inbound text gets a reply."""
    now = now or time.time()
    lim = limits()
    ph = crypto.phone_hash(sender)
    cmd, _ = parse_command(text)
    with db.tx() as c:
        left = _left(c, now, lim)
        if left <= 0:
            return Decision("drop", "cap reached")
        hourly = c.execute("SELECT COUNT(*) AS n FROM send_log WHERE phone_hash=? AND ts>=?",
                           (ph, now - 3600)).fetchone()["n"]
        if hourly >= lim["phone_hourly"]:
            return Decision("drop", "phone hourly limit")
        member = c.execute("SELECT 1 FROM members WHERE phone_hash=? LIMIT 1", (ph,)).fetchone() is not None
        if not member:
            today = c.execute("SELECT COUNT(*) AS n FROM send_log WHERE phone_hash=? AND ts>=?",
                              (ph, _day_start(now))).fetchone()["n"]
            if today >= lim["stranger_daily"]:
                return Decision("drop", "stranger daily limit")
            if left <= lim["reserve"] and cmd not in ("JOIN", "NEW"):
                return Decision("drop", "reserve kept for groups")
        organisers = _organisers()
        if cmd == "NEW" and organisers and ph not in organisers:
            return Decision("canned", "invite-only", INVITE_ONLY_REPLY)
        if cmd == "DRAW":
            # One message per member. Don't start a draw we can't deliver in full.
            row = c.execute(
                "SELECT COUNT(*) AS n FROM members m JOIN users u ON u.active_group_id=m.group_id "
                "WHERE u.phone_hash=?", (ph,)).fetchone()
            if row["n"] > left:
                return Decision("canned", "draw exceeds budget", OUT_OF_MESSAGES_REPLY)
    return Decision("handle")


def record(to_phone: str, now: float | None = None):
    with db.tx() as c:
        c.execute("INSERT INTO send_log(ts, phone_hash) VALUES(?,?)",
                  (now or time.time(), crypto.phone_hash(to_phone)))


def can_send(now: float | None = None) -> bool:
    lim = limits()
    with db.tx() as c:
        return _left(c, now or time.time(), lim) > 0
