"""FastAPI application: session protocol, durable turns, delivery, and ACKs.

The WebSocket handler only validates, persists, schedules work, and handles
protocol messages. Simulated processing runs in independent asyncio tasks that
are not owned by the socket. Responses are written to SQLite before any send
attempt. Delivery is at-least-once and only an explicit client ACK marks a
response acknowledged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .db import Database, utc_now

logger = logging.getLogger("kca")

ROOT_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT_DIR / "static"
DEFAULT_DB_PATH = ROOT_DIR / "data" / "kca.db"

ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
TEXT_MAX_LEN = 1000
DELAY_MAX_MS = 10_000
MAX_FRAME_BYTES = 32_768
MAX_CONCURRENT_WORK = 4
RETRY_INTERVAL_SECONDS = 1.0


class ProtocolError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def require_session_id(value: Any) -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ProtocolError(
            "invalid_session_id",
            "session_id must be 8-64 characters of A-Z, a-z, 0-9, _ or -",
        )
    return value


def require_id(value: Any, name: str) -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ProtocolError(
            "invalid_id",
            f"{name} must be 8-64 characters of A-Z, a-z, 0-9, _ or -",
        )
    return value


def require_text(value: Any) -> str:
    if not isinstance(value, str):
        raise ProtocolError("invalid_text", "text must be a string")
    if not value.strip():
        raise ProtocolError("invalid_text", "text must not be empty")
    if len(value) > TEXT_MAX_LEN:
        raise ProtocolError(
            "invalid_text", f"text must be at most {TEXT_MAX_LEN} characters"
        )
    return value


def optional_delay(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProtocolError("invalid_delay", "delay_ms must be an integer")
    if value < 0 or value > DELAY_MAX_MS:
        raise ProtocolError(
            "invalid_delay", f"delay_ms must be between 0 and {DELAY_MAX_MS}"
        )
    return value


@dataclass(eq=False)
class ClientConnection:
    connection_id: str
    session_id: str
    websocket: WebSocket
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class ConnectionManager:
    def __init__(self) -> None:
        self._by_session: dict[str, set[ClientConnection]] = {}

    def register(self, connection: ClientConnection) -> None:
        self._by_session.setdefault(connection.session_id, set()).add(connection)

    def unregister(self, connection: ClientConnection) -> None:
        connections = self._by_session.get(connection.session_id)
        if not connections:
            return
        connections.discard(connection)
        if not connections:
            self._by_session.pop(connection.session_id, None)

    def has_connections(self, session_id: str) -> bool:
        return bool(self._by_session.get(session_id))

    def sessions(self) -> list[str]:
        return list(self._by_session.keys())

    async def send_to(
        self, connection: ClientConnection, payload: dict[str, Any]
    ) -> bool:
        try:
            async with connection.send_lock:
                await connection.websocket.send_json(payload)
            return True
        except Exception:
            self.unregister(connection)
            return False

    async def broadcast(self, session_id: str, payload: dict[str, Any]) -> int:
        sent = 0
        for connection in list(self._by_session.get(session_id, ())):
            if await self.send_to(connection, payload):
                sent += 1
        return sent


async def receive_payload(websocket: WebSocket) -> dict[str, Any]:
    message = await websocket.receive()
    if message["type"] == "websocket.disconnect":
        raise WebSocketDisconnect(message.get("code", 1000))
    raw = message.get("text")
    if raw is None:
        raise ProtocolError("binary_not_supported", "send JSON text frames only")
    if len(raw.encode("utf-8")) > MAX_FRAME_BYTES:
        raise ProtocolError("frame_too_large", "frame exceeds 32 KiB")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ProtocolError("invalid_json", "frame must be valid JSON") from exc
    if not isinstance(payload, dict):
        raise ProtocolError("invalid_payload", "frame must be a JSON object")
    return payload


def error_payload(error: ProtocolError) -> dict[str, Any]:
    return {"type": "error", "code": error.code, "message": error.message}


def pending_response_record(turn: dict[str, Any]) -> dict[str, Any]:
    response = turn["response"]
    return {
        "response_id": response["response_id"],
        "client_message_id": turn["client_message_id"],
        "text": response["text"],
        "created_at": response["created_at"],
        "delivery_attempts": response["delivery_attempts"],
    }


def build_session_state(db: Database, session_id: str) -> dict[str, Any]:
    turns = db.list_turns(session_id)
    pending = [
        pending_response_record(turn)
        for turn in turns
        if turn["response"] and not turn["response"]["acknowledged"]
    ]
    return {
        "type": "session_state",
        "session_id": session_id,
        "turns": turns,
        "pending_responses": pending,
        "pending_response_ids": [item["response_id"] for item in pending],
        "events": db.list_events(session_id, limit=250),
        "restored_at": utc_now(),
    }


def synthetic_response_text(user_text: str, client_message_id: str) -> str:
    excerpt = " ".join(user_text.split())[:120]
    return (
        f"Synthetic reply for request {client_message_id[:8]}: "
        f"you said \u201c{excerpt}\u201d."
    )


async def deliver_response(
    app: FastAPI,
    session_id: str,
    client_message_id: str,
    trigger: str,
) -> None:
    """Attempt delivery of one persisted, unacknowledged response."""
    manager: ConnectionManager = app.state.manager
    db: Database = app.state.db
    if not manager.has_connections(session_id):
        return

    turn = db.get_turn(session_id, client_message_id)
    if not turn or not turn["response"] or turn["response"]["acknowledged"]:
        return

    attempt = db.record_delivery_attempt(session_id, client_message_id, trigger)
    if attempt is None:
        return

    payload = {
        "type": "response",
        "session_id": session_id,
        "client_message_id": client_message_id,
        "response_id": turn["response"]["response_id"],
        "text": turn["response"]["text"],
        "response_created_at": turn["response"]["created_at"],
        "delivery_attempt": attempt,
        "delivery_trigger": trigger,
    }
    sent = await manager.broadcast(session_id, payload)
    db.log_event(
        session_id,
        "delivery_sent",
        client_message_id=client_message_id,
        response_id=turn["response"]["response_id"],
        detail={"attempt": attempt, "sent_to": sent, "trigger": trigger},
    )


async def process_turn(
    app: FastAPI,
    session_id: str,
    client_message_id: str,
    processing_delay_ms: int,
) -> None:
    """Independent work: does not depend on the originating connection."""
    db: Database = app.state.db
    manager: ConnectionManager = app.state.manager
    try:
        async with app.state.work_semaphore:
            turn = db.mark_processing(session_id, client_message_id)
            if turn is None:
                return
            await manager.broadcast(
                session_id,
                {
                    "type": "request_status",
                    "session_id": session_id,
                    "client_message_id": client_message_id,
                    "status": turn["status"],
                },
            )

            if processing_delay_ms:
                await asyncio.sleep(processing_delay_ms / 1000.0)

            response_id = str(uuid.uuid4())
            response_text = synthetic_response_text(
                turn["user_text"], client_message_id
            )
            persisted = db.persist_response(
                session_id, client_message_id, response_id, response_text
            )
            if persisted is None:
                return

            await manager.broadcast(
                session_id,
                {
                    "type": "request_status",
                    "session_id": session_id,
                    "client_message_id": client_message_id,
                    "status": "response_ready",
                },
            )
            await deliver_response(
                app, session_id, client_message_id, "completion"
            )
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # keep one bad turn from killing the loop
        logger.exception("processing failed for %s", client_message_id)
        try:
            failed = db.mark_failed(session_id, client_message_id, str(exc))
        except Exception:
            logger.exception("could not persist failure state")
            failed = None
        if failed is not None:
            await manager.broadcast(
                session_id,
                {
                    "type": "request_status",
                    "session_id": session_id,
                    "client_message_id": client_message_id,
                    "status": failed["status"],
                },
            )


def schedule_processing(
    app: FastAPI,
    session_id: str,
    client_message_id: str,
    processing_delay_ms: int,
) -> None:
    task = asyncio.create_task(
        process_turn(app, session_id, client_message_id, processing_delay_ms),
        name=f"process-{client_message_id}",
    )
    app.state.processing_tasks.add(task)

    def _done(completed: asyncio.Task[Any]) -> None:
        app.state.processing_tasks.discard(completed)
        if completed.cancelled():
            return
        exc = completed.exception()
        if exc is not None:
            logger.error("background task failed: %r", exc)

    task.add_done_callback(_done)


async def retry_pending_loop(app: FastAPI) -> None:
    """Retry unacknowledged responses only while a session has a connection."""
    db: Database = app.state.db
    manager: ConnectionManager = app.state.manager
    while True:
        await asyncio.sleep(RETRY_INTERVAL_SECONDS)
        try:
            for session_id in manager.sessions():
                for turn in db.get_pending_turns(session_id):
                    await deliver_response(
                        app,
                        session_id,
                        turn["client_message_id"],
                        "retry",
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("pending-response retry pass failed")


async def handle_client_message(
    app: FastAPI,
    session_id: str,
    connection: ClientConnection,
    payload: dict[str, Any],
) -> None:
    db: Database = app.state.db
    manager: ConnectionManager = app.state.manager
    message_type = payload.get("type")
    supplied_session = payload.get("session_id")
    if supplied_session is not None and supplied_session != session_id:
        raise ProtocolError(
            "session_mismatch", "payload session_id does not match connection"
        )

    if message_type == "submit_message":
        client_message_id = require_id(payload.get("message_id"), "message_id")
        text = require_text(payload.get("text"))
        delay_ms = optional_delay(payload.get("delay_ms"))
        turn, created = db.insert_turn(
            session_id, client_message_id, text, "typed", delay_ms
        )
        await manager.broadcast(
            session_id,
            {
                "type": "message_accepted",
                "session_id": session_id,
                "turn": turn,
                "duplicate": not created,
            },
        )
        if created:
            schedule_processing(app, session_id, client_message_id, delay_ms)
        elif turn["response"] and not turn["response"]["acknowledged"]:
            await deliver_response(
                app, session_id, client_message_id, "duplicate_submit"
            )
        return

    if message_type == "finalize_transcript":
        turn_id = require_id(payload.get("turn_id"), "turn_id")
        text = require_text(payload.get("text"))
        delay_ms = optional_delay(payload.get("delay_ms"))
        turn, created = db.insert_turn(
            session_id, turn_id, text, "transcript", delay_ms
        )
        await manager.broadcast(
            session_id,
            {
                "type": "message_accepted",
                "session_id": session_id,
                "turn": turn,
                "duplicate": not created,
            },
        )
        if created:
            schedule_processing(app, session_id, turn_id, delay_ms)
            await manager.broadcast(
                session_id,
                {
                    "type": "transcript_finalized",
                    "session_id": session_id,
                    "turn_id": turn_id,
                    "durable": True,
                },
            )
        elif turn["response"] and not turn["response"]["acknowledged"]:
            await deliver_response(app, session_id, turn_id, "duplicate_submit")
        return

    if message_type == "transcript_provisional":
        turn_id = require_id(payload.get("turn_id"), "turn_id")
        text = require_text(payload.get("text"))
        # Deliberately do not store text or create a turn. Only the fact that a
        # provisional update was seen is logged; content remains UI-only.
        db.log_event(
            session_id,
            "transcript_provisional_seen",
            client_message_id=turn_id,
            detail={"durable": False, "text_len": len(text)},
        )
        await manager.send_to(
            connection,
            {
                "type": "provisional_recorded",
                "session_id": session_id,
                "turn_id": turn_id,
                "durable": False,
            },
        )
        return

    if message_type == "ack":
        response_id = require_id(payload.get("response_id"), "response_id")
        db.log_event(session_id, "ack_received", response_id=response_id)
        outcome, turn = db.acknowledge_response(session_id, response_id)
        if outcome == "unknown":
            await manager.send_to(
                connection,
                {
                    "type": "ack_rejected",
                    "session_id": session_id,
                    "response_id": response_id,
                    "reason": "no matching response in this session",
                },
            )
            return
        await manager.broadcast(
            session_id,
            {
                "type": "ack_confirmed",
                "session_id": session_id,
                "response_id": response_id,
                "client_message_id": turn["client_message_id"] if turn else None,
                "already_acknowledged": outcome == "already",
                "turn": turn,
            },
        )
        return

    raise ProtocolError(
        "unknown_type", f"unsupported message type: {message_type!r}"
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.work_semaphore = asyncio.Semaphore(MAX_CONCURRENT_WORK)
    app.state.processing_tasks = set()
    app.state.retry_task = asyncio.create_task(
        retry_pending_loop(app), name="pending-response-retry"
    )
    try:
        yield
    finally:
        app.state.retry_task.cancel()
        await asyncio.gather(app.state.retry_task, return_exceptions=True)
        tasks = list(app.state.processing_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def create_app(db_path: str | Path | None = None) -> FastAPI:
    resolved_db_path = db_path or os.environ.get("KCA_DB_PATH") or DEFAULT_DB_PATH
    db = Database(resolved_db_path)
    manager = ConnectionManager()

    app = FastAPI(
        title="Keep the Conversation Alive",
        version="0.1.0",
        lifespan=lifespan,
    )
    app.state.db = db
    app.state.manager = manager

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "time": utc_now(),
            "retry_interval_seconds": RETRY_INTERVAL_SECONDS,
            "max_concurrent_work": MAX_CONCURRENT_WORK,
        }

    def validated_session(session_id: str) -> str:
        try:
            return require_session_id(session_id)
        except ProtocolError as error:
            raise HTTPException(status_code=400, detail=error.message) from error

    @app.get("/api/sessions/{session_id}/state")
    async def session_state(session_id: str) -> dict[str, Any]:
        session_id = validated_session(session_id)
        turns = db.list_turns(session_id)
        pending = [
            pending_response_record(turn)
            for turn in turns
            if turn["response"] and not turn["response"]["acknowledged"]
        ]
        return {
            "session_id": session_id,
            "server_time": utc_now(),
            "turns": turns,
            "pending_responses": pending,
            "pending_response_ids": [item["response_id"] for item in pending],
            "events": db.list_events(session_id, limit=300),
        }

    @app.get("/api/sessions/{session_id}/events")
    async def session_events(
        session_id: str, limit: int = 250
    ) -> dict[str, Any]:
        session_id = validated_session(session_id)
        bounded_limit = max(1, min(limit, 1000))
        return {
            "session_id": session_id,
            "events": db.list_events(session_id, limit=bounded_limit),
        }

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        await websocket.accept()
        connection: ClientConnection | None = None
        session_id: str | None = None
        registered = False
        try:
            first = await asyncio.wait_for(receive_payload(websocket), timeout=15)
            if first.get("type") != "hello":
                raise ProtocolError(
                    "hello_required", "the first frame must be a hello message"
                )
            session_id = require_session_id(first.get("session_id"))
            prior_connection = db.has_prior_connection(session_id)
            connection = ClientConnection(
                connection_id=uuid.uuid4().hex,
                session_id=session_id,
                websocket=websocket,
            )

            db.log_event(
                session_id,
                "client_reconnected" if prior_connection else "client_connected",
                detail={
                    "connection_id": connection.connection_id,
                    "prior_connection": prior_connection,
                },
            )
            state = build_session_state(db, session_id)
            # Send the snapshot before registering for broadcasts so a retry
            # loop cannot put an individual response ahead of restored state.
            sent = await manager.send_to(connection, state)
            if not sent:
                raise WebSocketDisconnect(1006)
            manager.register(connection)
            registered = True
            db.log_event(
                session_id,
                "session_restored",
                detail={
                    "connection_id": connection.connection_id,
                    "turn_count": len(state["turns"]),
                    "pending_count": len(state["pending_responses"]),
                },
            )

            for turn in state["turns"]:
                if turn["response"] and not turn["response"]["acknowledged"]:
                    await deliver_response(
                        app,
                        session_id,
                        turn["client_message_id"],
                        "reconnect",
                    )

            while True:
                try:
                    payload = await receive_payload(websocket)
                    await handle_client_message(
                        app, session_id, connection, payload
                    )
                except ProtocolError as error:
                    await manager.send_to(connection, error_payload(error))
        except asyncio.TimeoutError:
            try:
                await websocket.close(code=1008, reason="hello timeout")
            except Exception:
                pass
        except ProtocolError as error:
            if connection is not None:
                await manager.send_to(connection, error_payload(error))
            try:
                await websocket.close(code=1008, reason=error.code)
            except Exception:
                pass
        except WebSocketDisconnect:
            pass
        except Exception:
            logger.exception("websocket handler failed")
        finally:
            if connection is not None:
                manager.unregister(connection)
                if session_id is not None:
                    db.log_event(
                        session_id,
                        "client_disconnected",
                        detail={
                            "connection_id": connection.connection_id,
                            "other_connections_remain": manager.has_connections(
                                session_id
                            ),
                            "was_registered": registered,
                        },
                    )

    return app


app = create_app()
