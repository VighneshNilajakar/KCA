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
