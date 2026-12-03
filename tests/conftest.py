from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn

from app.config import Settings
from app.main import create_app

from helpers import LiveServer


def relaxed_limits(settings: Settings) -> Settings:
    """Keep production-style limits out of the reliability regression suite."""
    return settings.with_overrides(
        messages_per_session=10_000,
        messages_per_ip=10_000,
        stt_per_session=10_000,
        stt_per_ip=10_000,
        tts_per_session=10_000,
        tts_per_ip=10_000,
        provisional_per_session=100_000,
        provisional_per_ip=100_000,
        ws_handshakes_per_ip=10_000,
        ws_connections_per_ip=100,
        ws_connections_per_session=100,
        pending_per_session=100,
        pending_global=1000,
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def start_server(app, db_path: Path) -> LiveServer:
    """Start a real Uvicorn server in a daemon thread for protocol tests."""
    port = _free_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
        lifespan="on",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="kca-test-server", daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 15
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            response = httpx.get(f"{base_url}/api/health", timeout=0.5)
            if response.status_code == 200:
                break
        except Exception as exc:  # server not up yet
            last_error = exc
        time.sleep(0.05)
    else:
        server.should_exit = True
        thread.join(timeout=5)
        raise RuntimeError(f"test server did not start: {last_error}")

    server_handle = (server, thread)

    class ManagedServer(LiveServer):
        def stop(self) -> None:
            server_handle[0].should_exit = True
            server_handle[1].join(timeout=10)

    return ManagedServer(
        base_url=base_url,
        ws_url=f"ws://127.0.0.1:{port}/ws",
        db_path=Path(db_path),
    )


@pytest.fixture(scope="session")
def live_server(tmp_path_factory: pytest.TempPathFactory) -> LiveServer:
    db_path = tmp_path_factory.mktemp("kca-db") / "test.db"
    offline = relaxed_limits(
        Settings.from_env().with_overrides(gemini_api_key="", groq_api_key="")
    )
    app = create_app(db_path, settings=offline)
    server = start_server(app, db_path)
    try:
        yield server
    finally:
        server.stop()  # type: ignore[attr-defined]
