# intent.md --- Keep the Conversation Alive

## 1. Problem in my own words

A conversational assistant is only useful if a user can trust the
conversation to continue when the network connection is unreliable. A
temporary client disconnect should not erase accepted work, lose the
conversation's context, or cause a completed response to disappear.

The prototype will focus on the **Context and pipeline** track of MUST's
"Keep the Conversation Alive" Quest. It will demonstrate a session that
can disconnect and reconnect while the backend remains running, with the
conversation restored and outstanding messages delivered safely.

The prototype will also distinguish **provisional transcript updates**
from **final transcript records**. Interim text is temporary and must
not be treated as a committed conversation turn. Only a finalized
transcript is added to the durable conversation history.

The goal is not to build a complete voice assistant. It is to make the
reliability behavior visible, testable, and reproducible with a small
synthetic browser-based demonstration.

## 2. User value

A user should be able to:

-   Submit a message and temporarily lose the network connection without
    losing work already accepted by the server.
-   Reconnect to the same session and recover the conversation context.
-   Receive responses that completed while the client was offline.
-   Retry an outgoing message safely without creating duplicate work.
-   See whether a message is provisional, final, processing, ready for
    delivery, or acknowledged.

This improves continuity and trust. The user does not need to know
whether a response completed during a short network outage.

## 3. Chosen track and scope

**Chosen track:** Context and pipeline.

### In scope

1.  A browser client with a stable session ID.
2.  A backend that accepts messages and assigns or validates stable
    message IDs.
3.  Durable storage of accepted messages and completed responses.
4.  Background processing that continues when the browser disconnects,
    provided the backend process remains alive.
5.  Reconnection using the same session ID.
6.  Restoration of conversation history and delivery of responses that
    have not been acknowledged.
7.  Application-level acknowledgements and deduplication.
8.  A visible distinction between provisional transcript updates and
    finalized transcript records.
9.  A lightweight event log showing acceptance, processing, persistence,
    delivery, acknowledgement, disconnect, reconnect, and restoration.
10. Reproducible tests using synthetic text/events. Synthetic speech may
    be used only if it does not threaten the four-hour time limit.

### Explicitly out of scope

-   A production-grade, always-on voice assistant.
-   Real microphone/speaker streaming or physical embedded hardware.
-   Acoustic echo cancellation, noise suppression, or room-acoustics
    testing.
-   A production LLM, external tool integrations, or real customer data.
-   Multi-server or multi-worker coordination.
-   Redis, Kafka, distributed queues, or microservice infrastructure.
-   Authentication, multi-user authorization, and production deployment
    hardening.
-   Guaranteed recovery after the backend process or machine itself
    crashes. The core test assumes the backend remains running during
    the client network outage.
-   Exactly-once network delivery. The design uses retryable delivery,
    stable IDs, deduplication, and explicit acknowledgements.

Backend-process restart recovery may be considered only if the core
acceptance tests are complete and time remains.

## 4. Proposed architecture

The simplest architecture that can demonstrate the required behavior
will be preferred. The current candidate is:

  -----------------------------------------------------------------------
  Layer                   Proposed choice         Responsibility
  ----------------------- ----------------------- -----------------------
  Browser client          Minimal HTML/JavaScript Maintain session
                          interface               identity, submit
                                                  messages, display
                                                  transcript and status,
                                                  reconnect, acknowledge
                                                  responses

  Backend                 Python with FastAPI     Accept connections and
                                                  messages, manage
                                                  session events,
                                                  coordinate processing

  Live transport          WebSocket               Bidirectional
                                                  client/server events
                                                  and connection
                                                  lifecycle

  Persistence             SQLite                  Store finalized
                                                  conversation records,
                                                  message status,
                                                  responses, and
                                                  acknowledgement state

  Background work         Independent             Process accepted work
                          asynchronous task per   without tying it to the
                          accepted request, with  WebSocket connection
                          bounded/simple          
                          concurrency             
  -----------------------------------------------------------------------

These are proposed implementation choices, not claims that a production
deployment has been validated. If a simpler available tool or library
satisfies the same tests within the time limit, prefer reuse over
unnecessary custom infrastructure.

### 4.1 Message lifecycle

A client message should move through a clear lifecycle:

`created → submitted → accepted → processing → response_persisted → delivered → acknowledged`

