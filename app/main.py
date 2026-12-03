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

import httpx
from fastapi import FastAPI, File, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles

from .admission import AdmissionController, AdmissionError
from .ai import build_chat_messages, create_llm
from .config import Settings
from .db import Database, utc_now
from .speech import SpeechError, SpeechService, validate_upload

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
MAX_CACHED_AUDIO = 64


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
    ip: str
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    admitted: bool = False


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

    def count_session(self, session_id: str) -> int:
        return len(self._by_session.get(session_id, ()))

    def count_ip(self, ip: str) -> int:
        return sum(
            1
            for connections in self._by_session.values()
            for connection in connections
            if connection.ip == ip
        )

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


def admission_payload(error: AdmissionError) -> dict[str, Any]:
    return {
        "type": "error",
        "code": error.code,
        "message": error.message,
        "retry_after_seconds": round(error.retry_after, 2),
    }


def http_429(error: AdmissionError) -> HTTPException:
    headers = {"Retry-After": str(max(1, int(error.retry_after + 0.999)))} if error.retry_after else None
    return HTTPException(status_code=429, detail=error.message, headers=headers)


def request_ip(request: Request, admission: AdmissionController) -> str:
    peer = request.client.host if request.client else None
    return admission.client_ip(peer, request.headers)


def pending_response_record(turn: dict[str, Any]) -> dict[str, Any]:
    response = turn["response"]
    return {
        "response_id": response["response_id"],
        "client_message_id": turn["client_message_id"],
        "text": response["text"],
        "created_at": response["created_at"],
        "delivery_attempts": response["delivery_attempts"],
        "audio_status": response.get("audio_status", "none"),
        "audio_url": response.get("audio_url"),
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
    # Do not let the periodic retry loop deliver a response while its audio
    # state is still being prepared: text first, then audio state, then delivery.
    if turn["response"]["response_id"] in app.state.audio_pending:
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
        "audio_status": turn["response"].get("audio_status", "none"),
        "audio_url": turn["response"].get("audio_url"),
    }
    sent = await manager.broadcast(session_id, payload)
    db.log_event(
        session_id,
        "delivery_sent",
        client_message_id=client_message_id,
        response_id=turn["response"]["response_id"],
        detail={"attempt": attempt, "sent_to": sent, "trigger": trigger},
    )


def make_llm_event_sink(
    db: Database, session_id: str, client_message_id: str
):
    """Provider diagnostics only: never includes keys or conversation text."""

    def emit(event_type: str, detail: dict) -> None:
        db.log_event(
            session_id,
            event_type,
            client_message_id=client_message_id,
            detail=detail,
        )

    return emit


async def prepare_audio(
    app: FastAPI,
    session_id: str,
    response_id: str,
    response_text: str,
) -> dict | None:
    """Generate optional speech after the text is durable; never replaces it."""
    db: Database = app.state.db
    settings: Settings = app.state.settings
    speech: SpeechService = app.state.speech
    app.state.audio_pending.add(response_id)
    try:
        if not settings.tts_enabled:
            status, content_type, error = "disabled", None, None
        elif not speech.tts_available:
            status, content_type, error = "unavailable", None, "tts_unavailable"
        else:
            try:
                audio = await speech.synthesize(response_text, response_id)
                cache = app.state.audio_cache
                cache.pop(response_id, None)
                cache[response_id] = audio
                while len(cache) > MAX_CACHED_AUDIO:
                    cache.pop(next(iter(cache)))
                status, content_type, error = "ready", audio.content_type, None
            except SpeechError as exc:
                suffix = f":http{exc.status}" if exc.status else ""
                status, content_type, error = "failed", None, f"{exc.code}{suffix}"
            except Exception as exc:  # text response must survive audio failure
                logger.exception("TTS failed for %s", response_id)
                status, content_type, error = "failed", None, type(exc).__name__

        return db.set_audio_state(
            session_id,
            response_id,
            status,
            content_type=content_type,
            error=error,
        )
    finally:
        app.state.audio_pending.discard(response_id)


