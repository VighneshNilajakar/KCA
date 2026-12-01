# Keep the Conversation Alive — Context & Pipeline prototype

A small, local, reproducible reliability demonstration built for the
**Context and pipeline** track of MUST's "Keep the Conversation Alive" Quest.
It uses **synthetic text only**. It is not a voice assistant, LLM product, or
production deployment.

The core claim is narrow and testable: **while the backend process stays alive,
accepted work survives a browser disconnect; completed responses are persisted
before delivery; reconnecting with the same session restores history and
retries unacknowledged responses.** Delivery is at-least-once with stable IDs,
client-side deduplication, and explicit application-level ACKs. Exactly-once
delivery is not claimed.

## What it demonstrates

- Stable browser session ID across reloads and temporary network loss.
- Stable client-generated message/turn IDs; retrying an unaccepted message
  reuses the same `(session_id, message_id)`.
- Server-side deduplication of repeated submissions and repeated
  transcript finalization.
- Accepted work running in independent `asyncio` tasks, not owned by the
  WebSocket connection.
- Responses committed to SQLite **before** any WebSocket delivery attempt.
- Reconnect restoration of finalized history, request status, and pending
  responses.
- Explicit ACK storage; a send attempt never marks a response acknowledged.
- Server retry when an ACK is lost; client deduplication by response ID.
- Provisional transcript text kept as temporary UI state only; only a final
  transcript event creates a durable user-message record.
- A visible event log with timestamps, message IDs, and response IDs.

## Run

Prerequisites: Python 3.11+ (verified on Python 3.14.4). No external services,
API keys, or real data are needed.

```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS/Linux:
# source .venv/bin/activate

pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000>.

- Default database: `data/kca.db` (SQLite, ignored by Git).
- Override with `KCA_DB_PATH=/path/to/kca.db`.
- Run exactly **one backend process/worker**. Background tasks and the live
  connection registry are in this process; multi-worker coordination is out of
  scope.
- The server binds to localhost by default. Do not expose it publicly.

## Minimal UI

- **Conversation**: durable user turns, their origin (`typed` / `final
  transcript`), status, and the associated synthetic response.
- **Connection badge**: `connected`, `disconnected`, `reconnecting`,
  `connected · restored`.
- **Composer**: synthetic text, processing delay in ms (0–10,000), and send.
- **Connection & recovery**: manual Disconnect/Reconnect, plus **Drop next ACK**
  to exercise server retry and client deduplication.
- **Transcript simulation**: send interim text (provisional UI only), finalize
  it, and repeat the last finalization with the same turn ID.
- **Event log**: client and restored server lifecycle events with IDs and
  timestamps.

## Reproduce the main scenarios

### 1. Basic accepted → processed → delivered → acknowledged

1. Leave the processing delay at `800` ms.
2. Send `synthetic hello`.
3. Watch the turn move through `accepted`, `processing`, `response ready`,
   `delivered`, `acknowledged`.
4. The event log shows `message_accepted`, `processing_started`,
   `response_persisted`, `delivery_attempt`, `ack_sent`, `ack_confirmed`.

### 2. Disconnect before acceptance; retry with the same message ID

1. Click **Disconnect**.
2. Send a message while disconnected. It is shown as `queued` and stored in the
   browser outbox.
3. Click **Reconnect**.
4. The client sends the queued message with its original ID. The server accepts
   it once; the event log shows `outbox_retry_sent` and then one accepted turn.

### 3. Disconnect after acceptance; backend finishes while offline

1. Set delay to `2000` ms and send a message.
2. When it shows `accepted`/`processing`, click **Disconnect**.
3. Wait at least two seconds, then click **Reconnect**.
4. The response is restored and acknowledged. Server events show
   `response_persisted` while no client was connected, followed by delivery on
   reconnect.

### 4. Receive a response but lose its ACK

1. Check **Drop next ACK**.
2. Send a message.
3. The client displays the response once but drops its ACK
   (`ack_dropped` in the log).
4. The server retries delivery. The client does not add a second response and
   ACKs again; the turn becomes `acknowledged`.

### 5. Provisional vs final transcript

1. Enter synthetic interim text and click **Send provisional**.
2. The text appears only in the dashed provisional area. Reload the page or
   inspect `/api/sessions/<id>/state`: no durable turn exists.
3. Click **Finalize transcript**. Exactly one `final transcript` turn is
   committed.
4. Click **Repeat last finalize**. The server reports a duplicate and no second
   durable record is created.

### 6. Session stability across reload

Reload the page. The session ID in localStorage is reused, history is restored,
and pending responses are re-delivered until acknowledged.

## Tests

The acceptance suite starts a real Uvicorn server on a free localhost port with
a temporary SQLite database and drives it over real WebSockets.

```bash
python -m pytest -s -q
```

Current recorded result: **14 passed in 21.67s** (see `evidence.md`). The suite
includes ten-trial loops for AC-01 through AC-08, ten browser/protocol reconnect
timings for AC-10, explicit ACK checks, concurrency, validation, and event
traceability.

Optional browser smoke test (requires Node and Playwright; Edge channel is the
default on this Windows machine):

```bash
# In another terminal, with the app running on port 8000:
# npm install playwright
# If Edge is not available, install a Playwright browser and set
# BROWSER_CHANNEL appropriately; set PLAYWRIGHT_MODULE if Playwright is not
# installed locally.
BASE_URL=http://127.0.0.1:8000 node scripts/browser_smoke.cjs
```

The browser script exercises typed messages, offline queue/retry, processing
during an outage, a dropped ACK, provisional/final transcript behavior,
repeated finalization, page reload restoration, and ten reconnect-latency
trials.

## Architecture

```
Browser (vanilla JS + WebSocket + localStorage)
        │  JSON events over /ws
        ▼
