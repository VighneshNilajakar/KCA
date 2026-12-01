"use strict";

const SESSION_KEY = "kca.session_id.v1";
const OUTBOX_KEY = "kca.outbox.v1";
const MAX_LOG_ENTRIES = 400;
const ID_RE = /^[A-Za-z0-9_-]{8,64}$/;

const $ = (id) => document.getElementById(id);

function uuid() {
  if (window.crypto && typeof window.crypto.randomUUID === "function") {
    return window.crypto.randomUUID();
  }
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (char) => {
    const random = (Math.random() * 16) | 0;
    const value = char === "x" ? random : (random & 0x3) | 0x8;
    return value.toString(16);
  });
}

function getOrCreateSessionId() {
  try {
    const existing = window.localStorage.getItem(SESSION_KEY);
    if (existing && ID_RE.test(existing)) return existing;
    const created = uuid();
    window.localStorage.setItem(SESSION_KEY, created);
    return created;
  } catch (error) {
    return uuid();
  }
}

function loadOutbox() {
  try {
    const parsed = JSON.parse(window.localStorage.getItem(OUTBOX_KEY) || "[]");
    if (!Array.isArray(parsed)) return [];
    return parsed
      .filter(
        (item) =>
          item &&
          typeof item.client_message_id === "string" &&
          ID_RE.test(item.client_message_id) &&
          typeof item.text === "string" &&
          item.text.length > 0 &&
          item.text.length <= 1000 &&
          (item.kind === "submit" || item.kind === "finalize")
      )
      .map((item) => ({
        kind: item.kind,
        client_message_id: item.client_message_id,
        text: item.text,
        delay_ms: Number.isInteger(item.delay_ms)
          ? Math.max(0, Math.min(10000, item.delay_ms))
          : 0,
        created_at:
          typeof item.created_at === "string"
            ? item.created_at
            : new Date().toISOString(),
      }));
  } catch (error) {
    return [];
  }
}

const sessionId = getOrCreateSessionId();

const state = {
  ws: null,
  manualDisconnect: false,
  reconnectTimer: null,
  reconnectStartedAt: null,
  connectedOnce: false,
  turns: new Map(),
  turnOrder: [],
  responseSeen: new Set(),
  eventLog: [],
  seenServerEventIds: new Set(),
  outbox: loadOutbox(),
  provisional: { turnId: null, text: "" },
  lastFinalize: null,
  dropNextAck: false,
  localEventSeq: 0,
};

const els = {
  sessionId: $("sessionId"),
  connectionBadge: $("connectionBadge"),
  turnCount: $("turnCount"),
  conversation: $("conversation"),
  emptyState: $("emptyState"),
  provisionalArea: $("provisionalArea"),
  provisionalText: $("provisionalText"),
  composer: $("composer"),
  messageInput: $("messageInput"),
  delayInput: $("delayInput"),
  disconnectBtn: $("disconnectBtn"),
  reconnectBtn: $("reconnectBtn"),
  dropAck: $("dropAck"),
  recoveryStatus: $("recoveryStatus"),
  transcriptInput: $("transcriptInput"),
  provisionalBtn: $("provisionalBtn"),
  finalizeBtn: $("finalizeBtn"),
  repeatFinalizeBtn: $("repeatFinalizeBtn"),
  transcriptState: $("transcriptState"),
  eventLog: $("eventLog"),
  clearLogBtn: $("clearLogBtn"),
};

function shortId(value) {
  if (!value) return "—";
  return String(value).length > 14
    ? `${String(value).slice(0, 8)}…${String(value).slice(-4)}`
    : String(value);
}

function nowIso() {
  return new Date().toISOString();
}

function clampDelay(value) {
  const parsed = Number.parseInt(value, 10);
  if (!Number.isFinite(parsed)) return 0;
  return Math.max(0, Math.min(10000, parsed));
}

function isSocketOpen() {
  return Boolean(state.ws && state.ws.readyState === WebSocket.OPEN);
}

