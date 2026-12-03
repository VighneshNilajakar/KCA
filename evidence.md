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

## Upgrade: real AI and voice extension (2026-12-01)

### Scope note

A later user directive expanded the original synthetic-only scope. The original
`intent.md` text was left intact and an explicit amendment (section 13) was
added. `AGENTS.md` explicitly says not to silently expand into a voice
assistant or real LLM product; the conflict was reported before implementation,
and the user directive was treated as the current instruction.

### Environment additions

| Component | Version / detail |
|---|---|
| `python-multipart` | 0.0.34 (multipart audio uploads) |
| Node.js / Playwright / Edge | unchanged from the original runs |
| API keys | **not present** in this environment during verification |

`GET /api/voice/config` therefore reported `llm_mode = synthetic`,
`stt_available = false`, `tts_available = false` in the browser run. No real
provider result is claimed below.

### Commands and observed output (upgrade)

Baseline before any upgrade change:

```text
python -m pytest -q
..............                                                           [100%]
14 passed in 20.29s
```

Focused adapter tests after adding the LLM adapter:

```text
python -m pytest tests/test_ai_adapter.py -q
.........                                                                [100%]
9 passed in 0.08s
```

Focused mocked AI/speech/reliability tests:

```text
python -m pytest tests/test_voice_pipeline.py -q
........                                                                 [100%]
8 passed in 11.11s
```

Full suite after all backend changes:

```text
python -m pytest -q
...............................                                          [100%]
31 passed in 34.08s
```

A final repeat run after documentation changes produced the same result:

```text
python -m pytest -q
...............................                                          [100%]
31 passed in 38.79s
```

Browser smoke against the redesigned UI (app started with
`KCA_DB_PATH="$LOCALAPPDATA/Temp/kca-ui-voice.db" python -m uvicorn app.main:app --host 127.0.0.1 --port 8765`):

```text
BASE_URL="http://127.0.0.1:8765" \
PLAYWRIGHT_MODULE="$LOCALAPPDATA/Temp/kca-playwright/node_modules/playwright" \
node scripts/browser_smoke.cjs
```

Observed final output:

```text
1. page loaded and restored; session ec238d49-c33e-4b54-8476-836c1e55f834
2. session ID survived reload: ec238d49-c33e-4b54-8476-836c1e55f834
3. typed message processed, delivered, and acknowledged
4. offline-queued message retried with same ID and accepted once
5. response persisted while offline, restored, then acknowledged
6. dropped ACK caused retry; UI kept one response; ACK eventually applied
7. provisional transcript stayed out of durable history
8. final transcript committed once; repeated finalization deduped
9. browser reconnect ms= [103.9, 102, 103.6, 135.4, 94.4, 103.5, 155.9, 101.1, 148.1, 113.2] p95= 155.9
10. reload restored conversation and server event log
11. no browser page or console errors
BROWSER SMOKE PASSED { sessionId: 'ec238d49-c33e-4b54-8476-836c1e55f834', turns: 5 }
```

The browser script now opens the collapsible developer panel before filling
its legacy diagnostic controls. All original reliability steps still pass with
the friendly voice-first UI.

### Upgrade acceptance criteria — observed results

Mocked = external provider calls replaced with deterministic fakes; real = an
actual provider call was made. No real-provider test was run here.

