import base64
import re
import datetime as dt
import json
import random
import time

import pytest
from fastapi.testclient import TestClient

from santaline import crypto, db, linq
from santaline.draw import draw_cycle
from santaline.handler import handle, parse_new
from santaline.redact import redact

TODAY = dt.date(2026, 12, 12)
ORG, PRIYA, RAVI, MEERA = "+1 (415) 555-0100", "+14155550101", "+14155550102", "+14155550103"


@pytest.fixture(autouse=True)
def fresh_db(monkeypatch):
    monkeypatch.setenv("LINQ_DRY_RUN", "1")
    db.reset_for_tests(":memory:")
    yield


def say(phone, text, source="linq"):
    return handle(phone, text, source=source, today=TODAY)


def code_from(outs):
    import re
    return re.search(r"SANTA-[A-Z0-9]+", outs[0].text).group(0)


def setup_group(n_friends=3):
    outs = say(ORG, "NEW Office Party ₹1000 24 Dec")
    code = code_from(outs)
    say(ORG, "NAME Asha")
    friends = [(PRIYA, "Priya"), (RAVI, "Ravi"), (MEERA, "Meera")][:n_friends]
    for p, name in friends:
        say(p, f"JOIN {code} {name}")
    return code


# ----------------------------------------------------------------- parsing

def test_parse_new():
    assert parse_new("Office Party ₹1000 24 Dec", TODAY) == ("Office Party", "₹1000", "2026-12-24")
    assert parse_new("Family $50 Dec 25", TODAY) == ("Family", "$50", "2026-12-25")
    assert parse_new("Gang 500 rs 2027-01-05", TODAY) == ("Gang", "500 rs", "2027-01-05")
    # Date earlier in the year rolls to next year
    assert parse_new("Late one 5 Jan", TODAY)[2] == "2027-01-05"
    assert parse_new("Just a name", TODAY) == ("Just a name", None, None)


# -------------------------------------------------------------------- draw

@pytest.mark.parametrize("n", [2, 3, 4, 7, 20])
def test_draw_is_single_cycle_derangement(n):
    for seed in range(200):
        pairs = draw_cycle(range(n), random.Random(seed))
        assert sorted(pairs) == list(range(n))
        assert sorted(pairs.values()) == list(range(n))
        assert all(g != r for g, r in pairs.items())
        # single cycle: walking from 0 visits everyone
        seen, cur = set(), 0
        while cur not in seen:
            seen.add(cur)
            cur = pairs[cur]
        assert len(seen) == n


def test_draw_needs_two():
    with pytest.raises(ValueError):
        draw_cycle([1])


# ----------------------------------------------------------------- handler

def test_start_and_unknown():
    assert "Santa Line" in say(PRIYA, "START")[0].text
    assert "Santa Line" in say(PRIYA, "hello there")[0].text
    assert "didn't catch" in say(PRIYA, "asdf qwerty")[0].text


def test_new_join_wish_status():
    outs = say(ORG, "NEW Office Party ₹1000 24 Dec")
    assert len(outs) == 1 and outs[0].to == "+14155550100"
    code = code_from(outs)
    assert "Office Party" in outs[0].text
    r = say(PRIYA, f"JOIN {code.lower()} Priya")[0].text
    assert "Welcome to Office Party, Priya" in r and "#2" in r
    assert "already in" in say(PRIYA, f"JOIN {code} Priya")[0].text
    assert "Wishlist saved" in say(PRIYA, "WISH books, dark chocolate, no mugs")[0].text
    st = say(PRIYA, "STATUS")[0].text
    assert "2 joined" in st and "1/2 wishlists" in st and "12 days left" in st and "need 1 more" in st


def test_join_errors():
    assert "can't find" in say(PRIYA, "JOIN SANTA-ZZZZ Priya")[0].text
    code = code_from(say(ORG, "NEW Test"))
    assert "your name" in say(PRIYA, f"JOIN {code}")[0].text
    assert "not in a group" in say(RAVI, "WISH socks")[0].text


def test_draw_rules():
    code = code_from(say(ORG, "NEW Small"))
    say(PRIYA, f"JOIN {code} Priya")
    assert "at least 3" in say(ORG, "DRAW")[0].text
    say(RAVI, f"JOIN {code} Ravi")
    assert "Only the organiser" in say(PRIYA, "DRAW")[0].text