function send(payload) {
  if (!isSocketOpen()) return false;
  try {
    state.ws.send(JSON.stringify(payload));
    return true;
  } catch (error) {
    logEvent("ws_send_error", { message: String(error) });
    return false;
  }
}

function setConnection(kind) {
  const labels = {
    connected: "connected",
    disconnected: "disconnected",
    reconnecting: "reconnecting",
    restored: "connected · restored",
  };
  els.connectionBadge.textContent = labels[kind] || kind;
  els.connectionBadge.className = `badge state-${kind}`;
}

function saveOutbox() {
  try {
    window.localStorage.setItem(OUTBOX_KEY, JSON.stringify(state.outbox));
  } catch (error) {
    logEvent("outbox_storage_error", { message: String(error) });
  }
}

function enqueueOutbox(item) {
  const existing = state.outbox.find(
    (entry) =>
      entry.kind === item.kind &&
      entry.client_message_id === item.client_message_id
  );
  if (existing) {
    existing.text = item.text;
    existing.delay_ms = item.delay_ms;
  } else {
    state.outbox.push(item);
  }
  saveOutbox();
}

function removeOutbox(clientMessageId) {
  const before = state.outbox.length;
  state.outbox = state.outbox.filter(
    (item) => item.client_message_id !== clientMessageId
  );
  if (state.outbox.length !== before) saveOutbox();
}

function pendingOutboxCount() {
  return state.outbox.length;
}

function logEvent(type, detail = {}, options = {}) {
  state.localEventSeq += 1;
  state.eventLog.push({
    key: `local-${state.localEventSeq}`,
    source: "client",
    ts: nowIso(),
    type,
    detail,
    client_message_id: options.client_message_id || null,
    response_id: options.response_id || null,
  });
  if (state.eventLog.length > MAX_LOG_ENTRIES) {
    state.eventLog = state.eventLog.slice(-MAX_LOG_ENTRIES);
  }
  renderEvents();
}

function addServerEvent(event) {
  if (
    event == null ||
    event.id == null ||
    state.seenServerEventIds.has(event.id)
  ) {
    return;
  }
  state.seenServerEventIds.add(event.id);
  state.eventLog.push({
    key: `server-${event.id}`,
    source: "server",
    ts: event.ts || nowIso(),
    type: event.type || "server_event",
    detail: event.detail,
    client_message_id: event.client_message_id,
    response_id: event.response_id,
  });
  if (state.eventLog.length > MAX_LOG_ENTRIES) {
    state.eventLog = state.eventLog.slice(-MAX_LOG_ENTRIES);
  }
}

function formatTime(ts) {
  const date = new Date(ts);
  if (Number.isNaN(date.getTime())) return String(ts);
  return date.toISOString().slice(11, 23);
}

function renderEvents() {
  const fragment = document.createDocumentFragment();
  const events = [...state.eventLog]
    .sort((a, b) => String(a.ts).localeCompare(String(b.ts)))
    .slice(-250);

  for (const event of events) {
    const item = document.createElement("li");
    item.className = `source-${event.source}`;

    const time = document.createElement("span");
    time.className = "ev-time";
    time.textContent = formatTime(event.ts);
    item.appendChild(time);

    const type = document.createElement("span");
    type.className = "ev-type";
    type.textContent = ` ${event.type}`;
    item.appendChild(type);

    const bits = [];
    if (event.client_message_id) {
      bits.push(`msg=${shortId(event.client_message_id)}`);
    }
    if (event.response_id) {
      bits.push(`resp=${shortId(event.response_id)}`);
    }
    if (event.detail && Object.keys(event.detail).length > 0) {
      bits.push(JSON.stringify(event.detail));
    }
    if (bits.length > 0) {
      const detail = document.createElement("span");
      detail.className = "ev-detail";
      detail.textContent = ` ${bits.join(" ")}`;
      item.appendChild(detail);
    }
    fragment.appendChild(item);
  }

  els.eventLog.replaceChildren(fragment);
  els.eventLog.scrollTop = els.eventLog.scrollHeight;
}

