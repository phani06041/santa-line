"""Linq glue: webhook signature check, inbound parsing, outbound sending.

The signature check follows the Standard Webhooks spec (webhook-id,
webhook-timestamp, webhook-signature headers; secret starts with whsec_).

Payload and send shapes are taken from the official linq-python SDK (v0.75.2).
"""
import base64
import hashlib
import hmac
import logging
import os
import time

log = logging.getLogger("santaline.linq")
TOLERANCE_S = 300


class SignatureError(Exception):
    pass


def verify_signature(secret: str, headers: dict, body: bytes, now: float | None = None) -> str:
    """Return the webhook id if valid, else raise SignatureError."""
    h = {k.lower(): v for k, v in headers.items()}
    msg_id = h.get("webhook-id")
    ts = h.get("webhook-timestamp")
    sigs = h.get("webhook-signature")
    if not (msg_id and ts and sigs):
        raise SignatureError("missing headers")
    try:
        ts_i = int(ts)
    except ValueError:
        raise SignatureError("bad timestamp")
    now = time.time() if now is None else now
    if abs(now - ts_i) > TOLERANCE_S:
        raise SignatureError("timestamp outside tolerance")
    key = secret[len("whsec_"):] if secret.startswith("whsec_") else secret
    key_bytes = base64.b64decode(key)
    signed = f"{msg_id}.{ts}.".encode() + body
    expected = base64.b64encode(hmac.new(key_bytes, signed, hashlib.sha256).digest()).decode()
    for part in sigs.split():
        version, _, sig = part.partition(",")
        if version == "v1" and hmac.compare_digest(sig, expected):
            return msg_id
    raise SignatureError("no matching signature")


def sign(secret: str, msg_id: str, ts: int, body: bytes) -> str:
    """Test helper: produce a webhook-signature header value."""
    key = base64.b64decode(secret.removeprefix("whsec_"))
    sig = hmac.new(key, f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest()
    return "v1," + base64.b64encode(sig).decode()


API_BASE = "https://api.linqapp.com/api/partner/v3"


def _text_of(parts) -> str:
    if not isinstance(parts, list):
        return ""
    return "\n".join(p.get("value", "") for p in parts
                     if isinstance(p, dict) and p.get("type") == "text").strip()


def parse_inbound(payload: dict):
    """Return (event_id, from_phone, text) for a live inbound 1:1 text, else None.

    Shape from the official linq-python SDK (MessageReceivedWebhookEvent,
    webhook_version 2026-02-03): subscribe with ?version=2026-02-03 on the URL.
    """
    if payload.get("event_type") != "message.received":
        return None
    data = payload.get("data") or {}
    if data.get("direction") != "inbound":
        return None
    if data.get("reconciled_at"):
        return None  # late, recovered history: don't auto-reply
    if (data.get("chat") or {}).get("is_group"):
        return None  # Santa Line works in 1:1 threads only
    sender = (data.get("sender_handle") or {}).get("handle")
    text = _text_of(data.get("parts"))
    if not sender or not text:
        return None
    return payload.get("event_id") or data.get("id"), sender, text


def send(to_phone: str, text: str, idempotency_key: str | None = None,
         effect: dict | None = None):
    """POST /v3/messages (Linq picks the line, reusing the existing chat).

    Dry-run unless LINQ_DRY_RUN=0, since each send spends sandbox quota.
    """
    if os.environ.get("LINQ_DRY_RUN", "1") != "0":
        log.info("[dry-run] would send %d chars", len(text))
        return {"dry_run": True}
    import httpx
    headers = {"Authorization": f"Bearer {os.environ['LINQ_API_KEY']}"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    message = {"parts": [{"type": "text", "value": text}]}
    if effect:
        message["effect"] = effect  # iMessage invisible ink / confetti
    r = httpx.post(f"{API_BASE}/messages", headers=headers, timeout=10.0,
                   json={"to": [to_phone], "message": message})
    if r.status_code >= 300:
        # 2008: sandbox can't text someone who hasn't texted first. 2024: they sent STOP.
        log.warning("linq send failed: %s %s", r.status_code, r.text[:300])
        r.raise_for_status()
    return r.json() if r.content else {}
