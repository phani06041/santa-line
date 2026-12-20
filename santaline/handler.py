"""Santa Line command handler.

`handle(phone, text, source)` is the single entry point used by both the Linq
webhook and POST /api/brain. It returns the outbound messages to send; it never
sends anything itself, so it is fully testable without using sandbox messages.
"""
from __future__ import annotations

import datetime as dt
import re
import secrets
import time
from dataclasses import dataclass

from . import crypto, db
from .draw import draw_cycle
from .redact import letter, redact

CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"  # no 0/O/1/I/L
CODE_LEN = 4
MIN_MEMBERS = 3
MAX_NAME = 40
MAX_FIELD = 300

HELP = (
    "🎅 Santa Line commands:\n"
    "NEW <name> <budget> <date> · start a group\n"
    "JOIN <code> <your name> · join one\n"
    "WISH <ideas> · your wishlist\n"
    "STATUS · who's in\n"
    "DRAW · organiser draws names\n"
    "ASK <question> · ask your giftee anonymously\n"
    "REPLY <answer> · answer your Santa\n"
    "BOUGHT · mark your gift bought\n"
    "REVEAL · organiser reveals who was whose Santa"
)
WELCOME = (
    "🎅 Santa Line here! I run your whole Secret Santa by text.\n"
    "Text NEW to start one (e.g. NEW Office Party ₹1000 24 Dec), "
    "or JOIN <code> <your name> to join a friend's."
)


@dataclass
class Outbound:
    to: str          # raw phone (or brain:* handle) of the recipient
    text: str
    effect: dict | None = None   # iMessage effect via Linq, e.g. invisible ink

INK = {"type": "bubble", "name": "invisible"}
CONFETTI = {"type": "screen", "name": "confetti"}

# ---------------------------------------------------------------- parsing ---

