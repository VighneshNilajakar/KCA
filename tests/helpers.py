from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Callable

import httpx
from websockets.asyncio.client import connect as ws_connect


@dataclass
class LiveServer:
    base_url: str
    ws_url: str
    db_path: Path


def get_state(server: LiveServer, session_id: str) -> dict[str, Any]:
    response = httpx.get(
        f"{server.base_url}/api/sessions/{session_id}/state", timeout=5
    )
    response.raise_for_status()
    return response.json()


def get_events(server: LiveServer, session_id: str) -> list[dict[str, Any]]:
    response = httpx.get(
        f"{server.base_url}/api/sessions/{session_id}/events",
        params={"limit": 1000},
        timeout=5,
    )
    response.raise_for_status()
    return response.json()["events"]


def wait_for_state(
    server: LiveServer,
    session_id: str,
    predicate: Callable[[dict[str, Any]], bool],
    timeout: float = 8.0,
    interval: float = 0.05,
) -> dict[str, Any]:
    deadline = time.time() + timeout
    last: dict[str, Any] | None = None
    while time.time() < deadline:
        last = get_state(server, session_id)
        if predicate(last):
            return last
        time.sleep(interval)
    raise AssertionError(f"state predicate not met within {timeout}s: {last}")


def wait_for_event_type(
    server: LiveServer,
    session_id: str,
    event_type: str,
    count: int = 1,
    timeout: float = 8.0,
) -> dict[str, Any]:
    return wait_for_state(
        server,
        session_id,
        lambda state: sum(
            1 for event in state["events"] if event["type"] == event_type
        )
        >= count,
        timeout=timeout,
    )


class WSClient:
    def __init__(self, websocket: Any):
        self.websocket = websocket

    async def send(self, message_type: str, **fields: Any) -> None:
        payload = {"type": message_type, **fields}
        await self.websocket.send(json.dumps(payload))

    async def recv(self, timeout: float = 6.0) -> dict[str, Any]:
        raw = await asyncio.wait_for(self.websocket.recv(), timeout=timeout)
        return json.loads(raw)

    async def recv_until(
        self,
        predicate: Callable[[dict[str, Any]], bool],
        timeout: float = 8.0,
    ) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError("expected message was not received")
            message = await self.recv(timeout=remaining)
            if predicate(message):
                return message


@asynccontextmanager
async def connect_client(
    server: LiveServer, session_id: str
) -> AsyncIterator[tuple[WSClient, dict[str, Any]]]:
    websocket = await ws_connect(
        server.ws_url,
        open_timeout=5,
        close_timeout=5,
        max_size=2 * 1024 * 1024,
    )
    client = WSClient(websocket)
    try:
        await client.send("hello", session_id=session_id)
        state = await client.recv_until(
            lambda message: message.get("type") == "session_state"
        )
        yield client, state
    finally:
        await websocket.close()


async def submit_and_wait(
    client: WSClient,
    session_id: str,
    message_id: str,
    text: str,
    *,
    delay_ms: int = 0,
    acknowledge: bool = True,
    timeout: float = 8.0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    await client.send(
        "submit_message",
        session_id=session_id,
        message_id=message_id,
        text=text,
        delay_ms=delay_ms,
    )
    accepted = await client.recv_until(
        lambda message: message.get("type") == "message_accepted"
        and message.get("turn", {}).get("client_message_id") == message_id,
        timeout=timeout,
    )
    response = await client.recv_until(
        lambda message: message.get("type") == "response"
        and message.get("client_message_id") == message_id,
        timeout=timeout,
    )
    if acknowledge:
        await client.send(
            "ack", session_id=session_id, response_id=response["response_id"]
        )
        await client.recv_until(
            lambda message: message.get("type") == "ack_confirmed"
            and message.get("response_id") == response["response_id"],
            timeout=timeout,
        )
    return accepted, response


async def finalize_and_wait(
    client: WSClient,
    session_id: str,
    turn_id: str,
    text: str,
    *,
    delay_ms: int = 0,
    acknowledge: bool = True,
    timeout: float = 8.0,
) -> tuple[dict[str, Any], dict[str, Any]]:
    await client.send(
        "finalize_transcript",
        session_id=session_id,
        turn_id=turn_id,
        text=text,
        delay_ms=delay_ms,
    )
    accepted = await client.recv_until(
        lambda message: message.get("type") == "message_accepted"
        and message.get("turn", {}).get("client_message_id") == turn_id,
        timeout=timeout,
    )
    response = await client.recv_until(
        lambda message: message.get("type") == "response"
        and message.get("client_message_id") == turn_id,
        timeout=timeout,
    )
    if acknowledge:
        await client.send(
            "ack", session_id=session_id, response_id=response["response_id"]
        )
        await client.recv_until(
            lambda message: message.get("type") == "ack_confirmed"
            and message.get("response_id") == response["response_id"],
            timeout=timeout,
        )
    return accepted, response


def unique_session(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def new_id() -> str:
    return str(uuid.uuid4())