function ensureTurn(clientMessageId, fallback = {}) {
  let turn = state.turns.get(clientMessageId);
  if (!turn) {
    turn = {
      client_message_id: clientMessageId,
      user_text: fallback.user_text || "",
      origin: fallback.origin || "typed",
      status: fallback.status || "submitted",
      created_at: fallback.created_at || nowIso(),
      response: null,
    };
    state.turns.set(clientMessageId, turn);
    state.turnOrder.push(clientMessageId);
  }
  return turn;
}

function applyTurn(turn, options = {}) {
  if (!turn || !turn.client_message_id) return;
  const existing = ensureTurn(turn.client_message_id, turn);

  if (typeof turn.user_text === "string") existing.user_text = turn.user_text;
  if (turn.origin === "typed" || turn.origin === "transcript") {
    existing.origin = turn.origin;
  }
  if (turn.created_at) existing.created_at = turn.created_at;

  if (turn.response) {
    existing.response = { ...turn.response };
    state.responseSeen.add(turn.response.response_id);
  }

  if (existing.response) {
    if (existing.response.acknowledged) {
      existing.status = "acknowledged";
    } else if (options.fromSnapshot) {
      existing.status = "delivered";
    } else if (turn.status) {
      existing.status = turn.status;
    }
  } else if (turn.status) {
    existing.status = turn.status;
  }

  renderConversation();

  if (existing.response && !existing.response.acknowledged) {
    maybeAck(existing.response.response_id);
  }
}

function renderConversation() {
  const fragment = document.createDocumentFragment();
  let rendered = 0;

  for (const clientMessageId of state.turnOrder) {
    const turn = state.turns.get(clientMessageId);
    if (!turn) continue;
    rendered += 1;

    const article = document.createElement("article");
    article.className = "turn";

    const head = document.createElement("div");
    head.className = "turn-head";

    const role = document.createElement("span");
    role.className = "role";
    role.textContent = "YOU";
    head.appendChild(role);

    const origin = document.createElement("span");
    origin.className = `tag tag-${turn.origin || "typed"}`;
    origin.textContent = turn.origin === "transcript" ? "final transcript" : "typed";
    head.appendChild(origin);

    const status = document.createElement("span");
    status.className = `status status-${turn.status || "submitted"}`;
    status.textContent = String(turn.status || "submitted").replaceAll("_", " ");
    head.appendChild(status);

    const id = document.createElement("span");
    id.className = "id-chip";
    id.textContent = `id ${shortId(turn.client_message_id)}`;
    head.appendChild(id);
    article.appendChild(head);

    const text = document.createElement("p");
    text.className = "user-text";
    text.textContent = turn.user_text || "(no text)";
    article.appendChild(text);

    if (turn.response) {
      const response = document.createElement("div");
      response.className = "response";

      const responseHead = document.createElement("div");
      responseHead.className = "response-head";
      const responseRole = document.createElement("span");
      responseRole.className = "role";
      responseRole.textContent = "ASSISTANT";
      responseHead.appendChild(responseRole);

      const responseId = document.createElement("span");
      responseId.className = "id-chip";
      responseId.textContent = `response ${shortId(turn.response.response_id)}`;
      responseHead.appendChild(responseId);

      const attempts = document.createElement("span");
      attempts.className = "id-chip";
      attempts.textContent = `delivery attempts: ${turn.response.delivery_attempts || 0}`;
      responseHead.appendChild(attempts);

      response.appendChild(responseHead);

      const responseText = document.createElement("p");
      responseText.className = "response-text";
      responseText.textContent = turn.response.text || "";
      response.appendChild(responseText);

      article.appendChild(response);
    }

    fragment.appendChild(article);
  }

  els.conversation.replaceChildren(fragment);
  if (rendered === 0) {
    const empty = document.createElement("p");
    empty.className = "empty";
    empty.textContent =
      "No durable turns yet. Send a synthetic message or finalize a transcript.";
    els.conversation.appendChild(empty);
  }
  els.turnCount.textContent = `${rendered} turn${rendered === 1 ? "" : "s"}`;
  els.conversation.scrollTop = els.conversation.scrollHeight;
  renderProvisional();
}