BUDGET_RE = re.compile(
    r"(?:₹|rs\.?\s?|inr\s?|\$|€|£)\s?\d[\d,]*(?:\.\d+)?"
    r"|\b\d[\d,]*(?:\.\d+)?\s?(?:rs|inr|rupees|usd|dollars|eur|gbp)\b",
    re.I,
)
MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
DATE_PATTERNS = [
    (re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b"), "ymd"),
    (re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+" + _MON + r"(?:\s+(\d{4}))?", re.I), "dmy"),
    (re.compile(r"\b" + _MON + r"\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?", re.I), "mdy"),
    (re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b"), "dm/"),  # India: day/month
]


def _mk_date(y, m, d, today):
    try:
        if y is None:
            cand = dt.date(today.year, m, d)
            if cand < today:
                cand = dt.date(today.year + 1, m, d)
            return cand
        y = int(y)
        if y < 100:
            y += 2000
        return dt.date(y, m, d)
    except ValueError:
        return None


def parse_date(text: str, today: dt.date | None = None):
    """Return (date or None, matched span text)."""
    today = today or dt.date.today()
    for rx, kind in DATE_PATTERNS:
        m = rx.search(text)
        if not m:
            continue
        g = m.groups()
        if kind == "ymd":
            d = _mk_date(g[0], int(g[1]), int(g[2]), today)
        elif kind == "dmy":
            d = _mk_date(g[2], MONTHS[g[1][:3].lower()], int(g[0]), today)
        elif kind == "mdy":
            d = _mk_date(g[2], MONTHS[g[0][:3].lower()], int(g[1]), today)
        else:
            d = _mk_date(g[2], int(g[1]), int(g[0]), today)
        if d:
            return d, m.group(0)
    return None, ""


def parse_new(args: str, today=None):
    """'Office Party ₹1000 24 Dec' -> (name, budget, date_iso, date_text)."""
    rest = args
    budget = None
    m = BUDGET_RE.search(rest)
    if m:
        budget = m.group(0).strip()
        rest = rest[: m.start()] + " " + rest[m.end():]
    date, span = parse_date(rest, today)
    if span:
        rest = rest.replace(span, " ", 1)
    name = re.sub(r"\s+", " ", rest).strip(" ,-·") or "Secret Santa"
    return name[:MAX_NAME], budget, (date.isoformat() if date else None)


def _clean(s: str, n=MAX_FIELD) -> str:
    return re.sub(r"\s+", " ", s).strip()[:n]


# Natural-language fallback without an LLM (an LLM hook can go in front of this).
NL_RULES = [
    (re.compile(r"^(hi|hello|hey|start|ho ho ho)\b", re.I), "START"),
    (re.compile(r"\b(help|menu|commands|what can you do)\b", re.I), "HELP"),
    (re.compile(r"\b(who'?s in|status|how many)\b", re.I), "STATUS"),
    (re.compile(r"\b(i (have )?bought|got (the|my) gift)\b", re.I), "BOUGHT"),
    (re.compile(r"\b(draw( the)? names|do the draw)\b", re.I), "DRAW"),
]
COMMANDS = {"START", "HELP", "NEW", "JOIN", "WISH", "STATUS", "DRAW", "ASK",
            "REPLY", "BOUGHT", "REVEAL", "LEAVE", "NAME", "SWITCH"}
ALIASES = {"WISHLIST": "WISH", "HI": "START", "HELLO": "START", "MENU": "HELP"}


def parse_command(text: str):
    text = (text or "").strip()
    if not text:
        return "HELP", ""
    first, _, rest = text.partition(" ")
    cmd = first.upper().rstrip(":!.,")
    cmd = ALIASES.get(cmd, cmd)
    if cmd in COMMANDS:
        return cmd, rest.strip()
    if re.fullmatch(r"SANTA-[A-Z0-9]{3,}", first.upper()):
        return "JOIN", text  # someone pasted just the code (+ maybe name)
    for rx, c in NL_RULES:
        if rx.search(text):
            return c, ""
    return "UNKNOWN", text


# ----------------------------------------------------------------- helpers ---

def _new_code(c):
    while True:
        code = "SANTA-" + "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))
        if not c.execute("SELECT 1 FROM groups WHERE code=?", (code,)).fetchone():
            return code


def _active_group(c, ph):
    row = c.execute(
        "SELECT g.* FROM users u JOIN groups g ON g.id=u.active_group_id WHERE u.phone_hash=?",
        (ph,)).fetchone()
    return row


def _set_active(c, ph, gid):
    cur = c.execute("SELECT active_group_id FROM users WHERE phone_hash=?", (ph,)).fetchone()
    if cur and cur["active_group_id"] == gid:
        return
    c.execute(
        "INSERT INTO users(phone_hash, active_group_id, updated_at) VALUES(?,?,?) "
        "ON CONFLICT(phone_hash) DO UPDATE SET active_group_id=excluded.active_group_id, "
        "updated_at=excluded.updated_at", (ph, gid, time.time()))


def _me(c, gid, ph):
    return c.execute("SELECT * FROM members WHERE group_id=? AND phone_hash=?", (gid, ph)).fetchone()


def _members(c, gid):
    return c.execute("SELECT * FROM members WHERE group_id=? ORDER BY id", (gid,)).fetchall()


def _days_left(g, today=None):
    if not g["date"]:
        return None
    try:
        d = dt.date.fromisoformat(g["date"])
    except ValueError:
        return None
    return (d - (today or dt.date.today())).days


def _fmt_date(iso):
    if not iso:
        return None
    d = dt.date.fromisoformat(iso)
    return f"{d.day} {d.strftime('%b')}"


def _terms(g):
    bits = []
    if g["budget"]:
        bits.append(f"Budget {g['budget']}")
    if g["date"]:
        bits.append(f"by {_fmt_date(g['date'])}")
    return " ".join(bits)


def _out(member, text, effect=None):
    return Outbound(crypto.decrypt_phone(member["phone_enc"]), text, effect)


# ---------------------------------------------------------------- commands ---

def _cmd_new(c, phone, ph, args, source, today):
    if not args:
        return "Tell me the group name, budget and date, e.g.\nNEW Office Party ₹1000 24 Dec"
    name, budget, date_iso = parse_new(args, today)
    code = _new_code(c)
    now = time.time()
    cur = c.execute(
        "INSERT INTO groups(code,name,budget,date,organiser_hash,source,created_at) "
        "VALUES(?,?,?,?,?,?,?)", (code, name, budget, date_iso, ph, source, now))
    gid = cur.lastrowid
    # GUESS: the organiser takes part too, under a placeholder name until NAME.
    c.execute(
        "INSERT INTO members(group_id,phone_hash,phone_enc,name,joined_at) VALUES(?,?,?,?,?)",
        (gid, ph, crypto.encrypt_phone(phone), "Organiser", now))
    _set_active(c, ph, gid)
    terms = " · ".join(x for x in [budget, _fmt_date(date_iso)] if x)
    return (
        f"🎄 {name} is set up{' (' + terms + ')' if terms else ''}!\n"
        f"Your code: {code}\n"
        f"Forward this to friends: \"Join my Secret Santa! Text JOIN {code} <your name> to Santa Line\"\n"
        f"Text NAME <your name> so your Santa knows who you are. DRAW once {MIN_MEMBERS}+ have joined."
    )


def _cmd_join(c, phone, ph, args, source):
    parts = args.split(None, 1)
    if not parts:
        return "Send JOIN <code> <your name>, e.g. JOIN SANTA-7K2Q Priya"
    code = parts[0].upper()
    if not code.startswith("SANTA-"):
        code = "SANTA-" + code
    name = _clean(parts[1], MAX_NAME) if len(parts) > 1 else ""
    g = c.execute("SELECT * FROM groups WHERE code=? AND source=?", (code, source)).fetchone()
    if not g:
        return f"Hmm, I can't find {code}. Check the code with your organiser."
    existing = _me(c, g["id"], ph)
    if existing:
        _set_active(c, ph, g["id"])
        if name and name != existing["name"] and not g["drawn"]:
            c.execute("UPDATE members SET name=? WHERE id=?", (name, existing["id"]))
            return f"You're already in {g['name']}. Updated your name to {name}."
        return f"You're already in {g['name']} 🎄"
    if g["drawn"]:
        return f"Names for {g['name']} have already been drawn, so it's closed to new people. Ask the organiser!"
    if not name:
        return f"Almost! Send JOIN {code} <your name> so your Santa knows who you are."
    c.execute(
        "INSERT INTO members(group_id,phone_hash,phone_enc,name,joined_at) VALUES(?,?,?,?,?)",
        (g["id"], ph, crypto.encrypt_phone(phone), name, time.time()))
    _set_active(c, ph, g["id"])
    n = len(_members(c, g["id"]))
    terms = _terms(g)
    return (
        f"🎉 Welcome to {g['name']}, {name}! You're #{n}.{' ' + terms + '.' if terms else ''}\n"
        "What would you love to get? Text WISH <ideas>, e.g. WISH books, dark chocolate, no mugs"
    )


def _need_group(c, ph):
    g = _active_group(c, ph)
    if not g:
        return None, None, "You're not in a group yet. Text NEW to start one or JOIN <code> <your name>."
    me = _me(c, g["id"], ph)
    return g, me, None


def _cmd_name(c, ph, args):
    g, me, err = _need_group(c, ph)
    if err:
        return err, []
    name = _clean(args, MAX_NAME)
    if not name:
        return "Send NAME <your name>", []
    if g["drawn"]:
        return "Names are already drawn, so your name is locked in.", []
    c.execute("UPDATE members SET name=? WHERE id=?", (name, me["id"]))
    return f"Got it, you're {name} in {g['name']}.", []


def _cmd_wish(c, ph, args):
    g, me, err = _need_group(c, ph)
    if err:
        return err, []
    wish = _clean(args)
    if not wish:
        return "Tell me what you'd like: WISH books, dark chocolate, no mugs", []
    c.execute("UPDATE members SET wishlist=? WHERE id=?", (wish, me["id"]))
    extra = []
    if g["drawn"]:
        santa = c.execute("SELECT * FROM members WHERE santa_for_member_id=?", (me["id"],)).fetchone()
        if santa:
            extra.append(_out(santa, f"📝 {me['name']} updated their wishlist: {wish}"))
    return f"📝 Wishlist saved for {g['name']}: {wish}", extra


def _cmd_status(c, ph, today):
    g, me, err = _need_group(c, ph)
    if err:
        return err
    ms = _members(c, g["id"])
    wished = sum(1 for m in ms if m["wishlist"])
    lines = [f"🎄 {g['name']} ({g['code']})",
             f"👥 {len(ms)} joined: " + ", ".join(m["name"] for m in ms),
             f"📝 {wished}/{len(ms)} wishlists in"]
    if g["drawn"]:
        lines.append(f"🎁 Names drawn · {sum(m['bought'] for m in ms)}/{len(ms)} gifts bought")
    else:
        need = max(0, MIN_MEMBERS - len(ms))
        lines.append("⏳ Not drawn yet" + (f" (need {need} more)" if need else " · organiser can DRAW"))
    days = _days_left(g, today)
    if days is not None:
        lines.append(f"📅 {days} day{'s' if days != 1 else ''} left" if days >= 0 else "📅 Exchange date has passed")
    if not me["wishlist"]:
        lines.append("You haven't sent a wishlist yet: WISH <ideas>")
    return "\n".join(lines)


def _cmd_draw(c, ph):
    g, me, err = _need_group(c, ph)
    if err:
        return err, []
    if g["organiser_hash"] != ph:
        return "Only the organiser can draw names.", []
    if g["drawn"]:
        return "Names are already drawn! Everyone has their giftee.", []
    ms = _members(c, g["id"])
    if len(ms) < MIN_MEMBERS:
        return f"Need at least {MIN_MEMBERS} people to draw. {len(ms)} joined so far: share {g['code']}.", []
    pairs = draw_cycle([m["id"] for m in ms])
    by_id = {m["id"]: m for m in ms}
    # One statement for all pairs (each statement can be a round trip to Turso).
    cases = " ".join("WHEN ? THEN ?" for _ in pairs)
    flat = [x for kv in pairs.items() for x in kv]
    c.execute(f"UPDATE members SET santa_for_member_id = CASE id {cases} END WHERE group_id=?",
              (*flat, g["id"]))
    c.execute("UPDATE groups SET drawn=1 WHERE id=?", (g["id"],))
    terms = _terms(g)
    outs = []
    for giver, recv in pairs.items():
        r = by_id[recv]
        wish = r["wishlist"] or "not in yet (I'll text you when it arrives)"
        text = (f"🎁 {g['name']}: you're Secret Santa for {r['name']}!\n"
                f"Wishlist: {wish}\n"
                f"{terms + chr(10) if terms else ''}"
                "Text ASK <question> to ask them anonymously. 🤫")
        if giver == me["id"]:
            continue  # organiser gets theirs inside the direct reply below
        outs.append(_out(by_id[giver], text, INK))
    mine = by_id[pairs[me["id"]]]
    reply = (f"✨ Names drawn for {len(ms)} people! Everyone's getting their giftee privately.\n"
             f"🎁 You're Secret Santa for {mine['name']}!\n"
             f"Wishlist: {mine['wishlist'] or 'not in yet'}")
    return reply, outs


def _cmd_ask(c, ph, args):
    g, me, err = _need_group(c, ph)
    if err:
        return err, []
    if not g["drawn"]:
        return "Names aren't drawn yet, so you don't have a giftee to ask.", []
    q = _clean(args)
    if not q:
        return "Send ASK <question>, e.g. ASK do you like fiction?", []
    giftee = c.execute("SELECT * FROM members WHERE id=?", (me["santa_for_member_id"],)).fetchone()
    return (f"🤫 Sent to {giftee['name']} anonymously.",
            [_out(giftee, f"🤫 Your Secret Santa asks: {q}\nAnswer with REPLY <answer>")])


def _cmd_reply(c, ph, args):
    g, me, err = _need_group(c, ph)
    if err:
        return err, []
    if not g["drawn"]:
        return "Names aren't drawn yet.", []
    a = _clean(args)
    if not a:
        return "Send REPLY <answer>", []
    santa = c.execute("SELECT * FROM members WHERE santa_for_member_id=?", (me["id"],)).fetchone()
    return ("💌 Sent to your Secret Santa.",
            [_out(santa, f"💌 {me['name']} replied: {a}")])


def _cmd_bought(c, ph):
    g, me, err = _need_group(c, ph)
    if err:
        return err
    if not g["drawn"]:
        return "Names aren't drawn yet, hold that thought! 🎁"
    c.execute("UPDATE members SET bought=1 WHERE id=?", (me["id"],))
    ms = _members(c, g["id"])
    done = sum(1 for m in ms if m["bought"] or m["id"] == me["id"])
    return f"✅ Nice! Marked as bought. {done}/{len(ms)} Santas ready in {g['name']}."


def _cmd_reveal(c, ph):
    g, me, err = _need_group(c, ph)
    if err:
        return err, []
    if g["organiser_hash"] != ph:
        return "Only the organiser can reveal. 🤫", []
    if not g["drawn"]:
        return "Draw names first (DRAW), then REVEAL on the day! 🎁", []
    ms = _members(c, g["id"])
    by_id = {m["id"]: m for m in ms}
    chain = "\n".join(f"{m['name']} → {by_id[m['santa_for_member_id']]['name']}"
                      for m in ms if m["santa_for_member_id"] in by_id)
    head = f"🎄 Merry Christmas, {g['name']}! Here's who was whose Santa:\n{chain}"
    santa_of = {m["santa_for_member_id"]: m for m in ms}
    outs = []
    for m in ms:
        if m["id"] == me["id"]:
            continue
        s = santa_of.get(m["id"])
        tail = f"\n🎅 Your Secret Santa was {s['name']}!" if s else ""
        outs.append(_out(m, head + tail, CONFETTI))
    mine = santa_of.get(me["id"])
    return head + (f"\n🎅 Your Secret Santa was {mine['name']}!" if mine else ""), outs


def _cmd_leave(c, ph):
    g, me, err = _need_group(c, ph)
    if err:
        return err
    if g["drawn"]:
        return "Names are already drawn, so ask your organiser before dropping out."
    if g["organiser_hash"] == ph:
        return "You're the organiser, so you can't leave your own group."
    c.execute("DELETE FROM members WHERE id=?", (me["id"],))
    c.execute("UPDATE users SET active_group_id=NULL WHERE phone_hash=?", (ph,))
    return f"You've left {g['name']}."


def _cmd_switch(c, ph, args):
    code = args.strip().upper()
    if code and not code.startswith("SANTA-"):
        code = "SANTA-" + code
    g = c.execute(
        "SELECT g.* FROM groups g JOIN members m ON m.group_id=g.id WHERE g.code=? AND m.phone_hash=?",
        (code, ph)).fetchone()
    if not g:
        rows = c.execute(
            "SELECT g.code, g.name FROM groups g JOIN members m ON m.group_id=g.id WHERE m.phone_hash=?",
            (ph,)).fetchall()
        if not rows:
            return "You're not in any groups yet."
        return "Your groups:\n" + "\n".join(f"{r['code']} · {r['name']}" for r in rows) + "\nSend SWITCH <code>"
    _set_active(c, ph, g["id"])
    return f"Switched to {g['name']}."


# ------------------------------------------------------------------ turns ---

def _alias_map(c, gid):
    if not gid:
        return {}, {}
    ms = _members(c, gid)
    names = {m["name"]: f"Santa {letter(i)}" for i, m in enumerate(ms)}
    by_hash = {m["phone_hash"]: f"Santa {letter(i)}" for i, m in enumerate(ms)}
    return names, by_hash


def _record_turns(c, ph, inbound, replies, extra, source, gid, pre_names, pre_hash):
    names, by_hash = _alias_map(c, gid)
    names = {**pre_names, **names}
    by_hash = {**pre_hash, **by_hash}
    actor = by_hash.get(ph, "Visitor")
    now = time.time()
    rows = [(now, "in", actor, redact(inbound, names), source)]
    for r in replies:
        rows.append((now, "out", f"Santa Line → {actor}", redact(r, names), source))
    for o in extra:
        to = by_hash.get(crypto.phone_hash(o.to), "member")
        rows.append((now, "out", f"Santa Line → {to}", redact(o.text, names), source))
    c.execute("INSERT INTO turns(ts,direction,actor,text_redacted,source) VALUES "
              + ",".join(["(?,?,?,?,?)"] * len(rows)), [x for r in rows for x in r])


# -------------------------------------------------------------- entrypoint ---

def handle(phone: str, text: str, source: str = "linq", today: dt.date | None = None):
    """Process one inbound text. Returns list[Outbound]; first item(s) go to sender."""
    phone = crypto.normalize_phone(phone)
    ph = crypto.phone_hash(phone)
    cmd, args = parse_command(text)
    extra: list[Outbound] = []
    with db.tx() as c:
        g0 = _active_group(c, ph)
        pre_names, pre_hash = _alias_map(c, g0["id"] if g0 else None)
        if cmd == "START":
            reply = WELCOME
        elif cmd == "HELP":
            reply = HELP
        elif cmd == "NEW":
            reply = _cmd_new(c, phone, ph, args, source, today)
        elif cmd == "JOIN":
            reply = _cmd_join(c, phone, ph, args, source)
        elif cmd == "NAME":
            reply, extra = _cmd_name(c, ph, args)
        elif cmd == "WISH":
            reply, extra = _cmd_wish(c, ph, args)
        elif cmd == "STATUS":
            reply = _cmd_status(c, ph, today)
        elif cmd == "DRAW":
            reply, extra = _cmd_draw(c, ph)
        elif cmd == "ASK":
            reply, extra = _cmd_ask(c, ph, args)
        elif cmd == "REPLY":
            reply, extra = _cmd_reply(c, ph, args)
        elif cmd == "BOUGHT":
            reply = _cmd_bought(c, ph)
        elif cmd == "REVEAL":
            reply, extra = _cmd_reveal(c, ph)
        elif cmd == "LEAVE":
            reply = _cmd_leave(c, ph)
        elif cmd == "SWITCH":
            reply = _cmd_switch(c, ph, args)
        else:
            reply = "🎅 I didn't catch that.\n" + HELP
        g = _active_group(c, ph)
        _record_turns(c, ph, text or "", [reply], extra, source, g["id"] if g else None,
                      pre_names, pre_hash)
    return [Outbound(phone, reply)] + extra
