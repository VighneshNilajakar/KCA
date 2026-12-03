# KCA — Keep the Conversation Alive

A small local prototype that demonstrates **reliable conversation continuity**
and, optionally, a **real AI voice experience**. The reliability architecture
is unchanged: while the backend process stays alive, accepted work continues
through a browser disconnect; responses are persisted before delivery;
reconnecting with the same session restores history and retries unacknowledged
responses with stable IDs and explicit ACKs.

On top of that foundation, KCA can use a real LLM, Groq Whisper speech-to-text,
and Groq Orpheus text-to-speech. With no API keys configured it keeps working
in the original synthetic/text-only mode, so all automated tests run offline.

## Quick start

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000>. No keys are needed to try the app: replies are
synthetic until you configure a provider.

- Default DB: `data/kca.db` (ignored by Git). Override with `KCA_DB_PATH`.
- Run **one backend process/worker**. Background tasks and the connection
  registry are in-process.
- Bind to localhost unless you have explicit reason to expose it.

## Configure real AI and voice

Copy `.env.example` to `.env` and fill in your own keys. The app loads simple
`KEY=VALUE` entries from `.env` at startup (real environment variables take
precedence), so you can start Uvicorn directly. `.env` files are ignored by
Git. **Never paste keys into the browser or into issue reports.**

| Setting | Default | Purpose |
|---|---|---|
| `LLM_PROVIDER` | `gemini` | Primary provider (Gemini first; Groq fallback) |
| `GEMINI_API_KEY` / `GROQ_API_KEY` | empty | Provider credentials |
| `GEMINI_BASE_URL` | `https://generativelanguage.googleapis.com/v1beta/openai` | OpenAI-compatible endpoint |
| `GEMINI_MODEL` | `gemini-3.5-flash-lite` | Current stable, low-cost conversational model; deprecated `gemini-2.5-flash` routes here |
| `GEMINI_ALT_MODEL` | empty | Optional second Gemini model tried after the primary fails |
| `GROQ_BASE_URL` | `https://api.groq.com/openai/v1` | OpenAI-compatible endpoint |
| `GROQ_MODEL` | `openai/gpt-oss-20b` | Fallback chat model |
| `LLM_TIMEOUT_SECONDS` / `LLM_MAX_TOKENS` | `20` / `300` | Request budget; responses remain short |
| `LLM_CONTEXT_TURNS` / `LLM_STREAM` | `8` / `true` | Bounded history; stream is accumulated before persistence |
| `LLM_MAX_RETRIES` / `LLM_RETRY_BASE_SECONDS` | `1` / `0.25` | At most one same-provider retry with exponential backoff |
| `LLM_RETRY_MAX_SECONDS` / `LLM_RETRY_JITTER_SECONDS` | `2` / `0.25` | Retry cap and jitter |
| `LLM_BUDGET_SECONDS` | `30` | Total deadline across all providers |
| `LLM_CIRCUIT_FAILURE_THRESHOLD` / `LLM_CIRCUIT_COOLDOWN_SECONDS` | `3` / `60` | Per-provider in-process circuit breaker |
| `LLM_DAILY_QUOTA_COOLDOWN_SECONDS` | `300` | Longer cooldown for RPD/TPD exhaustion |
| `STT_ENABLED` / `GROQ_STT_MODEL` | `true` / `whisper-large-v3-turbo` | Multipart transcription |
| `MAX_AUDIO_BYTES` / `MAX_RECORDING_SECONDS` | `10485760` / `30` | Upload/duration limits |
| `TTS_ENABLED` / `GROQ_TTS_MODEL` | `true` / `canopylabs/orpheus-v1-english` | Optional speech output |
| `GROQ_TTS_VOICE` / `GROQ_TTS_FORMAT` | `Ava` / `mp3` | Voice and browser-playable format |

Model IDs change; override them via these variables if your account sees
different current models. The app never hardcodes a key or sends a key to the
frontend. `GET /api/voice/config` exposes only capability flags.

**Provider orchestration:** Gemini is attempted first. Retryable failures
(429 RPM/TPM/spend/capacity, 408, 5xx, timeout, network) get **at most one**
bounded retry with jitter and `Retry-After`/`retryDelay` support. Daily RPD/TPD
quota exhaustion is not retried on the same provider. Groq is then tried when
configured; `LLM_PROVIDER=groq` makes Groq primary and Gemini the fallback.
Invalid-model/request failures fall back without a same-provider retry.
Authentication, permission, malformed and safety failures stop fallback and are
recorded with sanitized details. `GEMINI_ALT_MODEL` adds an explicit alternative
model rather than a hardcoded chain. If all providers fail, the accepted turn is
persisted as `failed` with a friendly message; it is **not** presented as a
successful answer. With no keys, the synthetic responder remains available.