A response must be persisted before the server attempts to deliver it. A
successful WebSocket send only means the server handed data to the
connection; it does **not** prove that the browser received or stored
it. The client therefore sends an explicit acknowledgement containing
the response ID.

If delivery or acknowledgement is uncertain, the server may send the
response again. The client uses the stable response ID to avoid
displaying it twice.

### 4.2 Reconnection and recovery

1.  The client retains its session ID across a temporary disconnect.
2.  The client reconnects and identifies the same session.
3.  The server loads the session's durable conversation records.
4.  The server identifies responses that have not been acknowledged.
5.  The server sends the required history/state and retries pending
    responses.
6.  The client deduplicates by stable IDs and acknowledges each response
    after accepting it.
7.  The server records acknowledgements.

The client should also retain outgoing messages that have not received
server acceptance. On reconnect, it retries them with the **same message
IDs**. The server must deduplicate repeated submissions for the same
session and message ID.

### 4.3 Provisional versus final transcript

Provisional transcript updates are temporary display/state updates. They
may change as recognition progresses and must not be inserted into the
durable finalized conversation history.

A final transcript event commits the recognized text as the user message
for that turn. The final record should be persisted once, identified by
a stable ID. Repeated finalization or retry events must not create
duplicate final records.

For this prototype, transcript events can be synthetic. The test must
prove the data separation and commit behavior; it does not claim to
measure speech-recognition accuracy.

### 4.4 Work outside the live path

The WebSocket handler should do only the work needed to validate and
accept an event, persist the required state, and coordinate processing.
Simulated heavy work should run independently of the connection handler.
Disconnecting the browser must not cancel work that the backend has
already accepted.

Keep database transactions short. Do not hold a database transaction
open while simulated work is running or while waiting for network
delivery.

## 5. Numeric acceptance criteria

These are **proposed targets for the prototype**, not measured results.
Actual results must be recorded in `evidence.md` after running the
tests. If a target cannot be met, report the failure rather than
changing the result.

  -----------------------------------------------------------------------------
  ID                      Test                    Acceptance target
  ----------------------- ----------------------- -----------------------------
  AC-01                   Submit and finalize a   10/10 finalized messages
                          synthetic user message  appear in durable history
                                                  exactly once

  AC-02                   Provisional transcript  10/10 provisional-only
                          isolation               updates remain absent from
                                                  finalized durable history

  AC-03                   Final transcript commit 10/10 finalization events
                                                  create one durable final
                                                  record each; repeated
                                                  finalization creates zero
                                                  additional records

  AC-04                   Disconnect after server In 10/10 trials, the accepted
                          acceptance while        request completes while the
                          processing continues    backend remains running and
                                                  the client is disconnected

  AC-05                   Reconnect and restore   In 10/10 trials, reconnecting
                          context                 with the same session ID
                                                  restores all finalized
                                                  records for the test session
                                                  in the correct order

  AC-06                   Recover unacknowledged  In 10/10 trials, every
                          responses               response persisted
                                                  before/during the outage is
                                                  available for delivery after
                                                  reconnect until acknowledged

  AC-07                   Duplicate outgoing      Replaying the same
                          submission              `(session_id, message_id)` 10
                                                  times creates one accepted
                                                  logical request and one final
                                                  user-message record

  AC-08                   Lost acknowledgement    If the client receives a
                                                  response but its ACK is
                                                  deliberately dropped, retry
                                                  delivery does not create a
                                                  duplicate visible response;
                                                  the client eventually ACKs it

  AC-09                   Concurrent requests     Submit 3 messages in one
                                                  session before all have
                                                  completed; each retains its
                                                  own ID and reaches a terminal
                                                  state without
                                                  cross-associating responses

  AC-10                   Recovery latency        In 10 trials on the same
                                                  local machine, measure
                                                  reconnect-to-restored-state
                                                  time; target p95 ≤ 1.5
                                                  seconds for the small
                                                  synthetic test history

  AC-11                   Delivery                Every response marked
                          acknowledgement         acknowledged in storage has a
                                                  matching client ACK event; a
                                                  send attempt alone must never
                                                  mark it acknowledged

  AC-12                   Event traceability      Every test scenario produces
                                                  an event log sufficient to
                                                  identify acceptance,
                                                  processing, persistence,
                                                  delivery attempt, reconnect,
                                                  and ACK outcome
  -----------------------------------------------------------------------------

