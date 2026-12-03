# Final directive.md

This file records the instructions used to build the prototype, the reproducible
workflow, and where AI-generated output was checked or corrected. It is not a
claim that all possible behavior was tested; see `evidence.md` for actual
results and gaps.

## 1. Directive supplied to the AI tool

The primary user instruction for this implementation was:

> Read `AGENTS.md` and `intent.md` completely before making changes.
>
> Inspect the existing repository, dependencies, README, tests, and Git status.
> Do not overwrite existing work.
>
> Briefly report the current project state and the implementation approach.
> Then proceed with the smallest working end-to-end implementation, following
> the priorities and constraints in `AGENTS.md`.
>
> Do not spend time on another broad research exercise. Build and verify
> incrementally. Do not claim tests passed unless you actually ran them.

`AGENTS.md` additionally required, among other things:

- Use `intent.md` as the product/acceptance brief and keep the Context and
  pipeline scope.
- Use synthetic text/events only; no private data, credentials, or real
  recordings.
- Keep WebSocket handlers short; accepted work must not be owned by the socket.
- Persist a completed response before any delivery attempt.
- Use stable IDs, retries, deduplication, and explicit ACKs.
- Never claim exactly-once delivery or process-crash recovery.
- Keep provisional transcript updates out of durable finalized history.
- Run and record real tests; mark unrun tests **Not run**.
- Maintain `intent.md`, `evidence.md`, and `Final directive.md`.

The wider repository was effectively empty of application code: only
`intent.md` was tracked, with untracked `AGENTS.md` and `opencode.jsonc`. No
existing app, README, dependency manifest, or tests were overwritten.

## 2. Implemented approach

Preferred minimal stack used:

- **Backend:** FastAPI + Uvicorn.
- **Transport:** WebSocket at `/ws`.
- **Persistence:** SQLite via Python stdlib `sqlite3`, WAL mode.
- **Background work:** independent `asyncio` tasks per accepted turn, bounded
  by a semaphore (four concurrent tasks).
- **Frontend:** static HTML/CSS/vanilla JavaScript using browser WebSocket and
  localStorage.
- **Tests:** pytest acceptance suite driving a real Uvicorn server over real
  WebSockets; optional Playwright/Edge browser smoke test.

Core design decisions:

1. `turns` has `UNIQUE(session_id, client_message_id)`; `INSERT OR IGNORE`
   determines whether a submission is new and therefore whether work is
   scheduled.
2. A turn is persisted as accepted before an independent task is scheduled.
3. Processing writes `response_id` and `response_text` to SQLite before the
   first delivery attempt.
4. Delivery is at-least-once. The server retries every unacknowledged response
   while a session connection exists. Only a matching `ack` writes
   `acknowledged_at`.
5. On reconnect, the server sends a full state snapshot and then retries pending
   responses; the client retries its local outbox with the original IDs.
6. Provisional transcript events are logged only as a non-durable event (turn
   ID and text length); provisional text itself is never persisted. Final
   transcript finalization uses the same idempotent turn insertion path.
7. Every lifecycle step is appended to a server event log with a UTC timestamp
   and the relevant message/response IDs.

## 3. Reproducible workflow

### Setup

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
```

### Run the app

```bash
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000>. Keep one backend process; multi-worker
coordination is out of scope.

### Run the acceptance suite

```bash
python -m pytest -s -q
```

Recorded result at handoff: **14 passed in 21.67s**. AC-10 protocol trials:
`[22.46, 19.21, 20.02, 25.0, 19.37, 22.61, 22.26, 24.7, 20.02, 22.51]` ms,
p95 **25.0 ms**.

### Optional browser smoke test

With the app running on port 8000:

```bash
npm install playwright
# Defaults to the installed Edge channel. Use BROWSER_CHANNEL / PLAYWRIGHT_MODULE
# if Playwright or the browser is installed elsewhere.
BASE_URL=http://127.0.0.1:8000 node scripts/browser_smoke.cjs
```

Recorded result at handoff: **BROWSER SMOKE PASSED**, five turns, ten browser
reconnect trials p95 **106.6 ms**, no page or console errors.

### Manual key scenario

1. Start the app and open the page.
2. Click **Disconnect**.
3. Send a synthetic message while disconnected; it is marked `queued`.
4. Click **Reconnect**. The client retries the same message ID; exactly one
   durable turn appears.
5. Set delay to `2000`, send another message, wait for `accepted`/`processing`,
   and disconnect.
6. Reconnect after two seconds. The response completed while offline and is
   restored and acknowledged.
7. Check **Drop next ACK**, send a message, and observe retry without a
   duplicate response in the UI.
8. Send a provisional transcript update, verify it has no durable turn, finalize
   it, then repeat finalization and verify only one transcript turn exists.