FastAPI / Uvicorn (single process)
        │  short SQLite transactions
        ├── turns: accepted work, status, response, ACK state
        ├── events: append-only lifecycle trace
        └── asyncio tasks (bounded semaphore) + pending-delivery retry loop
        ▼
SQLite (WAL)
```

- `app/main.py`: WebSocket protocol, validation, connection registry, delivery,
  independent processing tasks, ACK handling, reconnect snapshot, retry loop.
- `app/db.py`: schema and short-lived SQLite operations. No transaction is held
  while simulated work or network delivery runs.
- `static/`: minimal browser client.
- `tests/`: real-server protocol tests.
- `scripts/browser_smoke.cjs`: optional Playwright UI check.

### Protocol summary

Client → server: `hello`, `submit_message`, `finalize_transcript`,
`transcript_provisional`, `ack`.

Server → client: `session_state`, `message_accepted`, `request_status`,
`response`, `ack_confirmed`, `ack_rejected`, `transcript_finalized`,
`provisional_recorded`, `error`.

Durable turn uniqueness is enforced by
`UNIQUE (session_id, client_message_id)`. A response ID is stable once
persisted. A turn's `acknowledged_at` is written only by a matching ACK for that
session and response ID.

Inspection endpoints:

- `GET /api/health`
- `GET /api/sessions/<session_id>/state`
- `GET /api/sessions/<session_id>/events?limit=250`

## Limitations and reliability boundary

- Recovery is guaranteed only while the **backend process remains alive**.
  Process/machine crash recovery was not implemented or tested. In-memory tasks
  and the connection registry do not survive a restart.
- Delivery is at-least-once, not exactly-once. Duplicate delivery is expected
  and handled by client deduplication plus ACKs.
- Single process only; no multi-worker or multi-server coordination.
- Local synthetic demo only: no microphone/speaker, speech-recognition
  accuracy claim, external LLM, authentication, or production hardening.
- AC-10 is a local-machine measurement of small synthetic history; it says
  nothing about production network conditions.
- See `evidence.md` for actual results, test counts, timings, and remaining
  gaps.
