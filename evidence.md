# evidence.md — actual test and demo evidence

Run date: **2026-12-01** (local machine). All data below is synthetic. No
measurement in this file is a target; targets are quoted only in the acceptance
table and are distinguished from observed results.

## Environment

| Component | Version / detail |
|---|---|
| OS | Windows, local machine |
| Python | 3.14.4 |
| SQLite (stdlib) | 3.50.4, WAL mode |
| FastAPI | 0.165.0 |
| Uvicorn | 0.54.0 |
| websockets (client for tests) | 17.2 |
| HTTP client used by tests | httpx 0.28.1 |
| pytest | 8.4.2 |
| Node.js (optional browser check) | 26.12.1 |
| Playwright (optional browser check) | 1.65.1, Edge channel |

Setup performed in this workspace:

```text
pip install "fastapi>=0.115,<1" "pytest>=8,<9"
```

Installed packages are recorded in `requirements.txt`. No external services,
credentials, API keys, recordings, or private data were used.

## Reused vs. implemented

Reused standard capabilities:

- Python `sqlite3`, `asyncio`, `json`, `uuid`, `re`, `pathlib`.
- FastAPI WebSocket endpoint and static-file serving, Uvicorn server.
- Browser `WebSocket`, `localStorage`, `crypto.randomUUID`, DOM APIs.
- pytest + httpx + websockets client for real-server protocol tests.
- Optional Playwright + installed Microsoft Edge for a browser UI smoke test.

Implemented for this prototype:

- Session/message protocol and validation.
- SQLite schema for durable turns and append-only lifecycle events.
- Independent processing tasks with a bounded semaphore.
- Persist-response-before-delivery sequence.
- Explicit ACK matching and acknowledgement state.
- Reconnect snapshot, pending-response retry, and periodic retry loop.
- Client outbox with same-ID retry and client deduplication by response ID.
- Provisional/final transcript separation and repeated-finalization dedupe.
- Minimal browser UI, event log, and deterministic fault controls.

## Commands and observed output

### Full automated acceptance suite

```text
python -m pytest -s -q
```

Observed final output:

```text
............
AC-10 reconnect_ms= [22.46, 19.21, 20.02, 25.0, 19.37, 22.61, 22.26, 24.7, 20.02, 22.51] p95= 25.0
..
14 passed in 21.67s
```

The suite starts a real Uvicorn server on a free localhost port with a temporary
SQLite database. It uses real WebSocket connections, not `TestClient`
shortcuts. The 14 test functions include ten-trial loops where the target asks
for 10/10 behavior.

### Browser smoke test

Server command used for the browser run:

```text
KCA_DB_PATH="$LOCALAPPDATA/Temp/kca-ui-final.db" python -m uvicorn app.main:app --host 127.0.0.1 --port 8765
```

Browser script command used (Playwright was installed outside the repository;
`PLAYWRIGHT_MODULE` pointed at that installation):

```text
BASE_URL="http://127.0.0.1:8765" \
PLAYWRIGHT_MODULE="$LOCALAPPDATA/Temp/kca-playwright/node_modules/playwright" \
node scripts/browser_smoke.cjs
```

Observed final output:

```text
1. page loaded and restored; session c020f889-882f-4235-a375-8fb8319d6f69
2. session ID survived reload: c020f889-882f-4235-a375-8fb8319d6f69
3. typed message processed, delivered, and acknowledged
4. offline-queued message retried with same ID and accepted once
5. response persisted while offline, restored, then acknowledged
6. dropped ACK caused retry; UI kept one response; ACK eventually applied
7. provisional transcript stayed out of durable history
8. final transcript committed once; repeated finalization deduped
9. browser reconnect ms= [85.2, 92.3, 89.2, 88.4, 91.3, 89.7, 106.6, 76, 86.7, 89] p95= 106.6
10. reload restored conversation and server event log
11. no browser page or console errors
BROWSER SMOKE PASSED { sessionId: 'c020f889-882f-4235-a375-8fb8319d6f69', turns: 5 }
```

The browser run used a fresh browser context (fresh localStorage). It ended
with five turns in that session and no page or console errors.

## Acceptance criteria — observed results

Legend: **Pass** = actually executed and observed in this workspace.
**Not run** = not executed. No criterion below is marked Pass based only on
inspection.