function renderProvisional() {
  if (state.provisional.turnId && state.provisional.text) {
    els.provisionalArea.classList.remove("hidden");
    els.provisionalText.textContent = state.provisional.text;
  } else {
    els.provisionalArea.classList.add("hidden");
    els.provisionalText.textContent = "";
  }
}

function clearProvisional() {
  state.provisional = { turnId: null, text: "" };
  renderProvisional();
}

function maybeAck(responseId) {
  if (!responseId) return;
  if (state.dropNextAck) {
    state.dropNextAck = false;
    els.dropAck.checked = false;
    logEvent("ack_dropped", { response_id: responseId });
    return;
  }
  if (!isSocketOpen()) {
    logEvent("ack_deferred_offline", { response_id: responseId });
    return;
  }
  if (send({ type: "ack", session_id: sessionId, response_id: responseId })) {
    logEvent("ack_sent", { response_id: responseId });
  }
}

function handleSessionState(message) {
  const restoreMs =
    state.reconnectStartedAt == null
      ? null
      : Math.round(performance.now() - state.reconnectStartedAt);
  state.reconnectStartedAt = null;
  setConnection("restored");

  const serverTurns = Array.isArray(message.turns) ? message.turns : [];
  const serverIds = new Set(
    serverTurns.map((turn) => turn.client_message_id).filter(Boolean)
  );
  const localOnly = state.turnOrder.filter((id) => !serverIds.has(id));
  state.turnOrder = [
    ...serverTurns.map((turn) => turn.client_message_id).filter(Boolean),
    ...localOnly,
  ];

  for (const event of message.events || []) addServerEvent(event);
  for (const turn of serverTurns) applyTurn(turn, { fromSnapshot: true });

  // Only server-confirmed turns leave the outbox. Locally queued turns are
  // intentionally absent from the snapshot and must be retried with the same
  // message ID after reconnect.
  state.outbox = state.outbox.filter(
    (item) => !serverIds.has(item.client_message_id)
  );
  saveOutbox();

  const pendingCount = Array.isArray(message.pending_response_ids)
    ? message.pending_response_ids.length
    : 0;
  const restoreText =
    restoreMs == null ? "restored" : `restored in ${restoreMs} ms`;
  els.recoveryStatus.textContent =
    `${restoreText}: ${serverTurns.length} turn(s), ` +
    `${pendingCount} pending response(s), ` +
    `${pendingOutboxCount()} unaccepted outgoing message(s).`;

  logEvent("session_state_received", {
    turns: serverTurns.length,
    pending_responses: pendingCount,
    restore_ms: restoreMs,
  });
  renderEvents();
  renderConversation();
  retryOutbox();
}

function onMessageAccepted(message) {
  if (!message.turn) return;
  removeOutbox(message.turn.client_message_id);
  applyTurn(message.turn);
  logEvent(message.duplicate ? "duplicate_accepted" : "message_accepted", {
    duplicate: Boolean(message.duplicate),
    origin: message.turn.origin,
    status: message.turn.status,
  }, { client_message_id: message.turn.client_message_id });

  if (state.lastFinalize &&
      state.lastFinalize.turn_id === message.turn.client_message_id) {
    els.repeatFinalizeBtn.disabled = false;
  }
}

function onRequestStatus(message) {
  const turn = state.turns.get(message.client_message_id);
  if (turn) {
    turn.status = message.status;
    renderConversation();
  }
  logEvent("request_status", { status: message.status }, {
    client_message_id: message.client_message_id,
  });
}

