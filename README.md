# Santa Line backend (v1)

Secret Santa over iMessage via Linq. Python 3.11+, FastAPI, SQLite.

## Run
```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # fill in keys, then export them (e.g. `set -a; . ./.env; set +a`)
uvicorn santaline.app:app --host 0.0.0.0 --port 8000
python -m pytest -q    # 22 tests, no network, no sandbox messages
```

## Deploy (Render free + Turso free)
`render.yaml` runs one free web service. Render's free tier wipes the disk on every restart, so
data lives in a free [Turso](https://turso.tech) database (libsql embedded replica: reads local,
writes go to Turso). Locally, leave the Turso vars blank and a plain SQLite file is used.
`/api/health` shows `"db": "turso"` when connected. See DEPLOY steps in the project thread.

## Message budget (Linq sandbox = 100 messages)
Real texts go through `santaline/budget.py` before any reply. Dropped texts get **no** reply,
since even a "slow down" message would cost one. Tune on Render without code changes:

| Env | Default | Meaning |
|---|---|---|
| `SANTA_TOTAL_CAP` | 90 | Lifetime replies. Lower it by whatever you already spent testing. |
| `SANTA_DAILY_CAP` | 40 | Replies per UTC day. |
| `SANTA_RESERVE` | 20 | When this few are left, only people already in a group (plus JOIN/NEW) get replies. |
| `SANTA_PHONE_HOURLY` | 8 | Replies to one number per hour. |
| `SANTA_STRANGER_DAILY` | 2 | Replies per day to a number that isn't in any group. |
| `SANTA_ORGANISERS` | empty | If set (comma-separated numbers), only they can NEW. Everyone else can only JOIN with a code. |

DRAW is refused (one short reply) if the budget can't deliver every member's message.
`/api/health` shows `messages.sent_total / left_total / left_today`.

## Endpoints
- `GET /api/health` → `{"ok": true}`
- `GET /api/turns?limit=5&source=all|linq|brain` → last turns, redacted at write time
  (names → "Santa A/B/…", phones → [phone], emails → [email], group codes → SANTA-•••)
- `POST /api/brain` `{"text": "...", "session_id": "abc", "as": "priya"}` → runs the same
  handler as the webhook with fake phones. `as` lets one browser play several people.
  Returns every message the bot would send, with `latency_ms`. Brain groups can't be joined
  from real phones, and nothing is ever texted.
- `POST /webhooks/linq` → Standard Webhooks signature check (`whsec_`), rejects timestamps
  more than 300s off, drops repeated webhook ids, replies 200 at once and works in the background.
- `GET /` → placeholder; the companion page is separate work.

## Commands
START · HELP · NEW <name> <budget> <date> · JOIN <code> <name> · NAME <name> · WISH <ideas> ·
STATUS · DRAW (organiser, 3+ people) · ASK <q> · REPLY <a> · BOUGHT · LEAVE · SWITCH <code>.
A bare `SANTA-XXXX` is treated as JOIN; a few plain phrases ("hi", "who's in", "draw names")
map to commands. Anything else gets the help menu.

## Design notes
- Draw = one random cycle (Sattolo), so nobody gets themself and, for 3+, no two people simply swap.
- Phones: HMAC-SHA256 hash as the key, Fernet-encrypted copy for sending. Never in plaintext.
- `handler.handle()` returns outbound messages instead of sending them, which keeps it testable.
- DRAW costs one message per member (organiser gets theirs in the direct reply).

## Not done yet / guesses (marked GUESS in code)
- Linq shapes come from the official `linq-python` SDK v0.75.2 (not tested against a live line yet).
  Subscribe the webhook to `message.received` with URL `https://<host>/webhooks/linq?version=2026-02-03`.
  Sends go to `POST /v3/messages` with an Idempotency-Key per reply. Set `LINQ_DRY_RUN=0` to send for real.
  Group chats and late "reconciled" messages are ignored. `LINQ_LOG_PAYLOADS=1` logs the key shape of unhandled events.
- Organiser joins as "Organiser" until they text NAME.
- Group codes are SANTA- + 4 characters (the plan showed 3); 4 makes guessing harder.
- User counter: `santaline/telemetry.py` (port of the organisers' snippet) pings once per real
  Linq sender when `MS_INGEST_KEY` is set. /api/brain traffic is never counted.
- Not built yet: LLM free-text mapping, scheduled nudges, rate limiting on /api/brain, companion page.