| ID | Target (from `intent.md`) | Procedure actually run | Observed result | Status |
|---|---|---|---|---|
| AC-01 | 10/10 finalized messages in durable history exactly once | One session; 5 typed submissions + 5 transcript finalizations; query `/state` | Exactly 10 unique turn IDs in submission order; 5 typed + 5 transcript; no duplicates | **Pass** |
| AC-02 | 10/10 provisional-only updates absent from finalized history | 10 provisional events in one session; query turns and events | 0 durable turns; 10 `transcript_provisional_seen` events; provisional text not present in persisted events | **Pass** |
| AC-03 | 10/10 finalizations create one durable record; repeated finalization adds zero | 10 distinct turn IDs, each finalized twice | 10 durable turns total; 10 `duplicate_submission` events; each ID exactly once | **Pass** |
| AC-04 | 10/10 accepted requests complete while client is disconnected | 10 trials: submit with 250 ms delay, read acceptance, close socket, poll HTTP state | 10/10 turns reached `response_ready`; responses existed with `acknowledged=false` while disconnected | **Pass** |
| AC-05 | 10/10 reconnects restore all finalized records in order | Build 6 acknowledged turns; reconnect 10 times; compare snapshot | 10/10 snapshots matched all 6 IDs and texts in order; no pending responses | **Pass** |
| AC-06 | 10/10 responses persisted before/during outage recover after reconnect until ACK | 10 trials: submit, receive response, disconnect without ACK, reconnect, receive response, ACK | 10/10 pending responses appeared in snapshot and as retried `response` events; after ACK pending list was empty | **Pass** |
| AC-07 | Replaying the same `(session_id, message_id)` 10 times creates one request and one final user record | Send same ID 10 times, plus replay after completion; query state/events | 1 durable turn; 10 `duplicate_submission` events; one response | **Pass** |
| AC-08 | Lost ACK: retry does not create a duplicate visible response; client eventually ACKs | Protocol: receive response, withhold ACK, observe retry, dedupe by response ID, ACK. Browser: check Drop next ACK | Server made attempt 2 with same response ID; browser rendered exactly one `.response` for the turn and eventually showed `acknowledged` | **Pass** |
| AC-09 | 3 concurrent messages keep independent IDs/terminal states despite completion order | Submit A(600 ms), B(150 ms), C(350 ms) before completion; collect responses | All three accepted and `response_ready`; each response mapped to its own message ID; B completed before A | **Pass** |
| AC-10 | Reconnect-to-restored-state p95 ≤ 1.5 s over 10 local trials | Protocol: 20-turn session, 10 × (connect + hello + snapshot). Browser: 5-turn session, 10 × (click reconnect → badge restored + restored event log entry) | Protocol p95 **25.0 ms**; browser p95 **106.6 ms**; both ≤ 1500 ms | **Pass** |
| AC-11 | Only an explicit matching ACK marks acknowledged; send alone does not | Submit, receive response, wait >1 retry interval, send wrong ACK, then matching ACK; inspect state/events | Before ACK: `acknowledged=false`, delivery attempts ≥2. Wrong ACK produced `ack_rejected`, still unacked. Matching ACK produced one `ack_applied`; final status `acknowledged` | **Pass** |
| AC-12 | Event log traceable through acceptance, processing, persistence, delivery, reconnect, ACK | Disconnect/reconnect scenario; query event log; check required event types and ordering | Required types present, including `message_accepted`, `processing_started`, `response_persisted`, `delivery_attempt`, `client_disconnected`, `client_reconnected`, `session_restored`, `ack_received`, `ack_applied`. `response_persisted` index was before `delivery_attempt` | **Pass** |

### AC-10 measurement notes

- Protocol measurement: one pre-populated session with 20 acknowledged turns;
  ten independent WebSocket connections. Timer starts immediately before
  `connect`, stops when `session_state` containing all 20 restored turns is
  received. This includes TCP/WebSocket handshake and serialization.
- Browser measurement: after the smoke-test session had five turns, ten
  Disconnect/Reconnect cycles. Timer starts in the page immediately before the
  reconnect click and stops after the badge shows restored and the client has
  rendered the new `session_state_received` event.
