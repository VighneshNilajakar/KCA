"""Mocked AI/speech pipeline tests against real WebSockets and HTTP endpoints."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
import pytest

from app.ai import LLMResult
from app.config import Settings
from app.main import create_app
from app.speech import AudioResult, SpeechError, TranscribeResult
from conftest import relaxed_limits, start_server
from helpers import (
    WSClient,
    connect_client,
    get_state,
    new_id,
    submit_and_wait,
    unique_session,
    wait_for_state,
)


class FakeLLM:
    def __init__(self, *, delay: float = 0.0, text: str = "a genuine reply") -> None:
        self.delay = delay
        self.text = text
        self.calls: list[list[dict[str, str]]] = []

    async def generate(
        self, messages, *, on_event=None, user_text="", client_message_id=""
    ) -> LLMResult:
        self.calls.append(messages)
        if on_event:
            on_event("llm_provider_attempt", {"provider": "fake-gemini", "model": "fake-model"})
        if self.delay:
            await asyncio.sleep(self.delay)
        result = LLMResult(
            text=f"{self.text} for {client_message_id[:8]}",
            provider="fake-gemini",
            model="fake-model",
        )
        if on_event:
            on_event(
                "llm_provider_succeeded",
                {"provider": result.provider, "text_len": len(result.text)},
            )
        return result


class FailingLLM(FakeLLM):
    async def generate(self, messages, **kwargs) -> LLMResult:
        self.calls.append(messages)
        if self.delay:
            await asyncio.sleep(self.delay)
        raise RuntimeError("provider exploded")


class UnavailableLLM(FakeLLM):
    async def generate(self, messages, **kwargs) -> LLMResult:
        self.calls.append(messages)
        return LLMResult(
            text="I'm having trouble reaching my language service right now.",
            provider="unavailable",
            model="none",
            failed=True,
            error_category="rate_limit:tpm",
        )


class FakeSpeech:
    def __init__(self) -> None:
        self.stt_available = True
        self.tts_available = True
        self.tts_delay = 0.0
        self.tts_fail = False
        self.transcript = "please tell me a short story"
        self.generated = 0

    async def transcribe(
        self, data: bytes, content_type: str, filename: str = "recording.webm"
    ) -> TranscribeResult:
        if not self.stt_available:
            return TranscribeResult(
                status="error", text="", method="browser",
                error="not configured", error_code="provider_unavailable",
            )
        if not data:
            return TranscribeResult(
                status="error", text="", method="groq_whisper",
                error="empty", error_code="empty_audio",
            )
        return TranscribeResult(status="ok", text=self.transcript, method="groq_whisper")

    async def synthesize(self, text: str, response_id: str) -> AudioResult:
        if self.tts_delay:
            await asyncio.sleep(self.tts_delay)
        self.generated += 1
        if self.tts_fail:
            raise SpeechError("tts_provider_error", "Speech generation is unavailable.")
        return AudioResult(
            content=b"ID3fake-audio-bytes",
            content_type="audio/mpeg",
            format="mp3",
        )


@pytest.fixture
def voice_server(tmp_path):
    llm = FakeLLM()
    speech = FakeSpeech()
    settings = relaxed_limits(
        Settings.from_env().with_overrides(
            gemini_api_key="test-only-key", groq_api_key="test-only-key"
        )
    )
    db_path = tmp_path / "voice.db"
    app = create_app(db_path, settings=settings, llm=llm, speech=speech)
    server = start_server(app, db_path)
    try:
        yield server, llm, speech
    finally:
        server.stop()  # type: ignore[attr-defined]


def run(coro):
    return asyncio.run(coro)


def test_stt_valid_invalid_empty_and_unavailable(voice_server):
    server, _, speech = voice_server
    session_id = unique_session("stt")

    def post(data: bytes, content_type: str) -> dict[str, Any]:
        response = httpx.post(
            f"{server.base_url}/api/speech/transcribe",
            params={"session_id": session_id},
            files={"audio": ("recording.webm", data, content_type)},
            timeout=5,
        )
        assert response.status_code == 200
        return response.json()

    ok = post(b"fake audio bytes", "audio/webm;codecs=opus")
    assert ok["status"] == "ok" and ok["text"] == speech.transcript
    assert ok["method"] == "groq_whisper"

    bad_type = post(b"fake audio bytes", "text/plain")
    assert bad_type["status"] == "error"
    assert bad_type["error_code"] == "unsupported_audio_type"

    empty = post(b"", "audio/webm")
    assert empty["status"] == "error" and empty["error_code"] == "empty_audio"

    speech.stt_available = False
    unavailable = post(b"fake audio bytes", "audio/webm")
    assert unavailable["status"] == "error"
    assert unavailable["error_code"] == "provider_unavailable"

    turns = get_state(server, session_id)["turns"]
    assert turns == []  # failed transcription never created a durable message


def test_tts_success_replay_does_not_duplicate_messages(voice_server):
    server, _, speech = voice_server
    session_id = unique_session("tts")

    async def scenario() -> None:
        async with connect_client(server, session_id) as (client, _):
            _, response = await submit_and_wait(
                client, session_id, new_id(), "make this sound nice"
            )
            assert response["audio_status"] == "ready"
            assert response["audio_url"].startswith("/api/audio/")
            assert "genuine reply" in response["text"]

    run(scenario())

    state = get_state(server, session_id)
    assert len(state["turns"]) == 1
    assert state["turns"][0]["response"]["acknowledged"] is True
    assert state["turns"][0]["response"]["audio_status"] == "ready"

    response_id = state["turns"][0]["response"]["response_id"]
    for _ in range(3):
        audio = httpx.get(
            f"{server.base_url}/api/audio/{response_id}",
            params={"session_id": session_id},
            timeout=5,
        )
        assert audio.status_code == 200
        assert audio.content == b"ID3fake-audio-bytes"
    assert speech.generated == 1  # cached replay, no regeneration
    assert len(get_state(server, session_id)["turns"]) == 1
    events = httpx.get(
        f"{server.base_url}/api/sessions/{session_id}/events",
        params={"limit": 1000}, timeout=5,
    ).json()["events"]
    types = [event["type"] for event in events]
    assert types.index("audio_state_changed") < types.index("delivery_attempt")


def test_tts_failure_preserves_text_response_and_recovery(voice_server):
    server, _, speech = voice_server
    speech.tts_fail = True
    session_id = unique_session("tts-fail")

    async def scenario() -> None:
        async with connect_client(server, session_id) as (client, _):
            _, response = await submit_and_wait(
                client, session_id, new_id(), "text must survive"
            )
            assert response["audio_status"] == "failed"
            assert response["text"]  # text survives even though audio failed

    run(scenario())

    state = get_state(server, session_id)
    assert len(state["turns"]) == 1
    turn = state["turns"][0]
    assert turn["response"]["text"]
    assert turn["response"]["audio_status"] == "failed"
    assert turn["response"]["acknowledged"] is True

    response_id = turn["response"]["response_id"]
    audio = httpx.get(
        f"{server.base_url}/api/audio/{response_id}",
        params={"session_id": session_id},
        timeout=5,
    )
    assert audio.status_code == 503


def test_disconnect_during_llm_work_continues_and_recovers(voice_server):
    server, llm, _ = voice_server
    llm.delay = 0.4
    session_id = unique_session("offline-llm")
    message_id = new_id()

    async def scenario() -> None:
        from websockets.asyncio.client import connect as ws_connect

        raw = await ws_connect(server.ws_url, open_timeout=5, close_timeout=5)
        client = WSClient(raw)
        await client.send("hello", session_id=session_id)
        await client.recv_until(lambda m: m.get("type") == "session_state")
        await client.send(
            "submit_message",
            session_id=session_id,
            message_id=message_id,
            text="work during llm outage",
            delay_ms=0,
        )
        accepted = await client.recv_until(
            lambda m: m.get("type") == "message_accepted"
            and m.get("turn", {}).get("client_message_id") == message_id
        )
        assert accepted["duplicate"] is False
        await raw.close()

        wait_for_state(
            server,
            session_id,
            lambda state: any(
                turn["client_message_id"] == message_id
                and turn["response"] is not None
                for turn in state["turns"]
            ),
            timeout=8,
        )
        async with connect_client(server, session_id) as (reconnect, snapshot):
            assert any(
                turn["client_message_id"] == message_id for turn in snapshot["turns"]
            )
            response = await reconnect.recv_until(
                lambda m: m.get("type") == "response"
                and m.get("client_message_id") == message_id
            )
            await reconnect.send(
                "ack", session_id=session_id, response_id=response["response_id"]
            )
            await reconnect.recv_until(
                lambda m: m.get("type") == "ack_confirmed"
                and m.get("response_id") == response["response_id"]
            )

    run(scenario())

    state = get_state(server, session_id)
    assert len(state["turns"]) == 1
    assert state["turns"][0]["status"] == "acknowledged"
    assert len(state["pending_responses"]) == 0


def test_disconnect_during_tts_work_finishes_offline(voice_server):
    server, _, speech = voice_server
    speech.tts_delay = 0.4
    session_id = unique_session("offline-tts")
    message_id = new_id()

    async def scenario() -> None:
        from websockets.asyncio.client import connect as ws_connect

        raw = await ws_connect(server.ws_url, open_timeout=5, close_timeout=5)
        client = WSClient(raw)
        await client.send("hello", session_id=session_id)
        await client.recv_until(lambda m: m.get("type") == "session_state")
        await client.send(
            "submit_message",
            session_id=session_id,
            message_id=message_id,
            text="tts while offline",
            delay_ms=0,
        )
        await client.recv_until(
            lambda m: m.get("type") == "message_accepted"
            and m.get("turn", {}).get("client_message_id") == message_id
        )
        await raw.close()

        state = wait_for_state(
            server,
            session_id,
            lambda candidate: any(
                turn["client_message_id"] == message_id
                and turn["response"]
                and turn["response"]["audio_status"] in {"ready", "failed"}
                for turn in candidate["turns"]
            ),
            timeout=8,
        )
        turn = next(
            turn for turn in state["turns"]
            if turn["client_message_id"] == message_id
        )
        assert turn["response"]["audio_status"] == "ready"
        assert turn["response"]["acknowledged"] is False

    run(scenario())
    events = httpx.get(
        f"{server.base_url}/api/sessions/{session_id}/events",
        params={"limit": 1000}, timeout=5,
    ).json()["events"]
    types = [event["type"] for event in events]
    assert "audio_state_changed" in types
    if "delivery_attempt" in types:
        assert types.index("audio_state_changed") < types.index("delivery_attempt")


def test_lost_ack_retries_without_duplicate_assistant_message(voice_server):
    server, _, _ = voice_server
    session_id = unique_session("lost-ack")
    message_id = new_id()

    async def scenario() -> None:
        from websockets.asyncio.client import connect as ws_connect

        raw = await ws_connect(server.ws_url, open_timeout=5, close_timeout=5)
        client = WSClient(raw)
        await client.send("hello", session_id=session_id)
        await client.recv_until(lambda m: m.get("type") == "session_state")
        await client.send(
            "submit_message",
            session_id=session_id,
            message_id=message_id,
            text="lost the ack",
            delay_ms=0,
        )
        first = await client.recv_until(
            lambda m: m.get("type") == "response"
            and m.get("client_message_id") == message_id
        )
        await client.recv_until(
            lambda m: m.get("type") == "response"
            and m.get("response_id") == first["response_id"]
            and m.get("delivery_attempt", 0) >= 2,
            timeout=8,
        )
        await raw.close()

        async with connect_client(server, session_id) as (reconnect, snapshot):
            assert snapshot["pending_response_ids"] == [first["response_id"]]
            duplicate = await reconnect.recv_until(
                lambda m: m.get("type") == "response"
                and m.get("response_id") == first["response_id"]
            )
            assert duplicate["text"] == first["text"]
            await reconnect.send(
                "ack", session_id=session_id, response_id=first["response_id"]
            )
            await reconnect.recv_until(
                lambda m: m.get("type") == "ack_confirmed"
                and m.get("response_id") == first["response_id"]
            )

    run(scenario())

    state = get_state(server, session_id)
    assert len(state["turns"]) == 1
    assert len({turn["response"]["response_id"] for turn in state["turns"]}) == 1
    assert state["turns"][0]["response"]["acknowledged"] is True


def test_conversation_context_uses_only_its_own_session(voice_server):
    server, llm, _ = voice_server
    session_a = unique_session("context-a")
    session_b = unique_session("context-b")

    async def scenario() -> None:
        async with connect_client(server, session_a) as (client_a, _):
            await submit_and_wait(client_a, session_a, new_id(), "alpha secret fact")
        async with connect_client(server, session_b) as (client_b, _):
            await submit_and_wait(client_b, session_b, new_id(), "beta secret fact")
        async with connect_client(server, session_a) as (client_a, _):
            await submit_and_wait(client_a, session_a, new_id(), "what did I tell you?")

    run(scenario())
    assert llm.calls
    last_call = llm.calls[-1]
    assert "alpha secret fact" in str(last_call)
    assert "beta secret fact" not in str(last_call)


def test_voice_lifecycle_events_are_traceable(voice_server):
    server, _, _ = voice_server
    session_id = unique_session("voice-trace")
    message_id = new_id()

    async def scenario() -> None:
        async with connect_client(server, session_id) as (client, _):
            await submit_and_wait(client, session_id, message_id, "traceable turn")

    run(scenario())
    events = httpx.get(
        f"{server.base_url}/api/sessions/{session_id}/events",
        params={"limit": 1000},
        timeout=5,
    ).json()["events"]
    types = [event["type"] for event in events]
    for required in (
        "message_accepted", "processing_started", "response_persisted",
        "delivery_attempt", "llm_provider_attempt", "llm_provider_succeeded",
        "ack_applied",
    ):
        assert required in types
    persistence = types.index("response_persisted")
    delivery = types.index("delivery_attempt")
    assert persistence < delivery


def test_provider_failure_is_persisted_as_failure_not_assistant_reply(voice_server):
    server, llm, _ = voice_server
    llm.generate = UnavailableLLM().generate  # type: ignore[method-assign]
    session_id = unique_session("provider-fail")
    message_id = new_id()

    async def scenario() -> None:
        from websockets.asyncio.client import connect as ws_connect

        raw = await ws_connect(server.ws_url, open_timeout=5, close_timeout=5)
        client = WSClient(raw)
        await client.send("hello", session_id=session_id)
        await client.recv_until(lambda m: m.get("type") == "session_state")
        await client.send(
            "submit_message",
            session_id=session_id,
            message_id=message_id,
            text="do not fake an answer",
            delay_ms=0,
        )
        status = await client.recv_until(
            lambda m: m.get("type") == "request_status"
            and m.get("client_message_id") == message_id
            and m.get("status") == "failed"
        )
        assert status["failure_category"] == "rate_limit:tpm"
        assert "trouble" in status["message"].lower()
        await raw.close()

    run(scenario())
    state = wait_for_state(
        server,
        session_id,
        lambda s: any(t["client_message_id"] == message_id and t["status"] == "failed"
                      for t in s["turns"]),
        timeout=5,
    )
    turn = next(t for t in state["turns"] if t["client_message_id"] == message_id)
    assert turn["response"] is None
    assert state["pending_responses"] == []
    types = [event["type"] for event in state["events"]]
    assert "response_persisted" not in types