def test_full_flow_draw_ask_reply_bought():
    code = setup_group(3)
    say(PRIYA, "WISH thrillers")
    outs = say(ORG, "DRAW")
    # organiser reply + one private text per other member, each to a different phone
    assert len(outs) == 4
    recipients = [o.to for o in outs]
    assert len(set(recipients)) == 4
    assert "You're Secret Santa for" in outs[0].text
    for o in outs[1:]:
        assert "you're Secret Santa for" in o.text and "₹1000" in o.text
    # nobody is told they're Santa for themselves
    names = {"+14155550100": "Asha", PRIYA: "Priya", RAVI: "Ravi", MEERA: "Meera"}
    for o in outs:
        assert f"Santa for {names[o.to]}!" not in o.text
    # closed after draw
    assert "already been drawn" in say("+14155550199", f"JOIN {code} Late")[0].text
    assert "already drawn" in say(ORG, "DRAW")[0].text

    # ASK goes to my giftee, REPLY comes back to me
    ask = say(PRIYA, "ASK do you like fiction?")
    assert len(ask) == 2 and "anonymously" in ask[0].text
    giftee_phone = ask[1].to
    assert giftee_phone != crypto.normalize_phone(PRIYA)
    assert "Your Secret Santa asks: do you like fiction?" in ask[1].text
    rep = say(giftee_phone, "REPLY yes, thrillers!")
    assert rep[1].to == crypto.normalize_phone(PRIYA)
    assert "replied: yes, thrillers!" in rep[1].text

    # Wishlist update after draw is forwarded to that person's Santa
    w = say(PRIYA, "WISH actually, plants")
    assert len(w) == 2 and "plants" in w[1].text

    assert "1/4" in say(RAVI, "BOUGHT")[0].text
    assert "gifts bought" in say(ORG, "STATUS")[0].text


def test_brain_and_real_groups_are_isolated():
    code = code_from(say("brain:s1:you", "NEW Brain test", source="brain"))
    assert "can't find" in say(PRIYA, f"JOIN {code} Priya")[0].text


def test_phones_not_stored_in_plaintext():
    setup_group(3)
    with db.tx():
        dump = "\n".join(db._raw.iterdump())
    for p in ["4155550100", "4155550101", "4155550102"]:
        assert p not in dump


# ----------------------------------------------------------------- redaction

def test_redact():
    t = redact("Priya (+1 415 555 0101, priya@x.com) joined SANTA-7K2Q", {"Priya": "Santa B"})
    assert t == "Santa B ([phone], [email]) joined SANTA-•••"


# --------------------------------------------------------------------- HTTP

@pytest.fixture
def client():
    from santaline.app import app
    return TestClient(app)


def test_health(client):
    h = client.get("/api/health").json()
    assert h["ok"] is True and h["db"] == "sqlite"
    assert client.get("/").status_code == 200


def test_brain_multi_user_flow_and_turns_are_redacted(client):
    def b(text, who="you"):
        return client.post("/api/brain", json={"text": text, "session_id": "judge1", "as": who}).json()
    r = b("NEW Office Party ₹1000 24 Dec")
    assert r["latency_ms"] < 3500
    import re
    code = re.search(r"SANTA-[A-Z0-9]+", r["messages"][0]["text"]).group(0)
    b("NAME Asha")
    for who in ["priya", "ravi"]:
        b(f"JOIN {code} {who.title()}", who)
    d = b("DRAW")
    assert {m["to"] for m in d["messages"]} == {"you", "priya", "ravi"}

    turns = client.get("/api/turns").json()["turns"]
    assert len(turns) == 5
    blob = json.dumps(turns, ensure_ascii=False)
    for leak in ["Asha", "Priya", "Ravi", code, "brain:"]:
        assert leak not in blob
    assert "Santa A" in blob


def _signed(secret, body, ts=None, msg_id="msg_1"):
    ts = int(time.time()) if ts is None else ts
    return {"webhook-id": msg_id, "webhook-timestamp": str(ts),
            "webhook-signature": linq.sign(secret, msg_id, ts, body),
            "content-type": "application/json"}


def test_webhook_signature_replay_and_dedupe(client, monkeypatch):
    secret = "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()
    monkeypatch.setenv("LINQ_WEBHOOK_SECRET", secret)
    sent = []
    monkeypatch.setattr(linq, "send", lambda to, text, idempotency_key=None: sent.append((to, text, idempotency_key)))
    body = json.dumps(linq_event(PRIYA, "START")).encode()

    assert client.post("/webhooks/linq", content=body,
                       headers=_signed(secret, body)).json() == {"ok": True}
    assert len(sent) == 1 and sent[0][0] == crypto.normalize_phone(PRIYA) and sent[0][2] == "evt_1:0"
    # same id again -> ignored
    assert client.post("/webhooks/linq", content=body,
                       headers=_signed(secret, body)).json()["duplicate"] is True
    assert len(sent) == 1
    # stale timestamp -> rejected
    old = _signed(secret, body, ts=int(time.time()) - 301, msg_id="msg_2")
    assert client.post("/webhooks/linq", content=body, headers=old).status_code == 401
    # tampered body -> rejected
    h = _signed(secret, body, msg_id="msg_3")
    assert client.post("/webhooks/linq", content=body + b" ", headers=h).status_code == 401