| ID | Target | Procedure actually run | Observed result | Status |
|---|---|---|---|---|
| AC-13 | Typed message gets a genuine LLM reply | Mocked `FakeLLM` injected into the live server; WebSocket submit; `test_voice_lifecycle_events_are_traceable`, `test_conversation_context_uses_only_its_own_session` | Reply came from the injected provider, persisted before delivery; provider attempt/success events recorded | **Pass (mocked)** |
| AC-14 | Recorded voice becomes text, finalized once | `test_stt_valid_invalid_empty_and_unavailable` posts multipart audio, then queries turns | Valid upload returned `status=ok` and transcript text; invalid/empty/unavailable returned error codes; zero durable turns for all failed cases | **Pass (mocked)** |
| AC-15 | LLM uses correct session context | `test_conversation_context_uses_only_its_own_session` with two sessions | Last call for session A contained A's text and not B's; bounded by `LLM_CONTEXT_TURNS` (separate adapter test) | **Pass (mocked)** |
| AC-16 | Assistant text becomes playable audio | `test_tts_success_replay_does_not_duplicate_messages` | `audio_status=ready`, audio URL delivered; endpoint returned mock audio bytes; three replays did not regenerate or add turns | **Pass (mocked)** |
| AC-17 | Stop / replay controls | Browser smoke + UI controls in `static/app.js` and `index.html`; no real audio device in headless run | Replay/stop/mute handlers present and browser run had no page or console errors; real audible playback not exercised | **Pass (UI presence only)** |
| AC-18 | TTS failure preserves text | `test_tts_failure_preserves_text_response_and_recovery` | `audio_status=failed`, audio endpoint 503, text response still durable and acknowledged | **Pass (mocked)** |
| AC-19 | Disconnect during LLM processing | `test_disconnect_during_llm_work_continues_and_recovers` | Accepted turn reached `response_ready` with no client; reconnect restored it and ACK cleared pending | **Pass (mocked)** |
| AC-20 | Disconnect during TTS processing | `test_disconnect_during_tts_work_finishes_offline` | Audio reached `ready` while offline, text unacknowledged; reconnect restored both states | **Pass (mocked)** |
| AC-21 | Reconnect restores audio delivery state | `test_disconnect_during_tts_work_finishes_offline`, browser smoke step 5 | Snapshot carried `audio_status` and replay URL; no extra assistant message created | **Pass (mocked)** |
| AC-22 | Lost ACK creates no duplicate | `test_lost_ack_retries_without_duplicate_assistant_message`, browser smoke step 6 | Same response ID retried; one durable turn and one response ID; ACK applied after reconnect | **Pass (mocked + browser)** |
| AC-23 | Provisional/final guarantees remain | Original AC-01–AC-03 in full suite; browser smoke steps 7–8 | Still pass after the upgrade; provisional text absent from durable history, finalization deduped | **Pass** |
| AC-24 | Interface usable without technical terms | Redesigned `index.html`; browser smoke against real UI | Voice-first controls and friendly status text rendered; diagnostics moved into a collapsible panel; no console errors | **Pass (inspection + browser smoke)** |

`AC-10` after the upgrade: browser reconnect p95 **155.9 ms** over ten local
trials (target ≤ 1500 ms). The original protocol p95 **25.0 ms** was recorded
before the upgrade; it was not re-measured after the upgrade.

### Provider behaviour tests (mocked)

- Gemini success: one attempt event, one success event, provider `gemini`.
- Gemini network failure: Groq attempted, event `llm_provider_failed`
  `kind=network`, `retryable=true`, provider `groq` returned the reply.
- Gemini auth failure: Groq **not** called; event `kind=auth`,
  `retryable=false`, `llm_unavailable` recorded.
- Malformed completion: Groq **not** called; `kind=malformed` recorded.
- Both providers unavailable: friendly reply, `llm_unavailable` recorded.
- Missing keys: synthetic responder used; `llm_fallback` reason
  `no_provider_configured` recorded.
- HTTP 429 mapped to `rate_limit` (retryable); HTTP 401 mapped to `auth`
  (not retryable).
- Streaming SSE chunks were accumulated into one reply before persistence.

### Corrections made during upgrade verification

1. `OpenAICompatProvider.__init__` did not assign `self.api_key`; mocked HTTP
   tests failed with `AttributeError`. Fixed and reran: 9/9 adapter tests pass.
2. Upload validation lived only inside the real `SpeechService`, so an
   injected fake accepted `text/plain`. Moved validation into the HTTP endpoint
   as well, so MIME/size rules apply regardless of provider. Reran: 8/8 voice
   pipeline tests pass.
3. The old browser smoke script could no longer reach controls moved into the
   collapsible developer panel. The test script now opens `#devPanel` after
   load and reload; this is a test-tooling fix, not an application change.
4. `tests/conftest.py` was refactored to share the real-server starter and to
   force keys empty for the baseline fixture, so the reliability suite stays
   offline even if a developer has credentials in their environment.

### Not run / out of scope for the upgrade

- Real Gemini, Groq, Whisper, or Orpheus calls: **Not run** (no keys in this
  environment). `scripts/manual_real_provider_check.py` is provided for the
  user to run with their own credentials and prints observed results only.
