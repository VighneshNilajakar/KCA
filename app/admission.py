"""In-process rate limiting and bounded admission for KCA.

All controls are process-local: the prototype runs one Uvicorn worker. No
distributed store is used. Rate-limit state is pruned lazily on every check.
"""

from __future__ import annotations

import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any, Callable, Deque, Mapping

from .config import Settings

Clock = Callable[[], float]


class AdmissionError(Exception):
    def __init__(self, code: str, message: str, retry_after: float = 0.0) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after = max(0.0, retry_after)


@dataclass(frozen=True)
class AdmissionToken:
    session: str
    ip: str
    quota_tokens: tuple[tuple[str, str, float], ...]
    pending_reserved: bool = False


class SlidingLimiter:
    def __init__(self, clock: Clock = time.monotonic) -> None:
        self._clock = clock
        self._events: dict[tuple[str, str], Deque[float]] = defaultdict(deque)

    def prune(self, now: float | None = None, window: float = 60.0) -> None:
        now = self._clock() if now is None else now
        cutoff = now - window
        for key in list(self._events):
            events = self._events[key]
            while events and events[0] <= cutoff:
                events.popleft()
            if not events:
                self._events.pop(key, None)

    def check(
        self,
        bucket: str,
        identity: str,
        limit: int,
        window: float,
        *,
        now: float | None = None,
    ) -> float:
        """Return retry-after seconds; 0 means the request is allowed."""
        now = self._clock() if now is None else now
        self.prune(now, window)
        events = self._events[(bucket, identity)]
        if len(events) < limit:
            return 0.0
        return max(0.0, events[0] + window - now)

    def consume(
        self,
        bucket: str,
        identity: str,
        limit: int,
        window: float,
        *,
        now: float | None = None,
    ) -> float:
        """Consume one slot; return its timestamp for refunds."""
        now = self._clock() if now is None else now
        events = self._events[(bucket, identity)]
        events.append(now)
        return now

    def refund(self, bucket: str, identity: str, timestamp: float) -> None:
        events = self._events.get((bucket, identity))
        if events:
            try:
                events.remove(timestamp)
            except ValueError:
                pass
            if not events:
                self._events.pop((bucket, identity), None)


class AdmissionController:
    def __init__(self, settings: Settings, clock: Clock = time.monotonic) -> None:
        self.settings = settings
        self.clock = clock
        self.limiter = SlidingLimiter(clock)
        self._window = settings.rate_limit_window_seconds
        self._pending_by_session: dict[str, int] = defaultdict(int)
        self._pending_global = 0

    @property
    def pending_global(self) -> int:
        return self._pending_global

    def pending_for_session(self, session_id: str) -> int:
        return self._pending_by_session.get(session_id, 0)

    def client_ip(self, peer: str | None, headers: Mapping[str, str]) -> str:
        """Use the transport peer unless a trusted proxy flag is explicitly set.

        Arbitrary X-Forwarded-For values are never trusted. A verified
        Cloudflare edge may supply CF-Connecting-IP behind the explicit flag.
        """
        if self.settings.trust_proxy_headers:
            candidate = str(headers.get("cf-connecting-ip", "")).strip()
            if candidate and len(candidate) <= 64:
                return candidate
        return str(peer or "unknown")[:64]

    def _check_pair(
        self, bucket: str, session_id: str, ip: str, per_session: int, per_ip: int
    ) -> float:
        delays = [
            self.limiter.check(f"{bucket}:session", session_id, per_session, self._window),
            self.limiter.check(f"{bucket}:ip", ip, per_ip, self._window),
        ]
        return max(delays)

    def _consume_pair(
        self, bucket: str, session_id: str, ip: str
    ) -> tuple[tuple[str, str, float], ...]:
        now = self.clock()
        return (
            (
                f"{bucket}:session",
                session_id,
                self.limiter.consume(
                    f"{bucket}:session", session_id, 10**9, self._window, now=now
                ),
            ),
            (
                f"{bucket}:ip",
                ip,
                self.limiter.consume(f"{bucket}:ip", ip, 10**9, self._window, now=now),
            ),
        )

    def allow_handshake(self, ip: str) -> None:
        delay = self.limiter.check(
            "ws_handshake:ip", ip, self.settings.ws_handshakes_per_ip, self._window
        )
        if delay:
            raise AdmissionError("rate_limited", "Too many connection attempts.", delay)
        self.limiter.consume(
            "ws_handshake:ip", ip, 10**9, self._window, now=self.clock()
        )

    def allow_connection(self, session_id: str, ip: str, current_ip: int, current_session: int) -> None:
        if current_ip >= self.settings.ws_connections_per_ip:
            raise AdmissionError("connection_limit", "Too many connections from this network.")
        if current_session >= self.settings.ws_connections_per_session:
            raise AdmissionError("connection_limit", "Too many connections for this conversation.")

    def admit_message(self, session_id: str, ip: str) -> AdmissionToken:
        delay = self._check_pair(
            "message", session_id, ip,
            self.settings.messages_per_session, self.settings.messages_per_ip,
        )
        if self.pending_for_session(session_id) >= self.settings.pending_per_session:
            raise AdmissionError("capacity_full", "Too many messages are still processing.")
        if self._pending_global >= self.settings.pending_global:
            raise AdmissionError("capacity_full", "The service is busy. Try again shortly.", 1.0)
        if delay:
            raise AdmissionError("rate_limited", "You're sending messages too quickly.", delay)
        tokens = self._consume_pair("message", session_id, ip)
        self._reserve(session_id)
        return AdmissionToken(session_id, ip, tokens, pending_reserved=True)

    def admit_stt(self, session_id: str, ip: str) -> AdmissionToken:
        return self._admit_simple(
            "stt", session_id, ip,
            self.settings.stt_per_session, self.settings.stt_per_ip,
            "Too many recordings in a short time.",
        )

    def admit_tts(self, session_id: str, ip: str) -> AdmissionToken:
        return self._admit_simple(
            "tts", session_id, ip,
            self.settings.tts_per_session, self.settings.tts_per_ip,
            "Too many audio playback requests.",
        )

    def admit_provisional(self, session_id: str, ip: str) -> AdmissionToken:
        return self._admit_simple(
            "provisional", session_id, ip,
            self.settings.provisional_per_session, self.settings.provisional_per_ip,
            "Too many transcript updates.",
        )

    def _admit_simple(
        self,
        bucket: str,
        session_id: str,
        ip: str,
        per_session: int,
        per_ip: int,
        message: str,
    ) -> AdmissionToken:
        delay = self._check_pair(bucket, session_id, ip, per_session, per_ip)
        if delay:
            raise AdmissionError("rate_limited", message, delay)
        return AdmissionToken(session_id, ip, self._consume_pair(bucket, session_id, ip))

    def refund(self, token: AdmissionToken) -> None:
        for bucket, identity, timestamp in token.quota_tokens:
            self.limiter.refund(bucket, identity, timestamp)
        if token.pending_reserved:
            self.release_turn(token.session)

    def _reserve(self, session_id: str) -> None:
        self._pending_by_session[session_id] += 1
        self._pending_global += 1

    def release_turn(self, session_id: str) -> None:
        count = self._pending_by_session.get(session_id, 0)
        if count > 0:
            if count == 1:
                self._pending_by_session.pop(session_id, None)
            else:
                self._pending_by_session[session_id] = count - 1
            self._pending_global = max(0, self._pending_global - 1)

    def snapshot(self) -> dict[str, Any]:
        return {
            "pending_global": self._pending_global,
            "pending_sessions": dict(self._pending_by_session),
            "rate_buckets": len(self.limiter._events),
        }