async def process_turn(
    app: FastAPI,
    session_id: str,
    client_message_id: str,
    processing_delay_ms: int,
) -> None:
    """Independent work: does not depend on the originating connection."""
    db: Database = app.state.db
    manager: ConnectionManager = app.state.manager
    settings: Settings = app.state.settings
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

            prior_turns = [
                item
                for item in db.list_turns(session_id)
                if item["client_message_id"] != client_message_id
            ]
            messages = build_chat_messages(
                prior_turns, turn["user_text"], settings.llm_context_turns
            )
            result = await app.state.llm.generate(
                messages,
                on_event=make_llm_event_sink(db, session_id, client_message_id),
                user_text=turn["user_text"],
                client_message_id=client_message_id,
            )
            if result.failed:
                failed = db.mark_failed(
                    session_id, client_message_id, result.error_category or "unavailable"
                )
                await manager.broadcast(
                    session_id,
                    {
                        "type": "request_status",
                        "session_id": session_id,
                        "client_message_id": client_message_id,
                        "status": "failed",
                        "message": result.text,
                        "failure_category": result.error_category,
                    },
                )
                return
            db.log_event(
                session_id,
                "llm_completed",
                client_message_id=client_message_id,
                detail={
                    "provider": result.provider,
                    "model": result.model,
                    "streamed": result.streamed,
                },
            )

            response_id = str(uuid.uuid4())
            persisted = db.persist_response(
                session_id, client_message_id, response_id, result.text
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
            await prepare_audio(
                app, session_id, response_id, result.text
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
                    "message": "I couldn't finish that reply. Please try again.",
                    "failure_category": "processing_error",
                },
            )
    finally:
        # Reservations are released on success, failure, cancellation and error.
        app.state.admission.release_turn(session_id)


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
    admission: AdmissionController = app.state.admission
    ip = connection.ip
    message_type = payload.get("type")
    supplied_session = payload.get("session_id")
    if supplied_session is not None and supplied_session != session_id:
        raise ProtocolError(
            "session_mismatch", "payload session_id does not match connection"
        )

    if message_type in {"submit_message", "finalize_transcript"}:
        id_field = "message_id" if message_type == "submit_message" else "turn_id"
        turn_id = require_id(payload.get(id_field), id_field)
        text = require_text(payload.get("text"))
        delay_ms = optional_delay(payload.get("delay_ms"))
        origin = "typed" if message_type == "submit_message" else "transcript"

        # Duplicate IDs never consume a new quota or a second reservation.
        token = None
        if db.get_turn(session_id, turn_id) is None:
            try:
                token = admission.admit_message(session_id, ip)
            except AdmissionError as error:
                db.log_event(
                    session_id,
                    "request_admission_rejected",
                    client_message_id=turn_id,
                    detail={
                        "code": error.code,
                        "retry_after_seconds": round(error.retry_after, 2),
                        "kind": message_type,
                    },
                )
                raise
        try:
            turn, created = db.insert_turn(
                session_id, turn_id, text, origin, delay_ms
            )
        except Exception:
            if token is not None:
                admission.refund(token)
            raise
        if not created and token is not None:
            # Insertion race: another connection accepted the same ID first.
            admission.refund(token)
            token = None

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
            if message_type == "finalize_transcript":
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
        try:
            admission.admit_provisional(session_id, ip)
        except AdmissionError as error:
            db.log_event(
                session_id,
                "request_admission_rejected",
                client_message_id=turn_id,
                detail={"code": error.code, "kind": "provisional"},
            )
            raise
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
        await app.state.http_client.aclose()


