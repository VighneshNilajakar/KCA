# Project Instructions --- Keep the Conversation Alive

## Mission

Build a small, reproducible browser-based prototype for the **Context
and pipeline** track of MUST's "Keep the Conversation Alive" Quest.

The prototype demonstrates that a conversational session can survive a
**client network disconnect while the backend process remains running**.
Accepted work continues independently of the WebSocket connection;
completed responses are persisted before delivery; reconnecting with the
same session ID restores history and recovers unacknowledged responses.

The prototype must also distinguish temporary **provisional transcript
updates** from durable **final transcript records**.

This is a reliability demonstration, not a production voice assistant.

## Source of truth and scope

-   Read `intent.md` before implementation. Treat it as the
    product/acceptance brief.
-   Preserve its chosen track, scope, acceptance criteria, failure
    scenarios, privacy boundaries, and four-hour execution budget.
-   If this file and `intent.md` conflict, follow the narrower scope and
    flag the conflict to the user before making a material change.
-   The HOTPIN repository, if present or linked, is context only. Do not
    copy its architecture or treat it as a blueprint.
-   Do not silently expand the project into a live voice assistant, LLM
    product, hardware integration, or production deployment.
-   Use synthetic messages and transcript events only. Do not use
    private employer/client data, real recordings, credentials, or API
    keys.

## Required behavior

### Session and message identity

-   A browser session has a stable session ID that survives page reloads
    and temporary network loss.
-   Each outgoing user message has a stable client-generated message ID.
-   Retrying an unaccepted outgoing message must reuse the same
    `(session_id, message_id)`.
-   The server deduplicates repeated submissions for that key and must
    not create duplicate logical work or finalized history records.
-   Each response has a stable response ID and remains associated with
    its originating request/message ID.
-   Support at least three concurrent in-flight messages without mixing
    their states or responses.

### Processing and persistence

-   Keep the WebSocket handler short: validate, accept, persist the
    accepted request, and schedule/coordinate work.
-   Accepted work must not be owned by the WebSocket connection. A
    client disconnect must not cancel work already accepted by the
    backend.
-   For this prototype, independent asynchronous tasks in the single
    backend process are sufficient. Keep concurrency bounded and simple.
-   Persist a completed response before attempting WebSocket delivery.
-   Keep database transactions short. Never hold a transaction open
    while simulated work runs or while waiting for network delivery.
-   A successful WebSocket send is not proof of client receipt.

### Delivery and acknowledgement

-   Use retryable delivery with stable IDs, client-side deduplication,
    and explicit application-level ACKs.
-   Only a matching client ACK may mark a response acknowledged in
    storage.
-   If an ACK is lost, the server may redeliver. The client must not
    show the same response twice and should ACK it again.
-   Do not claim exactly-once network delivery. Describe the guarantee
    as at-least-once/retryable delivery with deduplication and explicit
    acknowledgement.
-   On reconnect, retry every persisted response that remains
    unacknowledged.

### Reconnection and restoration

-   Reconnect using the same session ID.
-   Restore finalized conversation history in the correct order.
-   Restore message/request statuses and deliver pending responses.
-   The client should retry outgoing messages that were not confirmed as
    accepted, using their original IDs.
-   Show connection state and recovery activity in the UI/event log.

### Provisional and final transcript events

-   Provisional updates are temporary UI state only. They must not enter
    durable finalized conversation history.
-   A final transcript event commits one finalized user-message record.
-   Repeated finalization/retry events for the same logical turn must
    not create extra final records.
-   Use synthetic text/events. Do not imply that speech recognition
    accuracy or audio quality has been tested.

## Preferred implementation shape

Use the simplest stack that fits the existing repository. If the
repository is empty or has no relevant stack, prefer:

-   **Backend:** Python with FastAPI.
-   **Transport:** WebSocket.
-   **Persistence:** SQLite.
-   **Background work:** independent `asyncio` tasks associated with
    stable request IDs.
-   **Frontend:** minimal HTML/CSS/JavaScript using the browser
    WebSocket API.
-   **Tests:** automated backend/protocol tests plus a short,
    reproducible browser/manual scenario.

These are implementation preferences, not a reason to rewrite a working
repository. Inspect existing files and dependencies first; reuse
appropriate existing components.

Avoid Redis, Kafka, distributed queues, microservices, external LLMs,
authentication systems, and deployment infrastructure. Do not add
dependencies unless they materially help satisfy an acceptance
criterion.

## Minimal user interface

Build only what is needed to demonstrate and inspect the behavior:

-   Conversation view with clear user/assistant message identity.
-   Connection indicator: connected, disconnected, reconnecting,
    restored.
-   Message status: queued/submitted, accepted, processing, response
    ready, delivered, acknowledged, failed.
-   A lightweight event log with timestamps and IDs.
-   A way to submit synthetic text messages.
-   A way to simulate provisional and final transcript events.
-   A deterministic way to simulate a network disconnect/reconnect.
-   A way to delay synthetic processing and, if practical, drop the next
    ACK to demonstrate retry and deduplication.

Prefer a small number of obvious controls over a polished interface. Do
not build microphone or speaker controls.

## Required failure scenarios