function onResponse(message) {
  const known = state.responseSeen.has(message.response_id);
  const turn = ensureTurn(message.client_message_id, {
    user_text: "",
    status: "response_ready",
    created_at: message.response_created_at || nowIso(),
  });

  const sameResponse =
    turn.response && turn.response.response_id === message.response_id;
  turn.response = {
    response_id: message.response_id,
    text: message.text,
    created_at: message.response_created_at,
    acknowledged: Boolean(turn.response && turn.response.acknowledged),
    delivery_attempts: message.delivery_attempt || 0,
  };
  if (!turn.response.acknowledged) turn.status = "delivered";
  state.responseSeen.add(message.response_id);

  renderConversation();
  logEvent(known || sameResponse ? "response_duplicate_ignored" : "response_received", {
    delivery_attempt: message.delivery_attempt,
    trigger: message.delivery_trigger,
  }, {
    client_message_id: message.client_message_id,
    response_id: message.response_id,
  });
  maybeAck(message.response_id);
}

function onAckConfirmed(message) {
  let turn = message.client_message_id
    ? state.turns.get(message.client_message_id)
    : null;
  if (!turn) {
    for (const candidate of state.turns.values()) {
      if (candidate.response &&
          candidate.response.response_id === message.response_id) {
        turn = candidate;
        break;
      }
    }
  }
  if (turn && turn.response) {
    turn.response.acknowledged = true;
    turn.response.acknowledged_at =
      (message.turn && message.turn.response && message.turn.response.acknowledged_at) ||
      nowIso();
    turn.status = "acknowledged";
    renderConversation();
  }
  logEvent("ack_confirmed", {
    already_acknowledged: Boolean(message.already_acknowledged),
  }, {
    client_message_id: message.client_message_id,
    response_id: message.response_id,
  });
}

function handleMessage(message) {
  switch (message.type) {
    case "session_state":
      handleSessionState(message);
      break;
    case "message_accepted":
      onMessageAccepted(message);
      break;
    case "request_status":
      onRequestStatus(message);
      break;
    case "response":
      onResponse(message);
      break;
    case "ack_confirmed":
      onAckConfirmed(message);
      break;
    case "ack_rejected":
      logEvent("ack_rejected", {
        reason: message.reason,
      }, { response_id: message.response_id });
      break;
    case "provisional_recorded":
      logEvent("provisional_recorded", { durable: Boolean(message.durable) }, {
        client_message_id: message.turn_id,
      });
      break;
    case "transcript_finalized":
      if (state.provisional.turnId === message.turn_id) clearProvisional();
      logEvent("transcript_finalized", { durable: Boolean(message.durable) }, {
        client_message_id: message.turn_id,
      });
      break;
    case "error":
      logEvent("server_error", {
        code: message.code,
        message: message.message,
      });
      break;
    default:
      logEvent("unknown_server_message", { type: String(message.type) });
  }
}

function wsUrl() {
  const protocol = window.location.protocol === "https:" ? "wss" : "ws";
  return `${protocol}://${window.location.host}/ws`;
}

function scheduleReconnect() {
  clearTimeout(state.reconnectTimer);
  state.reconnectTimer = window.setTimeout(() => {
    if (!state.manualDisconnect) connect();
  }, 1000);
}

