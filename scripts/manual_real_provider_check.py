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
    print("health:", health)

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
        response = await recv_until(
            websocket,
            lambda m: m.get("type") == "response"
            and m.get("client_message_id") == message_id,
            timeout=60,
        )
        print("LLM reply:", response["text"])
        await websocket.send(json.dumps({
            "type": "ack",
            "session_id": session_id,
            "response_id": response["response_id"],
        }))

    events = httpx.get(
        f"{BASE}/api/sessions/{session_id}/events",
        params={"limit": 1000}, timeout=10,
    ).json()["events"]
    successes = [event for event in events if event["type"] == "llm_provider_succeeded"]
    print("LLM provider used:", successes[-1]["detail"] if successes else "none recorded")

    audio = httpx.get(
        f"{BASE}/api/audio/{response['response_id']}",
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
