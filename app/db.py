"""SQLite persistence for sessions, turns, and the observable event log.

Every operation uses a short-lived connection and a short transaction. No
transaction is held while simulated work runs or while a response is sent over
the WebSocket.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


SCHEMA = """
CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    client_message_id TEXT NOT NULL,
    user_text TEXT NOT NULL,
    origin TEXT NOT NULL CHECK (origin IN ('typed', 'transcript')),
    status TEXT NOT NULL,
    response_id TEXT,
    response_text TEXT,
    response_created_at TEXT,
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    last_delivery_attempt_at TEXT,
    acknowledged_at TEXT,
    audio_status TEXT NOT NULL DEFAULT 'none',
    audio_error TEXT,
    audio_content_type TEXT,
    audio_updated_at TEXT,
    processing_delay_ms INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (session_id, client_message_id)
);

CREATE INDEX IF NOT EXISTS idx_turns_session
    ON turns (session_id, id);

CREATE INDEX IF NOT EXISTS idx_turns_pending
    ON turns (session_id, acknowledged_at, response_id);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    ts TEXT NOT NULL,
    event_type TEXT NOT NULL,
    client_message_id TEXT,
    response_id TEXT,
    detail TEXT
);

CREATE INDEX IF NOT EXISTS idx_events_session
    ON events (session_id, id);