### Measurement notes

-   Use a fixed, documented local test setup and the same synthetic test
    data for repeated trials.
-   Record the number of successful trials and failures for each
    acceptance criterion.
-   Measure recovery latency from the client reconnect action to the
    point at which the client has restored the expected state and can
    interact again.
-   Include message IDs and timestamps in logs so that ordering and
    duplicate behavior can be checked.
-   Do not report a target as a result. Do not claim "zero loss" unless
    the defined tests support that statement.
-   A test that was not run must be marked **Not run**.

## 6. Required failure scenarios

The prototype should make the following cases testable:

1.  **Disconnect before server acceptance:** the client retries the same
    outgoing message ID after reconnect; the server accepts it once.
2.  **Disconnect after acceptance, during processing:** backend
    processing continues while the browser is offline.
3.  **Response persisted but not delivered:** reconnect causes the
    pending response to be offered again.
4.  **Response received but ACK lost:** the server retries; the client
    deduplicates and sends the ACK again.
5.  **Repeated outgoing message:** retrying the same message ID does not
    create duplicate work or history.
6.  **Provisional transcript only:** an interim transcript update is
    visible as provisional but is not committed as a final conversation
    record.
7.  **Final transcript event:** the final transcript is committed once
    and appears in restored history.
8.  **Multiple in-flight requests:** messages and responses remain
    associated with their own IDs even if completion order differs from
    submission order.

## 7. Four-hour execution plan

The Quest allows a maximum of four hours of work. The implementation
must be cut to fit that limit.

  -----------------------------------------------------------------------
  Elapsed time            Work                    Exit condition
  ----------------------- ----------------------- -----------------------
  0:00--0:20              Confirm environment,    One runnable project
                          inspect available       skeleton; chosen
                          libraries/tools, create dependencies recorded
                          a minimal project and   
                          test checklist          

  0:20--1:10              Implement session       A message can be
                          identity, message IDs,  accepted and stored
                          persistence, and basic  
                          WebSocket events        

  1:10--2:00              Implement independent   A response is persisted
                          processing, response    before delivery and is
                          persistence, ACK state, not marked acknowledged
                          and deduplication       by send alone

  2:00--2:45              Implement               A browser reconnects to
                          disconnect/reconnect,   the same session and
                          history restoration,    recovers state
                          and pending-response    
                          retry                   

  2:45--3:15              Implement               Provisional and final
                          provisional/final       states are visibly and
                          transcript separation   durably distinct
                          and minimal UI/event    
                          log                     

  3:15--3:45              Run the                 Core disconnect,
                          highest-priority        reconnect, persistence,
                          failure tests and       deduplication, and
                          record actual results   transcript tests have
                                                  evidence

  3:45--4:00              Fix only critical       Reproducible demo and
                          defects; capture demo   honest list of
                          evidence and prepare    remaining failures
                          submission notes        
  -----------------------------------------------------------------------

If time is lost, prioritize in this order:

1.  Accepted work continues after client disconnect.
2.  Response persistence before delivery.
3.  Reconnect with the same session ID and restore history/pending
    responses.
4.  Stable IDs, retry, deduplication, and ACK semantics.
5.  Provisional/final transcript separation.
6.  Event-log polish and optional visual improvements.

Do not add infrastructure or features that jeopardize the core recovery
demonstration.

## 8. Reuse-first approach

Before implementing a component, inspect existing project dependencies
and available libraries for:

-   WebSocket support in the selected backend framework.
-   Browser WebSocket APIs and reconnection behavior.
-   SQLite support and transaction handling.
-   Existing UUID/message-ID utilities.
-   Test tools for simulating disconnects, delayed processing, and
    dropped acknowledgements.

Reuse standard framework and database capabilities where practical.
Custom work should be limited to the application-level session protocol,
persistence rules, transcript state separation, and recovery behavior
that the selected tools do not provide directly.

The final report must identify what was reused, what was implemented,
and any assumptions. Do not claim a tool or library was evaluated unless
it was actually inspected or tested.

## 9. Security, privacy, and reliability boundaries