Generation parameters are model-aware: `temperature` is omitted for
Gemini 3.x/4.x (Google ignores it and may deprecate it) while `max_tokens`
stays bounded at 300 by default.

### Application-level abuse protection

Provider quotas are not used as a substitute for local admission control. All
checks run **before** persistence and before paid provider calls:

| Setting | Default |
|---|---:|
| `RATE_LIMIT_WINDOW_SECONDS` | `60` |
| `MESSAGES_PER_SESSION` / `MESSAGES_PER_IP` | `5` / `10` |
| `STT_PER_SESSION` / `STT_PER_IP` | `5` / `5` |
| `TTS_PER_SESSION` / `TTS_PER_IP` | `10` / `10` |
| `PROVISIONAL_PER_SESSION` / `PROVISIONAL_PER_IP` | `60` / `120` |
| `WS_HANDSHAKES_PER_IP` | `30` |
| `WS_CONNECTIONS_PER_IP` / `WS_CONNECTIONS_PER_SESSION` | `3` / `3` |
| `PENDING_PER_SESSION` / `PENDING_GLOBAL` | `2` / `20` |
| `TRUST_PROXY_HEADERS` | `false` |

`WS_HANDSHAKES_PER_IP` was raised from the suggested 12 to 30 after the
browser reconnect trial exceeded 12 handshakes in one minute and received
HTTP 403; the higher value still bounds abuse without breaking the demo.
Transport peer IP is used by default; arbitrary `X-Forwarded-For` is ignored.
Only with `TRUST_PROXY_HEADERS=true` is a verified Cloudflare
`CF-Connecting-IP` accepted. A shared proxy address means users share one
IP quota. Duplicate `(session_id, message_id)` submissions do not consume a
new quota or reservation, and reservations are refunded on duplicate races,
persistence errors, completion, failure and cancellation.