"""

# Additive columns for older databases created before voice support.
AUDIO_COLUMNS = {
    "audio_status": "TEXT NOT NULL DEFAULT 'none'",
    "audio_error": "TEXT",
    "audio_content_type": "TEXT",
    "audio_updated_at": "TEXT",
}


def serialize_turn(row: sqlite3.Row) -> dict[str, Any]:
    response = None
    if row["response_id"]:
        keys = row.keys()
        audio_status = row["audio_status"] if "audio_status" in keys else "none"
        audio_error = row["audio_error"] if "audio_error" in keys else None
        response = {
            "response_id": row["response_id"],
            "text": row["response_text"],
            "created_at": row["response_created_at"],
            "acknowledged": row["acknowledged_at"] is not None,
            "acknowledged_at": row["acknowledged_at"],
            "delivery_attempts": row["delivery_attempts"],
            "last_delivery_attempt_at": row["last_delivery_attempt_at"],
            "audio_status": audio_status,
            "audio_error": audio_error,
            "audio_url": (
                f"/api/audio/{row['response_id']}" if audio_status == "ready" else None
            ),
        }
    return {
        "client_message_id": row["client_message_id"],
        "user_text": row["user_text"],
        "origin": row["origin"],
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "response": response,
    }


def serialize_event(row: sqlite3.Row) -> dict[str, Any]:
    detail: Any = None
    if row["detail"]:
        try:
            detail = json.loads(row["detail"])
        except json.JSONDecodeError:
            detail = {"raw": row["detail"]}
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "ts": row["ts"],
        "type": row["event_type"],
        "client_message_id": row["client_message_id"],
        "response_id": row["response_id"],
        "detail": detail,
    }


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _initialize(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            existing = {
                row["name"] for row in conn.execute("PRAGMA table_info(turns)").fetchall()
            }
            for name, definition in AUDIO_COLUMNS.items():
                if name not in existing:
                    conn.execute(f"ALTER TABLE turns ADD COLUMN {name} {definition}")

    @staticmethod
    def _event(
        conn: sqlite3.Connection,
        session_id: str,
        event_type: str,
        *,
        client_message_id: str | None = None,
        response_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO events
                (session_id, ts, event_type, client_message_id, response_id, detail)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                utc_now(),
                event_type,
                client_message_id,
                response_id,
                json.dumps(detail, ensure_ascii=False) if detail is not None else None,
            ),
        )

    def _get_turn(
        self, conn: sqlite3.Connection, session_id: str, client_message_id: str
    ) -> sqlite3.Row | None:
        return conn.execute(
            """
            SELECT * FROM turns
            WHERE session_id = ? AND client_message_id = ?
            """,
            (session_id, client_message_id),
        ).fetchone()

    def insert_turn(
        self,
        session_id: str,
        client_message_id: str,
        text: str,
        origin: str,
        processing_delay_ms: int,
    ) -> tuple[dict[str, Any], bool]:
        """Insert an accepted turn once; return (turn, created)."""
        now = utc_now()
        with self._connect() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO turns
                    (session_id, client_message_id, user_text, origin, status,
                     processing_delay_ms, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'accepted', ?, ?, ?)
                """,
                (
                    session_id,
                    client_message_id,
                    text,
                    origin,
                    processing_delay_ms,
                    now,
                    now,
                ),
            )
            created = cursor.rowcount == 1
            row = self._get_turn(conn, session_id, client_message_id)
            if row is None:  # defensive: should not happen
                raise RuntimeError("accepted turn could not be read back")
            if created:
                self._event(
                    conn,
                    session_id,
                    "message_accepted",
                    client_message_id=client_message_id,
                    detail={
                        "origin": origin,
                        "text_len": len(text),
                        "processing_delay_ms": processing_delay_ms,
                    },
                )
            else:
                self._event(
                    conn,
                    session_id,
                    "duplicate_submission",
                    client_message_id=client_message_id,
                    detail={
                        "origin": origin,
                        "existing_status": row["status"],
                        "text_matches": row["user_text"] == text,
                    },
                )
            return serialize_turn(row), created

    def mark_processing(
        self, session_id: str, client_message_id: str
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = self._get_turn(conn, session_id, client_message_id)
            if row is None:
                return None
            if row["status"] == "accepted":
                now = utc_now()
                conn.execute(
                    """
                    UPDATE turns
                    SET status = 'processing', updated_at = ?
                    WHERE session_id = ? AND client_message_id = ?
                    """,
                    (now, session_id, client_message_id),
                )
                self._event(
                    conn,
                    session_id,
                    "processing_started",
                    client_message_id=client_message_id,
                )
                row = self._get_turn(conn, session_id, client_message_id)
            return serialize_turn(row) if row is not None else None

    def persist_response(
        self,
        session_id: str,
        client_message_id: str,
        response_id: str,
        response_text: str,
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = self._get_turn(conn, session_id, client_message_id)
            if row is None:
                return None
            if row["response_id"]:
                # Work is idempotent: a second completion never replaces the
                # first persisted response.
                return serialize_turn(row)
            now = utc_now()
            conn.execute(
                """
                UPDATE turns
                SET status = 'response_ready',
                    response_id = ?,
                    response_text = ?,
                    response_created_at = ?,
                    updated_at = ?
                WHERE session_id = ? AND client_message_id = ?
                """,
                (
                    response_id,
                    response_text,
                    now,
                    now,
                    session_id,
                    client_message_id,
                ),
            )
            self._event(
                conn,
                session_id,
                "response_persisted",
                client_message_id=client_message_id,
                response_id=response_id,
                detail={"text_len": len(response_text)},
            )
            row = self._get_turn(conn, session_id, client_message_id)
            return serialize_turn(row) if row is not None else None

    def mark_failed(
        self, session_id: str, client_message_id: str, reason: str
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = self._get_turn(conn, session_id, client_message_id)
            if row is None:
                return None
            if row["response_id"]:
                return serialize_turn(row)
            now = utc_now()
            conn.execute(
                """
                UPDATE turns
                SET status = 'failed', updated_at = ?
                WHERE session_id = ? AND client_message_id = ?
                """,
                (now, session_id, client_message_id),
            )
            self._event(
                conn,
                session_id,
                "processing_failed",
                client_message_id=client_message_id,
                detail={"reason": reason[:300]},
            )
            row = self._get_turn(conn, session_id, client_message_id)
            return serialize_turn(row) if row is not None else None

    def record_delivery_attempt(
        self, session_id: str, client_message_id: str, trigger: str
    ) -> int | None:
        """Record an actual send attempt, never an acknowledgement."""
        with self._connect() as conn:
            row = self._get_turn(conn, session_id, client_message_id)
            if row is None or not row["response_id"] or row["acknowledged_at"]:
                return None
            now = utc_now()
            conn.execute(
                """
                UPDATE turns
                SET delivery_attempts = delivery_attempts + 1,
                    last_delivery_attempt_at = ?,
                    updated_at = ?
                WHERE session_id = ? AND client_message_id = ?
                """,
                (now, now, session_id, client_message_id),
            )
            attempts = row["delivery_attempts"] + 1
            self._event(
                conn,
                session_id,
                "delivery_attempt",
                client_message_id=client_message_id,
                response_id=row["response_id"],
                detail={"attempt": attempts, "trigger": trigger},
            )
            return attempts

    def acknowledge_response(
        self, session_id: str, response_id: str
    ) -> tuple[str, dict[str, Any] | None]:
        """Return ('applied'|'already'|'unknown', turn)."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM turns
                WHERE session_id = ? AND response_id = ?
                """,
                (session_id, response_id),
            ).fetchone()
            if row is None:
                self._event(
                    conn,
                    session_id,
                    "ack_rejected",
                    response_id=response_id,
                    detail={"reason": "no response with this id in the session"},
                )
                return "unknown", None
            if row["acknowledged_at"]:
                self._event(
                    conn,
                    session_id,
                    "ack_duplicate",
                    client_message_id=row["client_message_id"],
                    response_id=response_id,
                )
                return "already", serialize_turn(row)
            now = utc_now()
            conn.execute(
                """
                UPDATE turns
                SET acknowledged_at = ?, status = 'acknowledged', updated_at = ?
                WHERE session_id = ? AND response_id = ?
                """,
                (now, now, session_id, response_id),
            )
            self._event(
                conn,
                session_id,
                "ack_applied",
                client_message_id=row["client_message_id"],
                response_id=response_id,
            )
            fresh = conn.execute(
                "SELECT * FROM turns WHERE id = ?", (row["id"],)
            ).fetchone()
            return "applied", serialize_turn(fresh) if fresh is not None else None

    def get_turn(
        self, session_id: str, client_message_id: str
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = self._get_turn(conn, session_id, client_message_id)
            return serialize_turn(row) if row is not None else None

    def get_turn_by_response(
        self, session_id: str, response_id: str
    ) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM turns
                WHERE session_id = ? AND response_id = ?
                """,
                (session_id, response_id),
            ).fetchone()
            return serialize_turn(row) if row is not None else None

    def set_audio_state(
        self,
        session_id: str,
        response_id: str,
        status: str,
        *,
        content_type: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any] | None:
        """Persist audio delivery state without touching text or ACK state."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM turns
                WHERE session_id = ? AND response_id = ?
                """,
                (session_id, response_id),
            ).fetchone()
            if row is None:
                return None
            now = utc_now()
            conn.execute(
                """
                UPDATE turns
                SET audio_status = ?, audio_content_type = ?, audio_error = ?,
                    audio_updated_at = ?, updated_at = ?
                WHERE session_id = ? AND response_id = ?
                """,
                (
                    status,
                    content_type,
                    (error or "")[:300] or None,
                    now,
                    now,
                    session_id,
                    response_id,
                ),
            )
            self._event(
                conn,
                session_id,
                "audio_state_changed",
                client_message_id=row["client_message_id"],
                response_id=response_id,
                detail={
                    "status": status,
                    "error_code": (error or "")[:120] or None,
                },
            )
            fresh = conn.execute(
                "SELECT * FROM turns WHERE id = ?", (row["id"],)
            ).fetchone()
            return serialize_turn(fresh) if fresh is not None else None

    def list_turns(self, session_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM turns WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            ).fetchall()
            return [serialize_turn(row) for row in rows]

    def get_pending_turns(self, session_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM turns
                WHERE session_id = ?
                  AND response_id IS NOT NULL
                  AND acknowledged_at IS NULL
                ORDER BY id ASC
                """,
                (session_id,),
            ).fetchall()
            return [serialize_turn(row) for row in rows]

    def list_events(
        self, session_id: str, limit: int = 250
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM (
                    SELECT * FROM events
                    WHERE session_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                ) ORDER BY id ASC
                """,
                (session_id, limit),
            ).fetchall()
            return [serialize_event(row) for row in rows]

    def count_events(self, session_id: str, event_type: str) -> int:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS count FROM events
                WHERE session_id = ? AND event_type = ?
                """,
                (session_id, event_type),
            ).fetchone()
            return int(row["count"]) if row is not None else 0

    def has_prior_connection(self, session_id: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS count FROM events
                WHERE session_id = ?
                  AND event_type IN ('client_connected', 'client_reconnected')
                """,
                (session_id,),
            ).fetchone()
            return bool(row and row["count"])

    def log_event(
        self,
        session_id: str,
        event_type: str,
        *,
        client_message_id: str | None = None,
        response_id: str | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        with self._connect() as conn:
            self._event(
                conn,
                session_id,
                event_type,
                client_message_id=client_message_id,
                response_id=response_id,
                detail=detail,
            )
