"""Deterministic tests for server-side admission, quotas and backpressure."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest

from app.admission import AdmissionController
from app.ai import LLMResult
from app.config import Settings
from app.main import create_app
from app.speech import AudioResult, TranscribeResult
from conftest import relaxed_limits, start_server
from helpers import WSClient, connect_client, get_state, new_id, unique_session, wait_for_state


class FastLLM:
    def __init__(self, delay: float = 0.0, *, explode: bool = False) -> None:
        self.delay = delay
        self.explode = explode

    async def generate(self, messages, **kwargs) -> LLMResult:
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.explode:
            raise RuntimeError("synthetic provider failure")
        return LLMResult(
            text="short conversational reply",
            provider="fake",
            model="fake-model",
        )


class FakeSpeech:
    stt_available = True
    tts_available = True

    async def transcribe(self, data: bytes, content_type: str, filename: str = "a.webm"):
        return TranscribeResult(status="ok", text="hello", method="groq_whisper")

    async def synthesize(self, text: str, response_id: str):
        return AudioResult(
            content=b"audio-bytes",
            content_type="audio/mpeg",
            format="mp3",
        )


@pytest.fixture
def abuse_server(tmp_path):
    settings = relaxed_limits(
        Settings.from_env().with_overrides(
            gemini_api_key="",
            groq_api_key="",
        )
    ).with_overrides(
            messages_per_session=2,
            messages_per_ip=100,
            pending_per_session=100,
            pending_global=1000,
            stt_per_session=1,
            stt_per_ip=100,
            tts_per_session=1,
            tts_per_ip=100,
            provisional_per_session=1,
            provisional_per_ip=100,
            ws_handshakes_per_ip=100,
            ws_connections_per_ip=100,
            ws_connections_per_session=100,
        )
    db_path = tmp_path / "abuse.db"
    app = create_app(db_path, settings=settings, llm=FastLLM(), speech=FakeSpeech())
    server = start_server(app, db_path)
    try:
        yield server, app
    finally:
        server.stop()  # type: ignore[attr-defined]


def run(coro):
    return asyncio.run(coro)


async def send_raw(server, session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    from websockets.asyncio.client import connect as ws_connect

    websocket = await ws_connect(server.ws_url, open_timeout=5, close_timeout=5)
    client = WSClient(websocket)
    await client.send("hello", session_id=session_id)
    await client.recv_until(lambda m: m.get("type") == "session_state")
    await client.send(payload.get("type", "submit_message"), **{
        key: value for key, value in payload.items() if key != "type"
    })
    message = await client.recv_until(
        lambda m: m.get("type") in {"message_accepted", "provisional_recorded", "error"}
    )
    await websocket.close()
    return message


def test_per_session_message_quota_and_no_durable_turn(abuse_server):
    server, _ = abuse_server
    session_id = unique_session("quota")
    run(send_raw(server, session_id, {
        "type": "submit_message", "message_id": new_id(), "text": "one", "delay_ms": 0,
    }))
    run(send_raw(server, session_id, {
        "type": "submit_message", "message_id": new_id(), "text": "two", "delay_ms": 0,
    }))
    third = run(send_raw(server, session_id, {
        "type": "submit_message", "message_id": new_id(), "text": "three", "delay_ms": 0,
    }))
    assert third["type"] == "error" and third["code"] == "rate_limited"
    state = get_state(server, session_id)
    assert len(state["turns"]) == 2
    assert any(e["type"] == "request_admission_rejected" for e in state["events"])


def test_session_rotation_cannot_bypass_ip_quota(abuse_server, tmp_path):
    server, app = abuse_server
    app.state.settings = app.state.settings.with_overrides(
        messages_per_session=100, messages_per_ip=2, pending_per_session=100
    )
    app.state.admission = AdmissionController(app.state.settings)

    async def scenario():
        first = unique_session("ip-a")
        second = unique_session("ip-b")
        assert (await send_raw(server, first, {
            "type": "submit_message", "message_id": new_id(), "text": "a1", "delay_ms": 0,
        }))["type"] == "message_accepted"
        assert (await send_raw(server, first, {
            "type": "submit_message", "message_id": new_id(), "text": "a2", "delay_ms": 0,
        }))["type"] == "message_accepted"
        blocked = await send_raw(server, second, {
            "type": "submit_message", "message_id": new_id(), "text": "b1", "delay_ms": 0,
        })
        assert blocked["type"] == "error" and blocked["code"] == "rate_limited"

    run(scenario())


def test_duplicate_id_does_not_consume_quota(abuse_server, tmp_path):
    server, app = abuse_server
    app.state.settings = app.state.settings.with_overrides(
        messages_per_session=1, messages_per_ip=100, pending_per_session=100
    )
    app.state.admission = AdmissionController(app.state.settings)
    session_id = unique_session("dup")
    message_id = new_id()

    async def scenario():
        first = await send_raw(server, session_id, {
            "type": "submit_message", "message_id": message_id, "text": "same", "delay_ms": 0,
        })
        assert first["type"] == "message_accepted"
        second = await send_raw(server, session_id, {
            "type": "submit_message", "message_id": message_id, "text": "same", "delay_ms": 0,
        })
        assert second["type"] == "message_accepted" and second["duplicate"] is True
        blocked = await send_raw(server, session_id, {
            "type": "submit_message", "message_id": new_id(), "text": "other", "delay_ms": 0,
        })
        assert blocked["type"] == "error" and blocked["code"] == "rate_limited"

    run(scenario())
    assert len(get_state(server, session_id)["turns"]) == 1


def test_pending_capacity_is_released_after_completion(abuse_server):
    server, app = abuse_server
    app.state.settings = app.state.settings.with_overrides(
        messages_per_session=100, pending_per_session=1, pending_global=1
    )
    app.state.admission = AdmissionController(app.state.settings)
    app.state.llm = FastLLM(delay=0.3)
    session_id = unique_session("capacity")

    async def scenario():
        assert (await send_raw(server, session_id, {
            "type": "submit_message", "message_id": new_id(), "text": "first", "delay_ms": 0,
        }))["type"] == "message_accepted"
        blocked = await send_raw(server, session_id, {
            "type": "submit_message", "message_id": new_id(), "text": "second", "delay_ms": 0,
        })
        assert blocked["type"] == "error" and blocked["code"] == "capacity_full"
        await asyncio.sleep(0.5)
        assert app.state.admission.pending_global == 0
        assert (await send_raw(server, session_id, {
            "type": "submit_message", "message_id": new_id(), "text": "third", "delay_ms": 0,
        }))["type"] == "message_accepted"

    run(scenario())


def test_reservation_released_after_provider_exception(abuse_server):
    server, app = abuse_server
    app.state.llm = FastLLM(explode=True)
    session_id = unique_session("explode")

    async def scenario():
        assert (await send_raw(server, session_id, {
            "type": "submit_message", "message_id": new_id(), "text": "boom", "delay_ms": 0,
        }))["type"] == "message_accepted"

    run(scenario())
    state = wait_for_state(
        server, session_id,
        lambda s: any(t["status"] == "failed" for t in s["turns"]),
        timeout=5,
    )
    assert state["turns"][0]["status"] == "failed"
    assert app.state.admission.pending_global == 0


def test_provisional_quota_returns_stable_error_code(abuse_server):
    server, _ = abuse_server
    session_id = unique_session("prov")

    async def scenario():
        assert (await send_raw(server, session_id, {
            "type": "transcript_provisional", "turn_id": new_id(), "text": "first",
        }))["type"] == "provisional_recorded"
        second = await send_raw(server, session_id, {
            "type": "transcript_provisional", "turn_id": new_id(), "text": "second",
        })
        assert second["type"] == "error" and second["code"] == "rate_limited"

    run(scenario())
    assert len(get_state(server, session_id)["turns"]) == 0


def test_stt_limits_return_429_with_retry_after(abuse_server):
    server, _ = abuse_server
    session_id = unique_session("stt")
    url = f"{server.base_url}/api/speech/transcribe"
    first = httpx.post(
        url, params={"session_id": session_id},
        files={"audio": ("a.webm", b"fake-audio", "audio/webm")}, timeout=5,
    )
    assert first.status_code == 200
    second = httpx.post(
        url, params={"session_id": session_id},
        files={"audio": ("a.webm", b"fake-audio", "audio/webm")}, timeout=5,
    )
    assert second.status_code == 429
    assert int(second.headers["Retry-After"]) >= 1


def test_tts_replay_limit_returns_429(abuse_server):
    server, _ = abuse_server
    session_id = unique_session("tts")

    async def scenario():
        async with connect_client(server, session_id) as (client, _):
            from helpers import submit_and_wait

            _, response = await submit_and_wait(
                client, session_id, new_id(), "make audio", delay_ms=0
            )
            assert response["audio_status"] == "ready"
            return response["response_id"]

    response_id = run(scenario())
    first = httpx.get(
        f"{server.base_url}/api/audio/{response_id}",
        params={"session_id": session_id}, timeout=5,
    )
    assert first.status_code == 200
    second = httpx.get(
        f"{server.base_url}/api/audio/{response_id}",
        params={"session_id": session_id}, timeout=5,
    )
    assert second.status_code == 429


def test_spoofed_proxy_headers_are_ignored_by_default():
    settings = Settings().with_overrides(messages_per_ip=1, trust_proxy_headers=False)
    controller = AdmissionController(settings)
    assert controller.client_ip(
        "127.0.0.1",
        {"cf-connecting-ip": "203.0.113.9", "x-forwarded-for": "198.51.100.4"},
    ) == "127.0.0.1"
    trusting = AdmissionController(
        settings.with_overrides(trust_proxy_headers=True)
    )
    assert trusting.client_ip(
        "127.0.0.1", {"cf-connecting-ip": "203.0.113.9"}
    ) == "203.0.113.9"


def test_rate_limit_state_is_pruned():
    now = [1000.0]
    controller = AdmissionController(Settings(), clock=lambda: now[0])
    controller.limiter.consume("message:session", "s1", 10**9, 60.0, now=now[0])
    assert len(controller.limiter._events) == 1
    now[0] += 61.0
    controller.limiter.prune(now[0], 60.0)
    assert len(controller.limiter._events) == 0