- Real microphone capture, audible TTS playback, Stop/Replay with a human
  listener, browser SpeechRecognition fallback in a real browser: **Not run**.
  Headless Playwright has no genuine microphone or audio device.
- Real-model accuracy, voice quality, latency, quotas, and cost: **not
  measured**; defaults are documented starting points, not verified results.
- Process-restart recovery, multi-worker coordination, authentication,
  deployment hardening: **out of scope**, unchanged from the original brief.

## Credentialed validation with the user's `.env` (2026-12-01)

The user then placed real credentials in `.env`. **No key values are recorded
here.** Both `GEMINI_API_KEY` and `GROQ_API_KEY` were set. A stdlib-only loader
in `app/config.py` now reads simple `KEY=VALUE` lines from `.env` at import
time; real environment variables take precedence. No dependency was added.

### Setup and configuration observed

```text
python - <<'PY'
from app.config import Settings
s = Settings.from_env()
print('llm_provider', s.llm_provider)
print('gemini_model', s.gemini_model)
print('groq_model', s.groq_model)
print('keys set:', bool(s.gemini_api_key), bool(s.groq_api_key))
PY
```

Observed: `llm_provider=gemini`, `gemini_model=gemini-3.8-flash` initially,
`groq_model=openai/gpt-oss-20b`, both keys set. Public endpoints after the app
started reported `llm_mode=real`, `stt_available=true`, `tts_available=true`.

### Real-provider runs and corrections

First credentialed run of `scripts/manual_real_provider_check.py`:

```text
LLM reply: Hello!
LLM provider used: {'provider': 'groq', 'model': 'openai/gpt-oss-20b', 'streamed': True, 'text_len': 6}
TTS status: 503
STT status: 200 result: {'status': 'ok', 'text': '.', 'method': 'groq_whisper'}
```

Event inspection showed Gemini attempted with `gemini-3.8-flash`, then
`llm_provider_failed` with `kind=unavailable, retryable=true, status=503`, then
Groq succeeded. A direct query of the configured key's model list returned
200 with IDs including `models/gemini-2.5-flash`, `models/gemini-2.5-pro`,
`models/gemini-flash-latest`, and `models/gemini-3.1-flash-lite`; it did **not**
include `gemini-3.8-flash`. `GEMINI_MODEL` was therefore changed to
`gemini-2.5-flash` in `app/config.py`, `.env.example`, and the user's `.env`
(the single model line only), and the server was restarted.

Second credentialed run:

```text
session: manual-ec9900f310d24c1d
LLM reply: Hello there!
LLM provider used: {'provider': 'gemini', 'model': 'gemini-2.5-flash', 'streamed': True, 'text_len': 12}
TTS status: 503
STT status: 200 result: {'status': 'ok', 'text': '.', 'method': 'groq_whisper'}
```

Event inspection for that session:

```text
llm_provider_attempt {'provider': 'gemini', 'model': 'gemini-2.5-flash'}
llm_provider_succeeded {'provider': 'gemini', 'model': 'gemini-2.5-flash', 'streamed': True, 'text_len': 12}
audio_status: failed
audio_error: tts_provider_error:http400
audio_state_changed {'status': 'failed', 'error_code': 'tts_provider_error:http400'}
delivery_attempt {'attempt': 1, 'trigger': 'completion'}
stt_succeeded {'method': 'groq_whisper', 'text_len': 1}
```

A direct Groq TTS call returned HTTP 400 with
`{"error":{"code":"model_terms_required", ... "The model canopylabs/orpheus-v1-english requires terms acceptance..."}}`.
This is a provider-account requirement, not an application bug. TTS remains
**Not validated with real Groq audio** until those terms are accepted in the
Groq console. Text replies are unaffected and the browser SpeechSynthesis
fallback remains available.

### Real speech-to-text validation

The first STT result (`.`) came from a synthetic beep, so it proved the
endpoint and provider call but not meaningful transcription. A separate round
trip was run: Gemini's native `gemini-2.5-flash-preview-tts` generated a short
spoken sentence; the resulting PCM was wrapped as WAV and uploaded to KCA's
`/api/speech/transcribe` (which sends it to Groq Whisper):