## 4. Where AI-generated output was checked or corrected

Verification was incremental, not a single final pass.

| Check | What happened | Correction |
|---|---|---|
| Read source-of-truth first | Read all of `AGENTS.md` and `intent.md`, then inspected directory, Git status, Python/pip, installed packages | No application work existed to preserve; proceeded with the preferred stack |
| First full pytest run | All WebSocket connections failed at registration because `ClientConnection` was an unhashable default dataclass | Changed to `@dataclass(eq=False)`; reran until all tests passed |
| Protocol acceptance suite | 14 tests passed on the final code, including ten-trial loops and AC-10 timing | Tested rather than assumed; recorded actual output in `evidence.md` |
| Browser smoke test | Typed message, offline queue, offline processing, dropped ACK, provisional/final, reload | Found a real client bug: reconnect removed queued outbox items because it filtered using all local turns. Fixed to filter only server-confirmed IDs; reran successfully |
| Browser smoke test | A 404 favicon appeared as the only console error | Added inline empty favicon; final run had no page/console errors |
| Browser smoke test | An early attempt entered `50` into a `step=100` delay input; native validation blocked the form | Corrected the test to `100`; this was not an application defect |
| Event detail review | `was_registered` was computed from “any connection for session” | Added a per-connection `registered` flag before logging disconnect |
| AC-12 trace review | Required a persistence-before-delivery check, not just event presence | Added assertion that `response_persisted` precedes `delivery_attempt` |
| Repository hygiene | An incidental operation truncated the working copy of `intent.md`; a stray `nul` file came from a Windows redirect | Restored `intent.md` from Git; removed `nul`; no retained change to `intent.md` |

The browser smoke test was run against the actual UI in headless Microsoft Edge
via Playwright. It is preserved as `scripts/browser_smoke.cjs`; it is optional
tooling and is not a runtime dependency.

## 5. Scope, deviations, and assumptions

- No change was made to the chosen Context and pipeline track or to the
  acceptance criteria in `intent.md`.
- FastAPI and pytest were added because the repository had no application
  framework or test runner. Existing Starlette/Uvicorn/websockets/httpx/pydantic
  were reused.
- An optional Node/Playwright browser script was added for UI verification. It
  is not required to run the product.
- The core guarantee assumes the backend process remains alive. In-memory tasks
  and the live connection registry are not designed to survive a process crash.
- Delivery is explicitly at-least-once, not exactly-once.
- No authentication, multi-user authorization, public deployment, real audio,
  external LLM, or hardware integration was added.
- All test messages and transcripts are synthetic.
- AC-10 timings are local-machine measurements with small synthetic histories;
  they are not production network results.

## 6. Handoff state

The implementation is ready for local demonstration:

- `python -m pytest -s -q` → 14 passed (actual run).
- Optional browser smoke → passed all 11 checks, including ten reconnect
  timings (actual run).
- `README.md` documents run commands, controls, architecture, and manual
  scenarios.
- `evidence.md` records environment, commands, observed results, acceptance
  status, corrections, and out-of-scope/not-run items.
- Remaining known gaps are listed in `evidence.md`; the largest is that backend
  process/machine crash recovery is intentionally out of scope.

## 7. Upgrade directive (real AI, speech recognition, voice responses)

### Directive supplied to the AI tool

The later user instruction was to extend, not rewrite, the working prototype
with a real LLM, real microphone speech-to-text, generated speech output, a
friendly non-technical interface, and full preservation of the existing
message lifecycle. It required inspection first, a brief report of proposed
changes before implementation, mocked automated tests with no paid API access,
a separate credentialed manual check, honest evidence, and updates to
`README.md`, `.env.example`, `evidence.md`, and this file. It also required
`intent.md` to stay intact unless a material scope change required an explicit
amendment.

`AGENTS.md` and the original `intent.md` explicitly excluded real LLM,
microphone, speaker, and production voice-assistant work. That conflict was
reported before implementation. Section 13 of `intent.md` now records the
explicit amendment; the original text was not overwritten.

### Implemented approach

- `app/config.py`: all provider/model/limit settings from environment;
  `public_dict()` exposes capability flags only, never keys.
- `app/ai.py`: one OpenAI-compatible httpx adapter for Gemini and Groq,
  Gemini first, Groq only for retryable errors, synthetic responder when no
  keys; bounded session-only history and streamed-response accumulation.
- `app/speech.py`: MIME/size validation, Groq Whisper multipart transcription,
  Groq Orpheus TTS, friendly error mapping.
- `app/db.py`: additive audio-state columns with migration; text and ACK state
  are untouched by audio state changes.