def create_app(
    db_path: str | Path | None = None,
    *,
    settings: Settings | None = None,
    llm: object | None = None,
    speech: object | None = None,
) -> FastAPI:
    resolved_db_path = db_path or os.environ.get("KCA_DB_PATH") or DEFAULT_DB_PATH
    db = Database(resolved_db_path)
    manager = ConnectionManager()
    resolved_settings = settings or Settings.from_env()
    http_client = httpx.AsyncClient(timeout=resolved_settings.tts_timeout_seconds)
    resolved_llm = llm if llm is not None else create_llm(
        resolved_settings, http_client=http_client
    )
    resolved_speech = speech if speech is not None else SpeechService(
        resolved_settings, http_client=http_client
    )

    app = FastAPI(
        title="Keep the Conversation Alive",
        version="0.2.0",
        lifespan=lifespan,
    )
    app.state.db = db
    app.state.manager = manager
    app.state.settings = resolved_settings
    app.state.http_client = http_client
    app.state.llm = resolved_llm
    app.state.speech = resolved_speech
    app.state.audio_cache = {}
    app.state.audio_pending = set()
    app.state.admission = AdmissionController(resolved_settings)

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
            "llm_mode": "real" if (
                app.state.settings.gemini_api_key or app.state.settings.groq_api_key
            ) else "synthetic",
            "stt_available": app.state.speech.stt_available,
            "tts_available": app.state.speech.tts_available,
            "pending_work": app.state.admission.pending_global,
        }

    @app.get("/api/voice/config")
    async def voice_config() -> dict[str, Any]:
        """Public capability flags. Never returns API keys."""
        return app.state.settings.public_dict()

    @app.post("/api/speech/transcribe")
    async def transcribe_audio(
        request: Request, audio: UploadFile = File(...), session_id: str = ""
    ) -> dict[str, Any]:
        try:
            session_id = require_session_id(session_id)
        except ProtocolError as error:
            raise HTTPException(status_code=400, detail=error.message) from error
        admission: AdmissionController = app.state.admission
        try:
            admission.admit_stt(session_id, request_ip(request, admission))
        except AdmissionError as error:
            db.log_event(
                session_id,
                "request_admission_rejected",
                detail={"code": error.code, "kind": "stt", "retry_after_seconds": round(error.retry_after, 2)},
            )
            raise http_429(error) from error
        settings: Settings = app.state.settings
        speech: SpeechService = app.state.speech
        data = await audio.read(settings.max_audio_bytes + 1)
        try:
            validate_upload(data, audio.content_type or "", settings.max_audio_bytes)
        except SpeechError as exc:
            db.log_event(
                session_id,
                "stt_failed",
                detail={"error_code": exc.code, "size": len(data)},
            )
            return {
                "status": "error",
                "text": "",
                "method": "none",
                "error": exc.message,
                "error_code": exc.code,
            }
        db.log_event(
            session_id,
            "stt_requested",
            detail={
                "content_type": (audio.content_type or "")[:80],
                "size": len(data),
                "method": "groq_whisper" if speech.stt_available else "browser",
            },
        )
        result = await speech.transcribe(
            data, audio.content_type or "", audio.filename or "recording.webm"
        )
        db.log_event(
            session_id,
            "stt_succeeded" if result.status == "ok" else "stt_failed",
            detail={
                "method": result.method,
                "text_len": len(result.text),
                "error_code": result.error_code,
            },
        )
        return {
            "status": result.status,
            "text": result.text,
            "method": result.method,
            "error": result.error,
            "error_code": result.error_code,
        }

    @app.get("/api/audio/{response_id}")
    async def get_audio(
        request: Request, response_id: str, session_id: str = ""
    ) -> Response:
        try:
            session_id = require_session_id(session_id)
            require_id(response_id, "response_id")
        except ProtocolError as error:
            raise HTTPException(status_code=400, detail=error.message) from error
        admission: AdmissionController = app.state.admission
        try:
            admission.admit_tts(session_id, request_ip(request, admission))
        except AdmissionError as error:
            db.log_event(
                session_id,
                "request_admission_rejected",
                response_id=response_id,
                detail={"code": error.code, "kind": "tts", "retry_after_seconds": round(error.retry_after, 2)},
            )
            raise http_429(error) from error
        turn = db.get_turn_by_response(session_id, response_id)
        if turn is None or not turn["response"]:
            raise HTTPException(status_code=404, detail="Response not found.")
        audio = app.state.audio_cache.get(response_id)
        if audio is None:
            speech: SpeechService = app.state.speech
            if not speech.tts_available:
                raise HTTPException(
                    status_code=503,
                    detail="Speech output is not available; the text reply is still here.",
                )
            try:
                audio = await speech.synthesize(turn["response"]["text"], response_id)
            except SpeechError as exc:
                raise HTTPException(status_code=503, detail=exc.message) from exc
            app.state.audio_cache[response_id] = audio
            db.log_event(
                session_id,
                "audio_state_changed",
                client_message_id=turn["client_message_id"],
                response_id=response_id,
                detail={"status": "ready_on_demand"},
            )
        return Response(
            content=audio.content,
            media_type=audio.content_type,
            headers={"Cache-Control": "private, max-age=3600"},
        )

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
        admission: AdmissionController = app.state.admission
        ip = admission.client_ip(
            websocket.client.host if websocket.client else None, websocket.headers
        )
        try:
            admission.allow_handshake(ip)
        except AdmissionError:
            await websocket.close(code=1008, reason="rate_limited")
            return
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
            try:
                admission.allow_connection(
                    session_id,
                    ip,
                    manager.count_ip(ip),
                    manager.count_session(session_id),
                )
            except AdmissionError as error:
                await websocket.send_json(admission_payload(error))
                await websocket.close(code=1008, reason=error.code)
                return
            prior_connection = db.has_prior_connection(session_id)
            connection = ClientConnection(
                connection_id=uuid.uuid4().hex,
                session_id=session_id,
                websocket=websocket,
                ip=ip,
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
            connection.admitted = True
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
                except AdmissionError as error:
                    await manager.send_to(connection, admission_payload(error))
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