```text
gemini tts status 200
stt status 200 result {'status': 'ok', 'text': 'Hello KCA Voice Check.', 'method': 'groq_whisper', 'error': None, 'error_code': None}
```

This is a genuine real-provider STT result. It used a separate, ad-hoc TTS call
only to create test audio; it did not change KCA's Groq TTS configuration.

### Defect found and fixed during credentialed validation

The event log initially showed `delivery_attempt` (trigger `retry`) **before**
`audio_state_changed`, because the one-second retry loop could deliver a
persisted response while TTS was still being prepared. Added an in-memory
`audio_pending` gate: `deliver_response` skips a response whose ID is still in
that set, and `prepare_audio` adds/removes it around TTS plus the state write.
After the fix, the real session above shows `audio_state_changed` followed by
`delivery_attempt` with trigger `completion`. Added event-order assertions to
`test_tts_success_replay_does_not_duplicate_messages` and
`test_disconnect_during_tts_work_finishes_offline`. Full suite after the fix:
**31 passed in 35.91s**.

### Credentialed acceptance status update

| ID | Status after credentialed runs |
|---|---|
| AC-13 typed message gets genuine LLM reply | **Pass (real)** — Gemini `gemini-2.5-flash`, streamed, reply received and persisted |
| AC-14 recorded voice becomes text | **Pass (real)** — Groq Whisper returned an accurate transcript of generated speech; invalid/empty cases remain mocked |
| AC-15 session context isolation | **Pass (mocked)**; real context path not separately exercised |
| AC-16 assistant text becomes playable audio | **Not validated with real Groq TTS** — HTTP 400 `model_terms_required`; mocked path passed |
| AC-17 stop/replay controls | **Pass (UI presence only)**; no real audible playback test |
| AC-18 TTS failure preserves text | **Pass (real + mocked)** — real reply persisted with `audio_status=failed`, text intact |
| AC-19/AC-20 disconnect during LLM/TTS | **Pass (mocked)**; real disconnect timing not repeated with credentials |
| AC-21 reconnect restores audio state | **Pass (mocked)**; real session showed persisted failed audio state |
| AC-22 lost ACK no duplicate | **Pass (mocked + browser)** |
| AC-23/AC-24 transcript guarantees and UI | **Pass** as previously recorded |

Provider model lists, terms, and quotas are account-specific and can change;
these results describe only the credentials present in this workspace on
2026-12-01.

## UI/UX fixes (2026-12-01)

Concrete user-visible fixes applied without touching the reliability protocol:

- **Removed accidental latency:** the diagnostic processing-delay field defaulted
  to `800 ms`, slowing every normal message. It now defaults to `0 ms`, lives
  only in the developer panel, and is labelled "Diagnostic delay."
- **Clear lifecycle status:** a live `voiceStatus` line now reflects typed send
  ("On it…"), offline queueing, "Got it — thinking…", "Here's your reply.",
  and reconnect restoration, instead of leaving stale "thinking" text.
- **Friendly labels:** removed provider names ("Groq", "Whisper") from the main
  UI. Connection labels read Connected / Offline · disconnected /
  Reconnecting… / Back online · restored while keeping `restored` /
  `disconnected` tokens for tests. Transcription method is shown in plain words
  ("cloud" vs "this browser").
- **Mic state:** mic button aria-label and visual state track listening; a
  second press stops an active browser-SpeechRecognition session instead of
  starting a duplicate.
- **Replay clarity:** per-reply button says "Play reply" when generated audio
  is ready, otherwise "Speak reply" (browser fallback); payload `audio_status`
  is preserved.
- **Mobile layout:** shortened header on small screens; second subtitle phrase
  hidden on narrow viewports; verified `subtitle-extra` computes to
  `display:none` at 390px width.

### Verification after UI changes

```text
node --check static/app.js
node scripts/browser_smoke.cjs        # synthetic mode, no keys in environment
```

Observed: **BROWSER SMOKE PASSED**, 11 checks, no page or console errors,
reconnect p95 **158.7 ms**. A first attempt against the credentialled server
failed step 3 because the smoke script asserts a **synthetic** reply; the app
correctly showed a real Gemini reply. It is a test-setup issue, not a UI bug,
and the smoke test is now documented to run with no keys in the environment.