-   Use synthetic messages and test data only.
-   Do not use recordings or personal data without explicit consent.
-   Do not include API keys, credentials, or private employer/client
    information in the repository or submission.
-   Keep the prototype local or use a deployment configuration that does
    not expose sensitive data.
-   Treat client-provided IDs and event payloads as untrusted input and
    validate their format and size.
-   Do not claim exactly-once delivery. Describe the behavior accurately
    as retryable delivery with stable IDs, deduplication, and explicit
    acknowledgement.
-   The core recovery guarantee applies only while the backend process
    remains alive. Process-crash recovery is outside the core scope.

## 10. Evidence and submission plan

The implementation is not complete until its behavior is demonstrated
and its results are recorded.

The submission should include:

-   **Working deliverable:** a runnable project link or other
    Quest-accepted working demonstration.
-   **`intent.md`:** this document, updated if the implementation scope
    changes.
-   **`Final directive.md`:** the instructions supplied to AI tools, the
    reproducible workflow, and the places where generated output was
    checked or corrected.
-   **`evidence.md`:** test setup, test steps, actual before/after
    measurements, acceptance results, reused components, AI
    assistance/corrections, and remaining failures.
-   **Loom video:** no more than five minutes; show the working behavior
    and at least one disconnect/reconnect recovery scenario, rather than
    relying on slides.

Evidence must distinguish: - planned target, - test procedure, -
observed result, - pass/fail/not-run status.

No implementation result or performance measurement is claimed in this
intent document.

## 11. Timeline and start condition

The Quest brief states a maximum of **four hours of work** and a
submission window of **48 hours from receiving the Quest**. It also
states that the four-hour work timer starts only when **Accept & Start**
is clicked.

The available message timestamps are: - Quest page message:
`2026-11-30T16:25:38Z` - Recruiter message: `2026-11-30T16:27:47Z`

These timestamps establish when the messages were sent, but do not
independently prove the exact time the Quest was received by the
candidate. Therefore, this document does not assert an exact submission
deadline. Confirm the receipt timestamp and the displayed MatchHire
deadline before starting.

Acceptance of the Quest and activation of the four-hour timer have not
been assumed in this document.

## 12. Open decisions to resolve before or during implementation

-   Confirm the exact receipt timestamp and MatchHire deadline.
-   Confirm the Quest has been accepted and the four-hour timer has
    started before treating the execution plan as active.
-   Confirm the simplest viable backend and dependency versions in the
    actual development environment.
-   Decide whether the demo will use synthetic transcript events only or
    synthetic speech if time permits.
-   Record any deviation from this intent in `evidence.md`, including
    why the scope changed.

## 13. Explicit amendment — real AI and voice extension (2026-12-01)

The original brief above is retained unchanged. A later user directive
materially expanded the scope: add a real LLM, microphone speech-to-text,
generated speech output, and a friendly non-technical interface while keeping
the reliability architecture intact. This section is the explicit amendment
required by sections 10 and 12 of the original brief.

### What changed

-   The LLM, STT, and TTS features described in sections 2–4 of the upgrade
    directive are now in scope. The product may behave as a small voice
    assistant when credentials are configured.
-   New acceptance targets (in addition to AC-01–AC-12, which are unchanged):
    a genuine LLM reply for a typed message; transcription of recorded audio;
    exactly-once finalization of the transcript; session-isolated context;
    playable assistant audio with replay/stop/mute; text survives TTS failure;
    work continues through disconnect during LLM or TTS processing; audio
    state is restored on reconnect; a lost ACK creates no duplicate message.
-   Synthetic replies remain the default when no API key is configured so the
    offline reliability suite is reproducible without paid access.

### What did not change

-   The Context and pipeline track, the durability and acknowledgement rules,
    the eight failure scenarios, and the honesty requirements (targets are not
    results; unrun tests are **Not run**).
-   The core guarantee still applies only while the backend process remains
    alive. Process-crash recovery, exactly-once delivery, zero data loss,
    production deployment, authentication, and hardware integration remain
    out of scope.
-   No private recordings, credentials, or client data may be used in tests or
    evidence. Real-provider results are only claimable after an actual run
    with the user's own keys and must be recorded in `evidence.md`.

The upgrade directive explicitly said to keep this file intact unless a
material scope change required an amendment; that condition was met here.