Gemini quotas are **per Google Cloud project, not per API key**. Rotating or
adding keys in the same project is not a workaround. Check active RPM/TPM/RPD
and spend limits in [AI Studio](https://aistudio.google.com/rate-limit);
published limits are not guaranteed capacity. RPD resets at midnight Pacific
time. Application limits and provider quotas are separate controls.

## Using the voice interface

1. Press the large microphone button. Allow microphone access when asked.
2. Speak for up to 30 seconds; press the button again to finish early.
3. KCA shows what it heard, then sends that **finalized transcript** as your
   message. You can edit the recognized text before it is sent.
4. KCA replies with text and, when TTS is configured, speaks it. Use
   **🔊 Play reply** to replay, **Stop speaking** to interrupt, and the
   speaker button in the header to mute/unmute.
5. You can interrupt playback at any time by typing a message or speaking
   again. Audio playback never acknowledges a response.

If server transcription is unavailable and the browser supports the Web Speech
API, KCA falls back to browser speech recognition and labels the transcript
method in the UI. Browser support is not universal; typing always works. Text
replies remain available even if TTS fails.

Groq's Orpheus TTS models require **terms acceptance** on the Groq account.
If the server records `audio_error = tts_provider_error:http400`, accept the
model terms in the Groq playground; until then text replies still work and the
browser SpeechSynthesis fallback can read them aloud.

Microphone audio is uploaded as multipart data, validated by MIME type and
size, processed in memory, and **not stored permanently**. The generated audio
is cached in memory by response ID so replay does not regenerate or duplicate
a message. No audio bytes or conversation text are written to the event log.

## Reliability guarantees (preserved)

- Stable session ID across reloads and outages; stable client message IDs.
- Server deduplicates `(session_id, client_message_id)` with a SQLite
  `UNIQUE` constraint; retries reuse the original ID.
- Accepted work runs in independent `asyncio` tasks, not owned by the socket;
  disconnect never cancels it.
- Assistant text is persisted **before** any delivery attempt. TTS runs after
  that and cannot erase the text response.
- Delivery is at-least-once with stable response IDs, client deduplication,
  and explicit ACKs. A send or audio playback alone never marks a response
  acknowledged.
- Reconnect restores finalized history, audio delivery state, and retries
  every unacknowledged response.
- Provisional transcript updates are UI-only; only finalization commits a
  durable record, and repeated finalization is deduplicated.

The core guarantee applies only while the backend process remains alive.
Exactly-once delivery and process-crash recovery are not claimed.

## Tests

```bash
python -m pytest -s -q
```

The suite uses a real Uvicorn server, real WebSockets, real HTTP uploads, and
a temporary SQLite database. External providers are mocked; no paid API access
is required. It covers the original AC-01–AC-12 plus mocked LLM success,
fallback, auth/permission/timeout/rate-limit handling, structured Gemini error
classification, bounded retry and jitter, circuit breaker, model payload
compatibility, context isolation, STT validation, TTS failure recovery,
offline LLM/TTS processing, dropped ACKs, replay, and abuse controls.
Recorded result: **58 passed in 43.53s** (see `evidence.md`).

Optional browser check (requires Node and Playwright/Edge). It asserts
synthetic replies, so start a server with no keys in the environment (this
empty value takes precedence over `.env`):

```bash
# In another terminal:
KCA_DB_PATH=data/smoke.db GEMINI_API_KEY= GROQ_API_KEY= \
  python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
# then:
BASE_URL=http://127.0.0.1:8000 node scripts/browser_smoke.cjs
```

Real-provider manual check (**only** with your own keys and the app running):

```bash
python scripts/manual_real_provider_check.py http://127.0.0.1:8000
```

It prints observed provider, TTS, and STT results; without keys it reports
**Not run** and exits with code 2. No real-provider result is claimed here
unless someone actually ran it and recorded it in `evidence.md`.

## Architecture

```
Browser (voice UI + WebSocket + localStorage)
   │  JSON events over /ws; audio upload /api/speech/transcribe
   ▼
FastAPI / Uvicorn (single process)
   ├── admission controller: per-session/IP quotas + bounded pending work
   ├── SQLite turns + append-only events (short transactions)
   ├── independent asyncio tasks (bounded) for LLM → persist text → TTS
   ├── in-memory audio cache keyed by response ID
   ├── provider orchestration: model-aware payload, bounded retry, fallback,
   │   circuit breaker, sanitized diagnostics
   └── at-least-once delivery loop + explicit ACK handling
   ▼
Gemini / Groq chat-completions, Groq Whisper, Groq Orpheus (all optional)
```

- `app/config.py`: env settings and a key-free public capability dictionary.
- `app/admission.py`: sliding-window quotas, bounded pending reservations,
  refunds, peer-IP handling and cleanup.
- `app/ai.py`: OpenAI-compatible adapter, structured provider errors, bounded
  retry, circuit breaker, fallback and synthetic default.
- `app/speech.py`: upload validation, Whisper transcription, Orpheus TTS.
- `app/main.py`: protocol, pipeline, delivery, ACK, and new voice endpoints.
- `app/db.py`: durable turns/events plus additive audio-state columns.
- `static/`: friendly voice UI; developer diagnostics are in a collapsible
  panel. Element IDs from the original reliability demo are preserved.
- `tests/`: offline acceptance + mocked AI/speech/reliability tests.
- `scripts/`: optional browser smoke and manual real-provider check.

### Endpoints

- `GET /api/health`, `GET /api/voice/config`
- `GET /api/sessions/<session_id>/state`, `GET .../events`
- `POST /api/speech/transcribe?session_id=...` (multipart field `audio`)
- `GET /api/audio/<response_id>?session_id=...` (generated on demand if needed)

## Manual Render deployment steps

No deployment was performed as part of this work. To deploy the current code
manually on Render's free single instance:

1. Create one **Web Service** from the repository; use the Python runtime.
2. Build command: `pip install -r requirements.txt`.
3. Start command:
   `python -m uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1`.
   Keep exactly one worker; session state, pending reservations and circuit
   state are process-local.
4. Set `GEMINI_API_KEY`, `GEMINI_MODEL=gemini-3.5-flash-lite`, and optionally
   `GROQ_API_KEY` / `GROQ_MODEL` in Render's dashboard. Do not commit `.env`.
5. Set abuse-control variables from `.env.example`; keep
   `TRUST_PROXY_HEADERS=false` unless the ingress path is verified.
6. Do not assume a persistent filesystem; `data/kca.db` is local SQLite state
   and in-memory background work does not survive a process restart.
7. Verify with `GET /api/health` (expect `llm_mode=real` when keys are set),
   then run one chat turn and inspect the session event log.

## Known limitations

- Recovery holds only while the backend process stays alive.
- Single process; no multi-worker coordination, auth, or deployment hardening.
- Rate-limit counters, pending reservations and circuit-breaker state are
  in-memory and reset when the Render process restarts.
- A shared proxy IP makes all users behind it share one IP-based quota;
  proxy headers are ignored unless explicitly enabled.
- Provider quota values are project-specific; inspect AI Studio rather than
  assuming published numbers. API-key rotation in one project does not evade
  project quotas.
- Streaming is accumulated internally before one durable response is
  delivered; it is not token-by-token in the UI.
- Browser SpeechSynthesis/MediaRecorder/Web Speech support varies by browser.
- Audio is cached in memory and is lost on restart; text history is not.
- Model IDs, quotas, and pricing are provider-controlled; defaults are
  documented starting points, not guarantees.
- Local timings do not represent production network conditions. See
  `evidence.md` for actual test results and `intent.md` for the scope amendment.