```text
python -m pytest -q
...............................                                          [100%]
31 passed in 36.54s
```

A later accessibility/UX polish pass added a recognized-text hint, a
`<noscript>` message, and `prefers-reduced-motion` handling. Final re-run
against a clean keyless server: `node --check static/app.js` OK,
`python -m pytest -q` **31 passed in 32.35s**, browser smoke **passed**,
reconnect p95 **158.1 ms**, no console errors. The background server was
stopped afterward; earlier `Shell.NotFoundError` shell notices were from
shutting down background processes, not from KCA.

## UI design/responsive restructure (2026-12-01)

A later request specifically asked to fix alignment, put chat left, put
technical/recovery details right, and make everything accessible in any screen
dimensions. Implemented in `static/index.html` + `static/style.css`:

- **Mute button:** top-right control is now a stable `.mute-btn`
  (`inline-flex; align-items:center; justify-content:center; min-height:44px`)
  with `aria-pressed`, dynamic `aria-label`, title, icon, and visible label;
  `toggleMute` no longer replaces `textContent` and erase the accessible name.
- **Two-column layout:** `main.app-layout` grid is
  `minmax(0,1fr) minmax(300px,400px)`. Chat (`#chatPanel`) is the left/fluid
  column; technical details (`#devPanel`, still collapsible) is the right
  column. On `max-width:1080px` it becomes one column, chat first, technical
  details second, preserving order and no overlap.
- **Responsive integrity:** `max-width:100%`, `min-width:0`, `overflow-wrap`
  for text/code, wrapping buttons, scrollable conversation and event log,
  safe-area padding, `viewport-fit=cover`, 44px tap targets, checkbox/radio
  excluded from 44px input sizing, reduced-motion support, `noscript`, skip
  link, focus-visible, and responsive header. No horizontal page scroll.
- Reliability protocol and element IDs were preserved, so the browser smoke
  script still passes.

### Verified

```text
node --check static/app.js                  # OK
python -m pytest -q                         # 31 passed in 32.49s
browser smoke test (keyless server)         # BROWSER SMOKE PASSED, p95 105.9 ms, no console errors
```

A Playwright metric check opened `#devPanel` and measured layout at seven
viewports. It found `scrollWidth == innerWidth` (no horizontal overflow),
no element overflow, correct two-column on wide screens, correct single-column
order on narrow screens, and mute-button center aligned with the connection
badge on top-right. Observed widths (chat/dev): 320px→300px single col;
390px→370px single col; 768px→744px single col; 1080px→1056px single col;
1280px→`840px 400px`; 1920px→`1000px 400px`; 1000px→976px single col. The
test server was stopped afterward; no server remains listening. This is a
numeric layout check, not a visual image inspection (this environment cannot
render screenshots back to the model).

## Engineering directive: quota management, fallback and abuse control (2026-12-03)

### Audit and root causes

- Baseline before changes: `git status` clean, **31 tests passed**.
- Local `data/kca.db` event history: 5 `llm_provider_failed` events with
  `kind=rate_limit, status=429`, and 6 `llm_provider_succeeded` events via
  Groq. This established that 429s occur, but the generic reply only appears
  when all configured providers fail; it is not by itself proof of an attack
  or quota exhaustion.
- Google docs consulted: rate limits are per **project** (RPM/TPM/RPD and
  spend-based for applicable tiers), RPD resets at midnight Pacific, and
  `models.list` 200 does not prove inference eligibility. `gemini-2.5-flash`
  is deprecated and routes to `gemini-3.5-flash-lite`. Custom
  `temperature`/`top_p`/`top_k` are ignored on Gemini 3.6+/4 and deprecated.
- ◪ Earlier in this workspace, the same key rejected `gemini-3.8-flash` and
  succeeded with `gemini-2.5-flash`; that older model is now deprecated, so
  the explicit current default became `gemini-3.5-flash-lite`.
- Code defects found: provider bodies discarded, every 429 treated alike, no
  `Retry-After`, no bounded retry/circuit breaker, custom temperature sent to
  all models, non-retryable 404/400 stopped fallback, and provider failure was
  persisted as a normal assistant response. No admission control existed:
  only an active-task semaphore, with unbounded accepted/queued work and no
  per-session/IP, WebSocket, STT or TTS limits.