def test_telemetry_hash_matches_node_snippet(monkeypatch):
    from santaline import telemetry
    # Node: createHmac("sha256", key).update(`santa-line-dd7914:linq:${raw}`).digest("hex").slice(0,24)
    import hashlib, hmac
    exp = "u_" + hmac.new(b"k", b"santa-line-dd7914:linq:+14155550101", hashlib.sha256).hexdigest()[:24]
    assert telemetry.hashed_person_id("k", "+14155550101") == exp
    calls = []
    monkeypatch.setenv("MS_INGEST_KEY", " k ")
    monkeypatch.setattr(telemetry.httpx, "post", lambda url, **kw: calls.append(kw) or type("R", (), {"status_code": 200})())
    telemetry._seen.clear()
    telemetry.track_user("+14155550101"); telemetry.track_user("+14155550101")
    assert len(calls) == 1 and calls[0]["json"]["hashed_person_id"] == exp
    assert calls[0]["headers"]["X-MS-Ingest-Key"] == "k"
    monkeypatch.delenv("MS_INGEST_KEY")
    telemetry.track_user("+14155550102")
    assert len(calls) == 1


def linq_event(sender, text, **data_overrides):
    data = {"id": "msg_x", "direction": "inbound", "chat": {"id": "chat_1", "is_group": False},
            "sender_handle": {"handle": sender}, "parts": [{"type": "text", "value": text}]}
    data.update(data_overrides)
    return {"api_version": "v3", "event_id": "evt_1", "event_type": "message.received",
            "webhook_version": "2026-02-03", "data": data}


def test_parse_inbound_shapes():
    assert linq.parse_inbound(linq_event(PRIYA, "START")) == ("evt_1", PRIYA, "START")
    assert linq.parse_inbound(linq_event(PRIYA, "x", direction="outbound")) is None
    assert linq.parse_inbound(linq_event(PRIYA, "x", chat={"is_group": True})) is None
    assert linq.parse_inbound(linq_event(PRIYA, "x", reconciled_at="2026-12-12T00:00:00Z")) is None
    assert linq.parse_inbound(linq_event(PRIYA, "x", parts=[{"type": "media", "url": "u"}])) is None
    assert linq.parse_inbound({**linq_event(PRIYA, "x"), "event_type": "message.delivered"}) is None


def test_send_request_shape(monkeypatch):
    seen = {}
    class R:
        status_code, content = 202, b"{}"
        def json(self): return {}
    import httpx
    monkeypatch.setattr(httpx, "post", lambda url, **kw: seen.update(url=url, **kw) or R())
    monkeypatch.setenv("LINQ_DRY_RUN", "0")
    monkeypatch.setenv("LINQ_API_KEY", "test-key")
    linq.send("+14155550101", "hi", idempotency_key="evt_1:0")
    assert seen["url"] == "https://api.linqapp.com/api/partner/v3/messages"
    assert seen["headers"] == {"Authorization": "Bearer test-key", "Idempotency-Key": "evt_1:0"}
    assert seen["json"] == {"to": ["+14155550101"], "message": {"parts": [{"type": "text", "value": "hi"}]}}


def test_libsql_backend_runs_full_flow(tmp_path, monkeypatch):
    """Same flow on the libsql driver Turso uses (local file, no sync URL)."""
    libsql = pytest.importorskip("libsql")
    path = str(tmp_path / "t.db")
    db.reset_for_tests(path)
    real_open = db._open
    def fake_open():
        raw = libsql.connect(path)
        raw.executescript(db.SCHEMA)
        raw.commit()
        return raw
    monkeypatch.setattr(db, "_open", fake_open)
    setup_group(3)
    outs = say(ORG, "DRAW")
    assert len(outs) == 4
    ask = say(PRIYA, "ASK fiction?")
    assert "Your Secret Santa asks" in ask[1].text


def test_enc_key_accepts_any_secret(monkeypatch):
    from cryptography.fernet import Fernet
    for k in ["render-generated-random-string-xyz", Fernet.generate_key().decode()]:
        monkeypatch.setenv("PHONE_ENC_KEY", k)
        assert crypto.decrypt_phone(crypto.encrypt_phone("+14155550101")) == "+14155550101"


