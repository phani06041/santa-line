"""Santa Line web service: Linq webhook, judge-facing brain, redacted mirror."""
import json
import logging
import os
import re
import secrets
import time
from pathlib import Path

from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from . import budget, db, linq, telemetry
from .handler import Outbound
from .handler import handle

log = logging.getLogger("santaline")


@asynccontextmanager
async def lifespan(_app):
    with db.tx():
        pass  # open the DB (and sync the Turso replica) before serving
    yield


app = FastAPI(title="Santa Line", docs_url=None, redoc_url=None, lifespan=lifespan)


@app.get("/api/health")
def health():
    with db.tx() as c:
        c.execute("SELECT 1")
    return {"ok": True, "service": "santa-line", "db": db.backend(), "messages": budget.usage()}


@app.get("/api/turns")
def turns(limit: int = 5, source: str = "all"):
    """Last N turns, PII already redacted at write time."""
    limit = max(1, min(limit, 20))
    q = "SELECT ts, direction, actor, text_redacted, source FROM turns"
    params: list = []
    if source in ("linq", "brain"):
        q += " WHERE source=?"
        params.append(source)
    q += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    with db.tx() as c:
        rows = c.execute(q, params).fetchall()
    return {"turns": [
        {"ts": int(r["ts"]), "direction": r["direction"], "actor": r["actor"],
         "text": r["text_redacted"], "source": r["source"]}
        for r in reversed(rows)]}


class BrainIn(BaseModel):
    text: str = Field(..., max_length=500)
    session_id: str | None = Field(None, max_length=64)
    # Lets one browser play several people (organiser + friends) to test DRAW/ASK.
    as_user: str = Field("you", alias="as", max_length=24)


_SAFE = re.compile(r"[^A-Za-z0-9_-]")


@app.post("/api/brain")
def brain(body: BrainIn):
    """Same handler as the webhook, with fake phones scoped to a browser session.

    Brain groups are tagged source='brain', so they can never be joined from a
    real phone (and vice versa), and nothing is ever sent over iMessage.
    """
    sid = _SAFE.sub("", body.session_id or "") or secrets.token_hex(6)
    who = _SAFE.sub("", body.as_user) or "you"
    prefix = f"brain:{sid}:"
    t0 = time.perf_counter()
    outs = handle(prefix + who, body.text, source="brain")
    ms = round((time.perf_counter() - t0) * 1000, 1)
    return {
        "session_id": sid,
        "latency_ms": ms,
        "messages": [{"to": o.to.removeprefix(prefix), "text": o.text} for o in outs],
    }


def _process_webhook(payload: dict):
    parsed = linq.parse_inbound(payload)
    if not parsed:
        if os.environ.get("LINQ_LOG_PAYLOADS") == "1":
            log.info("unhandled webhook shape: %s", _shape(payload))
        return
    event_id, sender, text = parsed
    telemetry.track_user(sender)  # real texters only; raw number as Linq sent it
    decision = budget.check(sender, text)
    if decision.action == "drop":
        log.info("no reply (%s)", decision.reason)
        return
    if decision.action == "canned":
        outs = [Outbound(sender, decision.text)]
    else:
        outs = handle(sender, text, source="linq")
    for i, o in enumerate(outs):
        if not budget.can_send():
            log.warning("message budget used up; %d replies not sent", len(outs) - i)
            break
        try:
            extra = {"effect": o.effect} if o.effect else {}
            linq.send(o.to, o.text, idempotency_key=f"{event_id}:{i}", **extra)
            budget.record(o.to)
        except Exception:
            log.exception("send failed")


def _shape(x):
    """Keys and types only, never values (for figuring out the payload format)."""
    if isinstance(x, dict):
        return {k: _shape(v) for k, v in x.items()}
    if isinstance(x, list):
        return [_shape(x[0])] if x else []
    return type(x).__name__


@app.post("/webhooks/linq")
async def linq_webhook(request: Request, background: BackgroundTasks):
    body = await request.body()
    secret = os.environ.get("LINQ_WEBHOOK_SECRET")
    if not secret:
        raise HTTPException(503, "webhook secret not configured")
    try:
        msg_id = linq.verify_signature(secret, dict(request.headers), body)
    except linq.SignatureError as e:
        raise HTTPException(401, str(e))
    with db.tx() as c:
        if c.execute("SELECT 1 FROM webhook_seen WHERE id=?", (msg_id,)).fetchone():
            return JSONResponse({"ok": True, "duplicate": True})
        c.execute("INSERT INTO webhook_seen(id, ts) VALUES(?,?)", (msg_id, time.time()))
        c.execute("DELETE FROM webhook_seen WHERE ts < ?", (time.time() - 86400,))
    try:
        payload = json.loads(body)
    except ValueError:
        raise HTTPException(400, "bad json")
    background.add_task(_process_webhook, payload)  # respond fast, work after
    return {"ok": True}


_PAGE = (Path(__file__).parent / "static" / "index.html").read_text(encoding="utf-8")


def _render_page() -> str:
    digits = re.sub(r"\D", "", os.environ.get("LINQ_PHONE_NUMBER", ""))
    if len(digits) == 10:
        digits = "1" + digits
    if len(digits) >= 11:
        num = "+" + digits
        pretty = f"+{digits[0]} ({digits[1:4]}) {digits[4:7]}-{digits[7:11]}" if len(digits) == 11 else num
        href, attrs = f"sms:{num}?&body=START", ""
        under = f"Opens Messages to <b>{pretty}</b>. iPhone + iMessage."
    else:
        href, attrs = "#try", 'aria-disabled="true"'
        under = "The texting number goes live soon. Meanwhile, try it in your browser."
    return (_PAGE.replace("{{SMS_HREF}}", href).replace("{{CTA_ATTRS}}", attrs)
            .replace("{{UNDER_TEXT}}", under).replace("{{DEMO_VIDEO}}", _demo_video()))


# The 51 s demo on YouTube (unlisted). DEMO_VIDEO_URL on Render overrides it; set it to "off" to hide.
DEFAULT_DEMO_VIDEO = "https://youtu.be/AOXnIDIjLnE"


def _youtube_id(url: str) -> str:
    m = re.search(r"(?:youtu\.be/|[?&]v=|/(?:embed|shorts|live)/)([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else ""


def _demo_video() -> str:
    vid = _youtube_id(os.environ.get("DEMO_VIDEO_URL", DEFAULT_DEMO_VIDEO))
    if not vid:
        return ""
    return ('<section aria-labelledby="watch-demo"><h2 id="watch-demo">🎬 Watch the demo</h2>'
            '<div class="demo-frame"><iframe src="https://www.youtube-nocookie.com/embed/' + vid + '?rel=0" '
            'title="Santa Line demo video" loading="lazy" allow="accelerometer; encrypted-media; gyroscope; '
            'picture-in-picture; fullscreen" allowfullscreen></iframe></div></section>')


@app.get("/", response_class=HTMLResponse)
def index():
    return _render_page()