- Both runs were on the same local Windows machine. They do not represent
  production network conditions.

## Required failure scenarios — reproduction mapping

| Scenario | Where exercised | Observed result |
|---|---|---|
| 1. Disconnect before acceptance; retry same outgoing ID | `test_disconnect_before_acceptance_retries_same_id`; browser offline queue step | One durable turn; server deduplicated the retry |
| 2. Disconnect after acceptance during processing | `test_ac04_work_continues_after_disconnect`; browser step 5 | Work completed while no client connection existed |
| 3. Response persisted offline, offered after reconnect | `test_ac06_pending_responses_recovered`; browser step 5 | Pending response appeared in snapshot and retry delivery |
| 4. Response received, ACK lost, server retries, no duplicate display | `test_ac08_lost_ack_retry_and_dedupe`; browser step 6 | Same response ID retried; one DOM response; eventually ACKed |
| 5. Repeated outgoing message ID | `test_ac07_duplicate_submission_deduplicated` | One logical request and one durable user record |
| 6. Provisional transcript only | `test_ac02_provisional_updates_are_not_durable`; browser step 7 | Zero durable turns; provisional content not persisted |
| 7. Final transcript, including repeated finalization | `test_ac03_repeated_finalization_is_idempotent`; browser step 8 | Exactly one durable transcript record |
| 8. At least three concurrent requests | `test_ac09_three_concurrent_requests` | Independent IDs and responses; completion order differed from submit order |

## Corrections made during verification

These are real defects or test issues found while running, not estimated risks:

1. **Unhashable connection object.** `ClientConnection` was a default
   dataclass, so storing it in a set raised `TypeError`. Changed to
   `@dataclass(eq=False)`; the full suite then ran.
2. **Client outbox was discarded on reconnect.** `handleSessionState` filtered
   the outbox using every locally known turn, including a still-unaccepted
   queued turn, instead of only server-confirmed turn IDs. This made the
   browser offline-queue scenario lose the message. Changed to filter by
   server snapshot IDs. The browser smoke test then passed the offline-retry
   step.
3. **Ambiguous `was_registered` event detail.** The disconnect event used "any
   connection for the session" rather than whether this connection had
   registered. Added a local `registered` flag.
4. **Favicon 404.** The browser smoke test treated a favicon 404 console error
   as a failure. Added an inline empty favicon; the final browser run had no
   page or console errors.
5. **Browser test input step mismatch.** An early smoke run entered `50` into a
   number input with `step=100`. Native browser validation blocked form
   submission, so the app received nothing. The test was corrected to use a
   valid value (`100`); this was a test-input error, not an application bug.

The working copy of `intent.md` was also restored from Git after an incidental
truncation during workspace operations. The final working tree has no retained
change to `intent.md`.

## Not run / out of scope

- Backend process or machine crash recovery: **not implemented, not run**
  (explicitly outside the core scope).
- Process-restart recovery of in-memory background tasks: **not run**; tasks do
  not survive a restart.
- Real microphone/speaker audio, speech accuracy, acoustic testing: **not run**
  and out of scope.
- Production LLM, authentication, multi-user authorization, deployment
  hardening: **not run** and out of scope.
- Multi-server/multi-worker coordination: **not run** and out of scope.
- Multiple simultaneous browser tabs on one session: **not run**; the server
  model supports multiple connections, but this was not acceptance-tested.
- Load/stress testing beyond three concurrent requests and a 20-turn history:
  **not run**.
- Exactly-once network delivery: **not claimed**; the implemented and tested
  guarantee is at-least-once delivery with stable IDs, deduplication, and
  explicit ACKs.

## Remaining gaps / honest limitations

- The core recovery guarantee holds only while the backend process remains
  alive.
- Runtime concurrency is bounded at four processing tasks; this prototype does
  not characterize behavior under production load.
- AC-10 is a small local test. Browser p95 includes UI event/render work but not
  real network loss or slow devices.
- The optional browser check depends on Node, Playwright, and an installed
  browser channel; it is not part of `requirements.txt`.
- The event log grows append-only. No retention policy was added or tested.
- If a client never ACKs, the server retries indefinitely by design; this was
  not load-tested.
- Synthetic responses are deterministic text; no response quality is claimed.