### Implemented

- `app/config.py`: current Gemini default, optional `GEMINI_ALT_MODEL`, retry,
  circuit-breaker and abuse-control environment variables.
- `app/ai.py`: structured error parsing (RPM/TPM/RPD/spend/capacity, request
  ID, error code, retry delay), model-aware payloads, one bounded retry with
  jitter and `Retry-After`, per-provider circuit breaker, fallback policy,
  sanitized events, and explicit `LLMResult.failed` for all-provider failure.
- `app/admission.py`: sliding-window quotas, bounded pending reservations,
  refunds, peer-IP handling with explicit proxy trust flag, and lazy cleanup.
- `app/main.py`: admission before persistence/scheduling, duplicate-ID quota
  refunds, HTTP 429 + `Retry-After`, WebSocket error codes, handshake and
  connection limits, release of reservations on completion/failure/cancel,
  and persisted `failed` turn state with a friendly UI message instead of a
  fake assistant reply.
- `static/app.js` / `style.css`: friendly rate-limit/failure messages and a
  distinct failure bubble; no provider internals shown to ordinary users.
- `scripts/manual_real_provider_check.py`: opt-in, reports configured model,
  sanitized provider events, failure category, and skips voice checks if no
  text response was produced.

### Actual test results

```text
python -m compileall -q app tests scripts        # OK
node --check static/app.js                      # OK
python -m pytest -q                             # 58 passed in 43.53s
```

New mocked test files: `tests/test_provider_resilience.py` (14 tests) and
`tests/test_abuse_control.py` (10 tests), plus three additions to
`test_voice_pipeline.py`. Focused runs: provider 14 passed, abuse 10 passed.

Browser smoke (keyless server, no keys in environment):

```text
BROWSER SMOKE PASSED, 11 checks
browser reconnect p95 = 110.9 ms
no page or console errors
```

A first smoke run failed at step 9 with the new default
`WS_HANDSHAKES_PER_IP=12`: the server log showed 12 accepted WebSocket
handshakes followed by HTTP 403 for the reconnect trials. Default was raised
to **30** and the rerun passed. This is a real observed correction; the
starting default of 12 was too restrictive for the documented ten-trial demo.

### Manual credentialed check (one chat turn only; no load test)

```text
session: manual-90f6752da95943de
health: llm_mode=real, stt_available=True, tts_available=True, pending_work=0
configured models: llm_primary=gemini, llm_model=gemini-3.5-flash-lite,
                   llm_fallback_model=openai/gpt-oss-20b
LLM reply: Hello there! How can I help you today?
llm_provider_attempt  {provider: gemini, model: gemini-3.5-flash-lite, attempt: 1}
llm_provider_succeeded {provider: gemini, model: gemini-3.5-flash-lite,
                        streamed: true, attempt: 1, duration_ms: 3792.1}
TTS status: 503
STT status: 200 result {status: ok, text: '.', method: groq_whisper}
```

`gemini-3.5-flash-lite` inference was verified for this project. Groq fallback
was not invoked in this single live call because Gemini succeeded; fallback
behaviour is proven by mocked tests only. TTS remained blocked by the known
Groq terms requirement. The STT sample was a synthetic beep, so the transcript
`.` proves endpoint/provider connectivity, not speech accuracy. No provider
load test or repeated quota discovery was performed.

### Honest status

Verified: model default and payload compatibility, structured error
classification, bounded retry and jitter, circuit breaker, fallback policy,
synthetic mode, failure persistence, per-session/IP quotas, session rotation,
pending capacity, reservation release, duplicate ID idempotency, HTTP 429 with
`Retry-After`, WebSocket stable error codes, proxy-header handling, cleanup,
all original AC-01–AC-12, browser smoke, and real Gemini 3.5 Flash-Lite
inference.

Not run / not claimable: real Groq fallback on this key, real 429 RPM/TPM/RPD
classification from a live response, real TTS audio (terms not accepted),
real microphone capture, provider load tests, multi-worker coordination, and
process-restart recovery. Circuit state, rate counters and reservations reset
on process restart by design.
