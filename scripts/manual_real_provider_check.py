"""Manual, credentialed integration check (NOT part of the automated suite).

Run only with your own API keys and the app already running on localhost.
No results are fabricated here: this script prints what the providers actually
returned. If keys are missing it exits with code 2 and records "Not run".

    export GEMINI_API_KEY=...   # or GROQ_API_KEY=...
    python scripts/manual_real_provider_check.py http://127.0.0.1:8000
"""

from __future__ import annotations

import asyncio
import io
import json
import math
import os
import struct
import sys
import uuid
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
from websockets.asyncio.client import connect as ws_connect

from app.config import load_env_file

load_env_file()

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
WS = BASE.replace("http://", "ws://").replace("https://", "wss://") + "/ws"


def make_tone_wav() -> bytes:
    """A short synthetic beep; no real voice or private recording is used."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        frames = bytearray()
        for index in range(16000):
            value = int(6000 * math.sin(2 * math.pi * 440 * index / 16000))
            frames.extend(struct.pack("<h", value))
        wav.writeframes(bytes(frames))
    return buffer.getvalue()


async def recv_until(websocket, predicate, timeout: float = 30.0):
    message = await asyncio.wait_for(websocket.recv(), timeout=timeout)
    payload = json.loads(message)
    while not predicate(payload):
        message = await asyncio.wait_for(websocket.recv(), timeout=timeout)
        payload = json.loads(message)
    return payload


async def main() -> int:
    if not (os.environ.get("GEMINI_API_KEY") or os.environ.get("GROQ_API_KEY")):
        print("NOT RUN: set GEMINI_API_KEY or GROQ_API_KEY with your own credentials.")
        return 2
    session_id = f"manual-{uuid.uuid4().hex[:16]}"
    print("session:", session_id)
    message_id = str(uuid.uuid4())
    health = httpx.get(f"{BASE}/api/health", timeout=10).json()
    voice = httpx.get(f"{BASE}/api/voice/config", timeout=10).json()
    print("health:", {
        key: health.get(key)
        for key in ("status", "llm_mode", "stt_available", "tts_available", "pending_work")
    })
    print("configured models:", {
        key: voice.get(key) for key in ("llm_primary", "llm_model", "llm_fallback_model")
    })
    if not (voice.get("stt_available") or voice.get("tts_available")):
        print("NOT RUN: no real provider is configured on this server.")
        return 2

    async with ws_connect(WS, open_timeout=10, close_timeout=10) as websocket:
        await websocket.send(json.dumps({"type": "hello", "session_id": session_id}))
        await recv_until(websocket, lambda m: m.get("type") == "session_state")
        await websocket.send(json.dumps({
            "type": "submit_message",
            "session_id": session_id,
            "message_id": message_id,
            "text": "Say hello in one short sentence.",
            "delay_ms": 0,
        }))
        accepted = await recv_until(
            websocket,
            lambda m: m.get("type") == "message_accepted"
            and m.get("turn", {}).get("client_message_id") == message_id,
        )
        print("accepted:", accepted["turn"]["status"])
        outcome = await recv_until(
            websocket,
            lambda m: (
                m.get("type") == "response"
                and m.get("client_message_id") == message_id
            ) or (
                m.get("type") == "request_status"
                and m.get("client_message_id") == message_id
                and m.get("status") == "failed"
            ),
            timeout=60,
        )
        if outcome.get("type") == "response":
            print("LLM reply:", outcome["text"])
            await websocket.send(json.dumps({
                "type": "ack",
                "session_id": session_id,
                "response_id": outcome["response_id"],
            }))
        else:
            print("LLM outcome: FAILED")
            print("user-facing message:", outcome.get("message"))
            print("sanitized category:", outcome.get("failure_category"))

    events = httpx.get(
        f"{BASE}/api/sessions/{session_id}/events",
        params={"limit": 1000}, timeout=10,
    ).json()["events"]
    for event in events:
        if event["type"] in {
            "llm_provider_attempt", "llm_provider_succeeded", "llm_provider_failed",
            "llm_provider_retry", "llm_provider_circuit_open", "llm_fallback",
            "llm_rate_limited", "llm_unavailable", "request_admission_rejected",
        }:
            print(event["type"], event.get("detail"))
    successes = [event for event in events if event["type"] == "llm_provider_succeeded"]
    print("LLM provider used:", successes[-1]["detail"] if successes else "none recorded")
    if outcome.get("type") != "response":
        print("NOT RUN: voice checks skipped because no text response was produced.")
        return 1

    audio = httpx.get(
        f"{BASE}/api/audio/{outcome['response_id']}",
        params={"session_id": session_id}, timeout=60,
    )
    print("TTS status:", audio.status_code, "content-type:", audio.headers.get("content-type"))

    # Prefer a real TTS sample over a synthetic beep: this validates the
    # text-to-speech -> speech-to-text round trip without a microphone.
    if audio.status_code == 200 and audio.headers.get("content-type", "").startswith("audio/"):
        stt_bytes = audio.content
        stt_type = audio.headers["content-type"].split(";", 1)[0]
        stt_name = "speech.mp3" if "mpeg" in stt_type else "speech.wav"
        stt_source = "generated assistant speech"
    else:
        stt_bytes = make_tone_wav()
        stt_type = "audio/wav"
        stt_name = "tone.wav"
        stt_source = "synthetic beep (TTS unavailable)"
    stt = httpx.post(
        f"{BASE}/api/speech/transcribe",
        params={"session_id": session_id},
        files={"audio": (stt_name, stt_bytes, stt_type)},
        timeout=60,
    )
    print("STT source:", stt_source)
    print("STT status:", stt.status_code, "result:", stt.json())
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