- `app/main.py`: pipeline is LLM → persist text → TTS → persist audio state →
  deliver → explicit ACK, still in an independent task. New endpoints:
  `/api/voice/config`, `/api/speech/transcribe`, `/api/audio/{response_id}`.
- `static/`: voice-first interface with large mic button, listening/processing
  status, editable recognized text, replay/stop/mute, typing alternative;
  original diagnostic controls moved into a collapsible developer panel with
  the same element IDs.
- `scripts/manual_real_provider_check.py`: optional credentialed check that
  prints observed provider/TTS/STT results and exits with "Not run" when keys
  are absent.

### Reproducible workflow (upgrade)

```bash
pip install -r requirements.txt
python -m pytest -s -q                     # 31 passed in 34.08s; final rerun 38.79s

KCA_DB_PATH="$LOCALAPPDATA/Temp/kca-ui-voice.db" \
  python -m uvicorn app.main:app --host 127.0.0.1 --port 8765
BASE_URL="http://127.0.0.1:8765" \
PLAYWRIGHT_MODULE="$LOCALAPPDATA/Temp/kca-playwright/node_modules/playwright" \
  node scripts/browser_smoke.cjs          # BROWSER SMOKE PASSED, p95 155.9 ms
```

With your own keys loaded into the server environment:

```bash
python scripts/manual_real_provider_check.py http://127.0.0.1:8000
```

This was **not run** here because no keys were present.

### Where AI-generated output was checked or corrected

| Check | What happened | Correction |
|---|---|---|
| Baseline before changes | `python -m pytest -q` → 14 passed | Recorded in `evidence.md`; used as the preservation target |
| Adapter HTTP tests | `AttributeError: no attribute api_key` | Added `self.api_key` in `OpenAICompatProvider.__init__`; 9/9 then passed |
| STT validation tests | Injected fake accepted `text/plain` because validation lived only in the real service | Moved validation into the HTTP endpoint; 8/8 voice tests then passed |
| Browser smoke after UI redesign | Legacy controls were inside a collapsed `<details>` panel and could not be filled | Opened the panel from the smoke script after load/reload; all 11 checks passed |
| Full suite after all changes | 31 passed | Recorded actual output; no test was marked Pass without a run |
| Real provider behaviour | No keys present | Marked **Not run**; manual script provided, no result fabricated |
| `intent.md` integrity | Scope changed materially | Appended explicit amendment section 13 instead of rewriting the brief |

### Scope and limitations after upgrade

- Reliability guarantees and AC-01–AC-12 are unchanged and still pass.
- Real providers are optional; synthetic/text-only mode remains the default
  without keys and is what the automated suite exercises.
- Audio is in-memory only; text history is durable. Process restart is still
  out of scope.
- Streaming is accumulated internally so the delivery protocol still sends
  one durable response per turn.
- Browser speech APIs and audible playback were not verified with a real
  microphone or listener; `evidence.md` marks those checks **Not run**.

## 8. Credentialed setup and validation (user-provided `.env`)

### Instruction

The user then supplied credentials in `.env` and asked to set up and validate.
No key values were printed, logged into artifacts, or sent to the browser.

### What was done

- Added a stdlib-only `.env` loader in `app/config.py`; real environment
  variables win. No new dependency was needed. `scripts/manual_real_provider_check.py`
  calls the same loader and prints the session ID for reproducible inspection.
- Queried the public health/voice-config endpoints: real mode, STT and TTS
  capability flags true.
- Ran the manual credentialed script. First run fell back from Gemini to Groq:
  Gemini returned 503 with the then-configured `gemini-3.8-flash`.
- Queried the key's model list, corrected `GEMINI_MODEL` to `gemini-2.5-flash`
  in `app/config.py`, `.env.example`, and the single model line in the user's
  `.env`, then restarted and reran: Gemini succeeded directly and was recorded
  by `llm_provider_succeeded` with `streamed=true`.
- Direct Groq TTS diagnostics showed HTTP 400 `model_terms_required` for
  `canopylabs/orpheus-v1-english`. This requires the account owner to accept
  terms; it was not bypassed. Text replies remain intact and `audio_status`
  became `failed` with `audio_error=tts_provider_error:http400`.
- Validated real STT with genuine speech: Gemini native TTS generated a short
  sentence, the PCM was wrapped as WAV and uploaded to KCA's Whisper endpoint,
  which returned `Hello KCA Voice Check.` with `method=groq_whisper`.
- Found a race where the retry loop delivered a response before audio-state
  persistence. Added an `audio_pending` gate around TTS preparation and added
  event-order assertions to two tests. Full suite after the fix: **31 passed
  in 35.91s**.

### Where generated output was checked or corrected