function connect() {
  if (
    state.ws &&
    (state.ws.readyState === WebSocket.OPEN ||
      state.ws.readyState === WebSocket.CONNECTING)
  ) {
    return;
  }
  clearTimeout(state.reconnectTimer);
  state.manualDisconnect = false;
  state.reconnectStartedAt = performance.now();
  setConnection("reconnecting");
  logEvent("reconnect_attempt", { pending_outbox: pendingOutboxCount() });

  let socket;
  try {
    socket = new WebSocket(wsUrl());
  } catch (error) {
    logEvent("ws_connect_error", { message: String(error) });
    scheduleReconnect();
    return;
  }
  state.ws = socket;

  socket.addEventListener("open", () => {
    if (state.ws !== socket) return;
    logEvent("ws_open");
    setConnection("connected");
    send({
      type: "hello",
      session_id: sessionId,
      is_reconnect: state.connectedOnce,
    });
    state.connectedOnce = true;
  });

  socket.addEventListener("message", (event) => {
    if (state.ws !== socket) return;
    let message;
    try {
      message = JSON.parse(event.data);
    } catch (error) {
      logEvent("invalid_server_json", { message: String(error) });
      return;
    }
    try {
      handleMessage(message);
    } catch (error) {
      logEvent("client_handler_error", { message: String(error) });
    }
  });

  socket.addEventListener("close", (event) => {
    if (state.ws !== socket) return;
    state.ws = null;
    logEvent("ws_closed", {
      code: event.code,
      manual: state.manualDisconnect,
    });
    if (state.manualDisconnect) {
      setConnection("disconnected");
    } else {
      setConnection("reconnecting");
      scheduleReconnect();
    }
  });

  socket.addEventListener("error", () => {
    if (state.ws === socket) logEvent("ws_error");
  });
}

function sendTypedMessage() {
  const text = els.messageInput.value;
  if (!text.trim()) {
    logEvent("submit_ignored_empty");
    els.messageInput.focus();
    return;
  }
  const messageId = uuid();
  const delayMs = clampDelay(els.delayInput.value);
  const localStatus = isSocketOpen() ? "submitted" : "queued";

  ensureTurn(messageId, {
    user_text: text,
    origin: "typed",
    status: localStatus,
    created_at: nowIso(),
  });
  state.turns.get(messageId).user_text = text;
  state.turns.get(messageId).status = localStatus;
  enqueueOutbox({
    kind: "submit",
    client_message_id: messageId,
    text,
    delay_ms: delayMs,
    created_at: nowIso(),
  });

  if (
    isSocketOpen() &&
    send({
      type: "submit_message",
      session_id: sessionId,
      message_id: messageId,
      text,
      delay_ms: delayMs,
    })
  ) {
    logEvent("message_submitted", { delay_ms: delayMs }, {
      client_message_id: messageId,
    });
  } else {
    logEvent("message_queued_offline", { delay_ms: delayMs }, {
      client_message_id: messageId,
    });
    els.recoveryStatus.textContent =
      `${pendingOutboxCount()} unaccepted outgoing message(s) queued; ` +
      "they retry with the same IDs after reconnect.";
  }

  els.messageInput.value = "";
  renderConversation();
}

function retryOutbox() {
  if (!isSocketOpen() || state.outbox.length === 0) return;
  for (const item of [...state.outbox]) {
    const type =
      item.kind === "finalize" ? "finalize_transcript" : "submit_message";
    const payload = {
      type,
      session_id: sessionId,
      text: item.text,
      delay_ms: item.delay_ms,
    };
    if (item.kind === "finalize") {
      payload.turn_id = item.client_message_id;
    } else {
      payload.message_id = item.client_message_id;
    }
    if (send(payload)) {
      logEvent("outbox_retry_sent", { kind: item.kind }, {
        client_message_id: item.client_message_id,
      });
    }
  }
}

function sendProvisional() {
  const text = els.transcriptInput.value;
  if (!text.trim()) {
    logEvent("provisional_ignored_empty");
    return;
  }
  const turnId = state.provisional.turnId || uuid();
  state.provisional = { turnId, text };
  renderProvisional();
  els.transcriptState.textContent =
    `Provisional turn ${shortId(turnId)} is UI-only until finalized.`;

  if (
    isSocketOpen() &&
    send({
      type: "transcript_provisional",
      session_id: sessionId,
      turn_id: turnId,
      text,
    })
  ) {
    logEvent("provisional_sent_ui_only", { durable: false }, {
      client_message_id: turnId,
    });
  } else {
    logEvent("provisional_ui_only_offline", { durable: false }, {
      client_message_id: turnId,
    });
  }
}