Make these scenarios reproducible:

1.  Disconnect before server acceptance; reconnect and retry the same
    outgoing message ID; server accepts it once.
2.  Disconnect after acceptance while processing; backend finishes the
    work while the client is offline.
3.  Persist a response while offline; reconnect and receive the pending
    response.
4.  Receive a response but drop its ACK; server retries; client does not
    display a duplicate and ACKs it.
5.  Replay the same outgoing message ID; no duplicate logical request or
    finalized user record is created.
6.  Send provisional transcript updates only; none appear in durable
    finalized history.
7.  Finalize a transcript; exactly one durable final record appears,
    including after a repeated finalization event.
8.  Submit at least three requests concurrently; IDs, statuses, and
    responses remain correctly associated even when completion order
    differs.

## Acceptance criteria

Use the acceptance criteria in `intent.md` as the test contract. In
particular:

-   AC-01 to AC-03: final message persistence exactly once; provisional
    updates excluded from final history; repeated finalization
    deduplicated.
-   AC-04 to AC-06: accepted work continues while the client is offline;
    reconnect restores history; pending responses are recoverable.
-   AC-07 to AC-08: repeated submissions are deduplicated; lost ACKs
    cause safe retry without duplicate display.
-   AC-09: three concurrent requests retain independent identity and
    terminal state.
-   AC-10: measure reconnect-to-restored-state latency over ten local
    trials; target p95 ≤ 1.5 seconds.
-   AC-11: only explicit client ACKs mark responses acknowledged.
-   AC-12: event logs make the lifecycle traceable.

Targets are not results. Never mark a criterion passed unless it was
actually run and observed. Mark unrun tests **Not run** and report
failures plainly.

## Reliability boundaries

-   The core guarantee applies only while the backend process remains
    alive during the client outage.
-   Backend process/machine crash recovery is out of scope. Do not imply
    that in-memory background tasks survive a process crash.
-   Do not claim zero data loss or exactly-once delivery.
-   Use stable IDs, idempotent handling, durable records, retry, and
    explicit ACKs to make behavior observable and testable.
-   Validate client-provided IDs and payload sizes. Handle malformed
    events and WebSocket disconnect/cleanup safely.
-   Do not expose secrets or bind the prototype to a public interface
    without explicit user direction.

## Working method for the coding agent

1.  **Inspect before changing anything.** Read `intent.md`, list the
    repository, inspect existing README, dependency manifests, tests,
    and Git status. Do not overwrite existing user work.
2.  **Report the current state briefly.** Identify the existing stack,
    what can be reused, and any blockers. Do not spend time on another
    broad research exercise.
3.  **Implement the smallest end-to-end vertical slice.** First make one
    message accepted, processed independently, persisted, delivered, and
    acknowledged.
4.  **Add recovery and idempotency.** Then implement reconnect
    restoration, pending-response replay, outgoing retry, and
    deduplication.
5.  **Add transcript separation and test controls.** Keep provisional
    state separate from final database records.
6.  **Test continuously.** Run focused tests after each major behavior,
    then the full available suite. Add deterministic tests for
    disconnects, delayed processing, duplicate IDs, lost ACKs, and
    concurrency.
7.  **Keep evidence honest.** Record exact commands, environment, test
    counts, timings, failures, and tests not run. Do not invent
    measurements.
8.  **Finish with a concise handoff.** Summarize changed files, how to
    run the app, how to reproduce the key disconnect/reconnect scenario,
    test results, and known limitations.

Do not stop after producing a plan. Once the repository has been
inspected and there is no blocking ambiguity, proceed with
implementation.

## Time-box and prioritization

The total implementation budget is four hours. Do not turn this into a
multi-day build.

Prioritize in this order:

1.  Accepted work continues after client disconnect.
2.  Response is persisted before delivery.
3.  Same-session reconnect restores history and pending responses.
4.  Stable IDs, outgoing retry, deduplication, and explicit ACK
    semantics.
5.  Provisional/final transcript separation.
6.  Reproducible tests, event log, and demo polish.

If time is running short, cut styling and optional features, not the
core reliability behavior. Do not attempt process-restart durability
unless all core acceptance tests pass and meaningful time remains.

## Required project artifacts

Maintain these files:

-   `intent.md` --- product intent and acceptance targets. Update only
    when scope changes, and explain deviations.
-   `evidence.md` --- setup, exact test procedures, observed results,
    pass/fail/Not run status, measurements, reused components, and
    remaining failures.
-   `Final directive.md` --- instructions given to AI tools,
    reproducible workflow, and where AI-generated output was checked or
    corrected.

Do not fabricate the contents of `evidence.md`. Populate it from actual
runs.

## Definition of done

The project is ready for handoff when:

-   The prototype runs locally from documented commands.
-   The main disconnect-after-acceptance → backend completion →
    reconnect → response recovery flow is reproducible.
-   Response persistence precedes delivery attempts.
-   ACK and deduplication behavior is visible and tested.
-   Provisional transcript updates never become final durable records.
-   Core tests have actual recorded outcomes.
-   `evidence.md` and `Final directive.md` distinguish verified behavior
    from assumptions and remaining gaps.