| Check | What happened | Correction |
|---|---|---|
| First real LLM run | Gemini 503, Groq fallback | Queried real model list; changed default and `.env` model to `gemini-2.5-flash`; reran successfully |
| Real TTS run | HTTP 400 `model_terms_required` | Not a code defect; documented the account action needed. Added HTTP status to `audio_error` for traceability |
| Event ordering | Retry loop delivered before audio state was persisted | Added `audio_pending` gate and regression assertions |
| STT with beep | Transcript was only `.` | Added a separate real-speech round-trip check; recorded the exact observed transcript |
| Secrets | `.env` contains live keys | Kept `.env` gitignored; never printed or copied values into docs |

### Remaining status

Real Gemini chat and real Groq Whisper STT are validated. Real Groq TTS is
**blocked by provider terms acceptance**, not by application code; text and
browser fallback still work. Real microphone capture and audible playback were
not exercised, and process-restart recovery remains out of scope.

## 9. UI/UX fixes

A later "Fix UI/UX" request added concrete usability fixes without changing
the protocol or durability guarantees: diagnostic processing delay defaults to
0 (not 800 ms); a live `voiceStatus` line tracks sending, thinking, reply, and
reconnect; main-UI labels avoid provider names and technical terms; connection
labels are friendly while retaining `restored`/`disconnected` tokens; mic
aria-labels track listening state and stop an active browser-SpeechRecognition
session; replay says "Play reply" vs "Speak reply" by `audio_status`; mobile
header shortens the subtitle. Browser smoke passed in synthetic mode (p95
**158.7 ms**); full suite **31 passed in 36.54s**. It must run against a
keyless server because it asserts a synthetic reply.

## 10. Responsive UI design fix

A later "Fix the UI Design" request changed layout only: top-right Mute is a
stable accessible `.mute-btn` (no `textContent` overwrite); `main.app-layout`
is a responsive grid with conversation left and collapsible technical/recovery
details right; `max-width:1080px` stacks chat first; no horizontal overflow,
wrapping controls, 44px targets, safe areas, scrollable logs, focus-visible,
skip link, reduced-motion, `noscript`, and friendly statuses are preserved.
Verified: `node --check`, `python -m pytest -q` 31 passed, browser smoke
p95 105.9 ms, Playwright no-overflow checks at 320/390/768/1080/1280/1920/1000px.
Screenshots cannot be rendered back to this model, so layout was verified
numerically, not visually.

## 11. Quota management, fallback and abuse-control directive

### Directive supplied

The user supplied a detailed engineering directive to investigate intermittent
"language service" failures, verify Google's current rate-limit/model
behaviour, fix Gemini configuration and provider error handling, implement
bounded retry/fallback/circuit breaking, add server-side abuse protection,
preserve all KCA reliability guarantees, add deterministic mocked tests, and
document evidence. Constraints: no Redis/Kafka/microservices, no GitHub push,
no Render deployment, no credential exposure, no live load test, and synthetic
mode must keep working.

### Implemented and checked

- Audited actual code and events first: 5 Gemini 429s with Groq fallback
  successes in local history; deprecated `gemini-2.5-flash`; discarded error
  bodies; no admission control.
- Added `app/admission.py` and rewrote `app/ai.py`; integrated both in
  `app/main.py` with persisted `failed` turns, HTTP 429/WebSocket error codes,
  and refunds. Model-aware payloads omit custom sampling for Gemini 3.x/4.x.
- Added `tests/test_provider_resilience.py` and `tests/test_abuse_control.py`
  plus integration additions. Focused: 14/14 and 10/10. Full: **58 passed in
  43.53s**. `compileall` and `node --check` OK. Browser smoke passed, p95
  **110.9 ms**.
- Manual, opt-in, single live check verified Gemini `gemini-3.5-flash-lite`
  inference and reported the sanitized event details. No fallback was invoked
  live, so real fallback is **Not run** and only mocked.

### Corrections made during this work

| Check | Issue | Correction |
|---|---|---|
| Browser smoke after adding admission | 12 handshake limit produced HTTP 403 during ten reconnect trials | Default raised to 30; rerun passed |
| Existing regression suite | Production-style quotas blocked many test messages from one IP | Test fixtures use relaxed limits; dedicated low-limit server for abuse tests |
| Provider policy | 404 invalid model stopped all fallback | Now falls back to another provider without a same-provider retry |
| Structured error parsing | Sanitizer replaced hyphens in request IDs and preferred generic error code | Preserved safe hyphens and preferred specific `ErrorInfo.reason` |
| Circuit breaker test | Threshold semantics initially misasserted | Test now verifies two failures open, skipped probe while open, half-open recovery |
| Manual script | Could print only success path | Now reports sanitized failure category and skips voice checks on failure |

All changes are local and uncommitted; no push or deployment was performed.