function finalizeTranscript() {
  const text = els.transcriptInput.value;
  if (!text.trim()) {
    logEvent("finalize_ignored_empty");
    return;
  }
  const turnId = state.provisional.turnId || uuid();
  const delayMs = clampDelay(els.delayInput.value);
  const localStatus = isSocketOpen() ? "submitted" : "queued";

  ensureTurn(turnId, {
    user_text: text,
    origin: "transcript",
    status: localStatus,
    created_at: nowIso(),
  });
  state.turns.get(turnId).user_text = text;
  state.turns.get(turnId).origin = "transcript";
  state.turns.get(turnId).status = localStatus;
  enqueueOutbox({
    kind: "finalize",
    client_message_id: turnId,
    text,
    delay_ms: delayMs,
    created_at: nowIso(),
  });

  const payload = {
    type: "finalize_transcript",
    session_id: sessionId,
    turn_id: turnId,
    text,
    delay_ms: delayMs,
  };
  if (isSocketOpen() && send(payload)) {
    logEvent("transcript_finalize_submitted", { delay_ms: delayMs }, {
      client_message_id: turnId,
    });
  } else {
    logEvent("transcript_finalize_queued_offline", { delay_ms: delayMs }, {
      client_message_id: turnId,
    });
  }

  state.lastFinalize = { turn_id: turnId, text };
  els.repeatFinalizeBtn.disabled = !state.lastFinalize;
  clearProvisional();
  els.transcriptInput.value = "";
  els.transcriptState.textContent =
    `Finalization ${shortId(turnId)} submitted. Repeat uses the same turn ID.`;
  renderConversation();
}

function repeatFinalize() {
  if (!state.lastFinalize) return;
  const delayMs = clampDelay(els.delayInput.value);
  const payload = {
    type: "finalize_transcript",
    session_id: sessionId,
    turn_id: state.lastFinalize.turn_id,
    text: state.lastFinalize.text,
    delay_ms: delayMs,
  };
  if (isSocketOpen() && send(payload)) {
    logEvent("repeat_finalize_sent", {}, {
      client_message_id: state.lastFinalize.turn_id,
    });
  } else {
    enqueueOutbox({
      kind: "finalize",
      client_message_id: state.lastFinalize.turn_id,
      text: state.lastFinalize.text,
      delay_ms: delayMs,
      created_at: nowIso(),
    });
    logEvent("repeat_finalize_queued_offline", {}, {
      client_message_id: state.lastFinalize.turn_id,
    });
  }
  els.transcriptState.textContent =
    `Repeated finalization for ${shortId(state.lastFinalize.turn_id)}. ` +
    "The server must not add a second durable record.";
}

function manualDisconnect() {
  state.manualDisconnect = true;
  clearTimeout(state.reconnectTimer);
  logEvent("manual_disconnect");
  if (state.ws) {
    state.ws.close(1000, "manual disconnect");
  } else {
    setConnection("disconnected");
  }
}

function manualReconnect() {
  state.manualDisconnect = false;
  clearTimeout(state.reconnectTimer);
  logEvent("manual_reconnect");
  connect();
}

function bindEvents() {
  els.composer.addEventListener("submit", (event) => {
    event.preventDefault();
    sendTypedMessage();
  });
  els.disconnectBtn.addEventListener("click", manualDisconnect);
  els.reconnectBtn.addEventListener("click", manualReconnect);
  els.dropAck.addEventListener("change", () => {
    state.dropNextAck = els.dropAck.checked;
  });
  els.provisionalBtn.addEventListener("click", sendProvisional);
  els.finalizeBtn.addEventListener("click", finalizeTranscript);
  els.repeatFinalizeBtn.addEventListener("click", repeatFinalize);
  els.clearLogBtn.addEventListener("click", () => {
    state.eventLog = [];
    renderEvents();
  });
}

function init() {
  els.sessionId.textContent = sessionId;
  els.sessionId.title = sessionId;
  bindEvents();
  renderConversation();
  renderEvents();
  logEvent("page_loaded", {
    pending_outbox: pendingOutboxCount(),
  });
  connect();
}

init();