def test_companion_page(client, monkeypatch):
    monkeypatch.delenv("LINQ_PHONE_NUMBER", raising=False)
    html = client.get("/").text
    assert "Text START" in html and 'aria-disabled="true"' in html and "{{" not in html
    monkeypatch.setenv("LINQ_PHONE_NUMBER", "+1 (415) 555-0199")
    html = client.get("/").text
    assert 'href="sms:+14155550199?&body=START"' in html and "+1 (415) 555-0199" in html
    # START button sits above the how-it-works section
    assert html.index("Text START") < html.index("How it works")
    # the browser demo opens from a hero button, above the fold too
    assert 'id="openBot"' in html and html.index('id="openBot"') < html.index("How it works")


# ------------------------------------------------------------------ budget

def _hook(client, monkeypatch, **env):
    secret = "whsec_" + base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()
    monkeypatch.setenv("LINQ_WEBHOOK_SECRET", secret)
    for k, v in env.items():
        monkeypatch.setenv(k, str(v))
    sent = []
    monkeypatch.setattr(linq, "send", lambda to, text, idempotency_key=None: sent.append((to, text)))
    n = {"i": 0}
    def text(sender, msg):
        n["i"] += 1
        ev = linq_event(sender, msg); ev["event_id"] = f"evt_{n['i']}"
        body = json.dumps(ev).encode()
        r = client.post("/webhooks/linq", content=body, headers=_signed(secret, body, msg_id=f"m{n['i']}"))
        assert r.status_code == 200
    return text, sent


def test_budget_stranger_and_hourly_limits(client, monkeypatch):
    text, sent = _hook(client, monkeypatch, SANTA_STRANGER_DAILY=2, SANTA_PHONE_HOURLY=3)
    for _ in range(5):
        text("+15550000001", "spam spam")
    assert len(sent) == 2  # stranger gets 2 replies a day, then silence
    text("+15550000002", "NEW Party $20 24 Dec")
    code = re.search(r"SANTA-\w+", sent[-1][1]).group(0)
    for _ in range(4):
        text("+15550000002", "STATUS")
    assert len(sent) == 2 + 3  # members: 3 replies per hour


def test_budget_total_cap_and_reserve(client, monkeypatch):
    text, sent = _hook(client, monkeypatch, SANTA_TOTAL_CAP=6, SANTA_RESERVE=4, SANTA_STRANGER_DAILY=5)
    text("+15550000010", "NEW Party")
    code = re.search(r"SANTA-\w+", sent[-1][1]).group(0)
    text("+15550000011", "hello")            # 4 left after this -> reserve kicks in
    text("+15550000012", "hello")            # stranger inside reserve: dropped
    assert len(sent) == 2
    text("+15550000013", f"JOIN {code} Ravi")  # joining is still allowed
    text("+15550000010", "STATUS")             # member still served
    assert len(sent) == 4
    assert client.get("/api/health").json()["messages"]["left_total"] == 2


def test_draw_blocked_when_budget_too_small(client, monkeypatch):
    text, sent = _hook(client, monkeypatch, SANTA_TOTAL_CAP=7, SANTA_RESERVE=0)
    text("+15550000020", "NEW Party")
    code = re.search(r"SANTA-\w+", sent[-1][1]).group(0)
    for i, nm in enumerate(["Ana", "Ben", "Cy"]):
        text(f"+1555000003{i}", f"JOIN {code} {nm}")
    assert len(sent) == 4
    text("+15550000020", "DRAW")   # needs 4, only 3 left
    assert "out of messages" in sent[-1][1]
    with db.tx() as c:
        assert c.execute("SELECT drawn FROM groups").fetchone()["drawn"] == 0


def test_invite_only_new(client, monkeypatch):
    text, sent = _hook(client, monkeypatch, SANTA_ORGANISERS="+1 555 000 0040")
    text("+15550000041", "NEW Party")
    assert "invite-only" in sent[-1][1]
    text("+15550000040", "NEW Party")
    assert "Your code" in sent[-1][1]


def test_draw_uses_invisible_ink_and_reveal_sends_confetti():
    code = code_from(say(ORG, "NEW Party"))
    say(ORG, "NAME Org")
    say(PRIYA, f"JOIN {code} Priya")
    say(RAVI, f"JOIN {code} Ravi")
    assert "Draw names first" in say(ORG, "REVEAL")[0].text
    outs = say(ORG, "DRAW")
    assert len(outs) == 3 and all(o.effect == {"type": "bubble", "name": "invisible"} for o in outs[1:])
    assert "Only the organiser" in say(PRIYA, "REVEAL")[0].text
    outs = say(ORG, "REVEAL")
    assert len(outs) == 3 and "Merry Christmas" in outs[0].text and outs[0].text.count("→") == 3
    assert all(o.effect["name"] == "confetti" and "Your Secret Santa was" in o.text for o in outs[1:])
