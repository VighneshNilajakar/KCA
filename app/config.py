"""Environment-driven configuration for the AI and voice features.

Secrets are read here only, on the server. The public dictionary returned by
``public_dict`` is safe to send to a browser: it never contains keys.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


def load_env_file(path: Path = ENV_FILE) -> None:
    """Load simple KEY=VALUE entries from .env into the server environment.

    Real environment variables take precedence. Values are never logged.
    """
    try:
        if not path.is_file() or path.stat().st_size > 64 * 1024:
            return
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if not key or key in os.environ:
            continue
        quoted = len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'"
        if not quoted and " #" in value:
            value = value.split(" #", 1)[0].strip()
        if quoted:
            value = value[1:-1]
        os.environ[key] = value


load_env_file()


def _get(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _get_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _get_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, min(maximum, value))


def _get_float(name: str, default: float, *, minimum: float, maximum: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(minimum, min(maximum, value))


@dataclass(frozen=True)
class Settings:
    llm_provider: str = "gemini"
    gemini_api_key: str = ""
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_alt_model: str = ""
    groq_api_key: str = ""
    groq_base_url: str = "https://api.groq.com/openai/v1"
    groq_model: str = "openai/gpt-oss-20b"
    llm_timeout_seconds: float = 20.0
    llm_max_tokens: int = 300
    llm_context_turns: int = 8
    llm_stream: bool = True
    llm_max_retries: int = 1
    llm_retry_base_seconds: float = 0.25
    llm_retry_max_seconds: float = 2.0
    llm_retry_jitter_seconds: float = 0.25
    llm_budget_seconds: float = 30.0
    llm_circuit_failure_threshold: int = 3
    llm_circuit_cooldown_seconds: float = 60.0
    llm_daily_quota_cooldown_seconds: float = 300.0

    rate_limit_window_seconds: float = 60.0
    messages_per_session: int = 5
    messages_per_ip: int = 10
    stt_per_session: int = 5
    stt_per_ip: int = 5
    tts_per_session: int = 10
    tts_per_ip: int = 10
    provisional_per_session: int = 60
    provisional_per_ip: int = 120
    ws_handshakes_per_ip: int = 30
    ws_connections_per_ip: int = 3
    ws_connections_per_session: int = 3
    pending_per_session: int = 2
    pending_global: int = 20
    trust_proxy_headers: bool = False

    stt_enabled: bool = True
    groq_stt_base_url: str = "https://api.groq.com/openai/v1"
    groq_stt_model: str = "whisper-large-v3-turbo"
    max_audio_bytes: int = 10 * 1024 * 1024
    max_recording_seconds: int = 30

    tts_enabled: bool = True
    groq_tts_base_url: str = "https://api.groq.com/openai/v1"
    groq_tts_model: str = "canopylabs/orpheus-v1-english"
    groq_tts_voice: str = "Ava"
    groq_tts_format: str = "mp3"
    tts_timeout_seconds: float = 25.0

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            llm_provider=_get("LLM_PROVIDER", "gemini").lower(),
            gemini_api_key=_get("GEMINI_API_KEY"),
            gemini_base_url=_get(
                "GEMINI_BASE_URL",
                "https://generativelanguage.googleapis.com/v1beta/openai",
            ),
            gemini_model=_get("GEMINI_MODEL", "gemini-3.5-flash-lite"),
            gemini_alt_model=_get("GEMINI_ALT_MODEL"),
            groq_api_key=_get("GROQ_API_KEY"),
            groq_base_url=_get("GROQ_BASE_URL", "https://api.groq.com/openai/v1"),
            groq_model=_get("GROQ_MODEL", "openai/gpt-oss-20b"),
            llm_timeout_seconds=_get_float(
                "LLM_TIMEOUT_SECONDS", 20.0, minimum=1.0, maximum=120.0
            ),
            llm_max_tokens=_get_int(
                "LLM_MAX_TOKENS", 300, minimum=32, maximum=2000
            ),
            llm_context_turns=_get_int(
                "LLM_CONTEXT_TURNS", 8, minimum=1, maximum=40
            ),
            llm_stream=_get_bool("LLM_STREAM", True),
            llm_max_retries=_get_int("LLM_MAX_RETRIES", 1, minimum=0, maximum=3),
            llm_retry_base_seconds=_get_float(
                "LLM_RETRY_BASE_SECONDS", 0.25, minimum=0.0, maximum=10.0
            ),
            llm_retry_max_seconds=_get_float(
                "LLM_RETRY_MAX_SECONDS", 2.0, minimum=0.0, maximum=30.0
            ),
            llm_retry_jitter_seconds=_get_float(
                "LLM_RETRY_JITTER_SECONDS", 0.25, minimum=0.0, maximum=5.0
            ),
            llm_budget_seconds=_get_float(
                "LLM_BUDGET_SECONDS", 30.0, minimum=2.0, maximum=180.0
            ),
            llm_circuit_failure_threshold=_get_int(
                "LLM_CIRCUIT_FAILURE_THRESHOLD", 3, minimum=1, maximum=20
            ),
            llm_circuit_cooldown_seconds=_get_float(
                "LLM_CIRCUIT_COOLDOWN_SECONDS", 60.0, minimum=1.0, maximum=86400.0
            ),
            llm_daily_quota_cooldown_seconds=_get_float(
                "LLM_DAILY_QUOTA_COOLDOWN_SECONDS", 300.0, minimum=30.0, maximum=86400.0
            ),
            rate_limit_window_seconds=_get_float(
                "RATE_LIMIT_WINDOW_SECONDS", 60.0, minimum=1.0, maximum=3600.0
            ),
            messages_per_session=_get_int("MESSAGES_PER_SESSION", 5, minimum=1, maximum=1000),
            messages_per_ip=_get_int("MESSAGES_PER_IP", 10, minimum=1, maximum=1000),
            stt_per_session=_get_int("STT_PER_SESSION", 5, minimum=1, maximum=1000),
            stt_per_ip=_get_int("STT_PER_IP", 5, minimum=1, maximum=1000),
            tts_per_session=_get_int("TTS_PER_SESSION", 10, minimum=1, maximum=1000),
            tts_per_ip=_get_int("TTS_PER_IP", 10, minimum=1, maximum=1000),
            provisional_per_session=_get_int(
                "PROVISIONAL_PER_SESSION", 60, minimum=1, maximum=10000
            ),
            provisional_per_ip=_get_int(
                "PROVISIONAL_PER_IP", 120, minimum=1, maximum=10000
            ),
            ws_handshakes_per_ip=_get_int(
                "WS_HANDSHAKES_PER_IP", 30, minimum=1, maximum=1000
            ),
            ws_connections_per_ip=_get_int(
                "WS_CONNECTIONS_PER_IP", 3, minimum=1, maximum=1000
            ),
            ws_connections_per_session=_get_int(
                "WS_CONNECTIONS_PER_SESSION", 3, minimum=1, maximum=1000
            ),
            pending_per_session=_get_int("PENDING_PER_SESSION", 2, minimum=1, maximum=1000),
            pending_global=_get_int("PENDING_GLOBAL", 20, minimum=1, maximum=10000),
            trust_proxy_headers=_get_bool("TRUST_PROXY_HEADERS", False),
            stt_enabled=_get_bool("STT_ENABLED", True),
            groq_stt_base_url=_get(
                "GROQ_STT_BASE_URL", "https://api.groq.com/openai/v1"
            ),
            groq_stt_model=_get("GROQ_STT_MODEL", "whisper-large-v3-turbo"),
            max_audio_bytes=_get_int(
                "MAX_AUDIO_BYTES", 10 * 1024 * 1024,
                minimum=1024, maximum=50 * 1024 * 1024,
            ),
            max_recording_seconds=_get_int(
                "MAX_RECORDING_SECONDS", 30, minimum=5, maximum=120
            ),
            tts_enabled=_get_bool("TTS_ENABLED", True),
            groq_tts_base_url=_get(
                "GROQ_TTS_BASE_URL", "https://api.groq.com/openai/v1"
            ),
            groq_tts_model=_get(
                "GROQ_TTS_MODEL", "canopylabs/orpheus-v1-english"
            ),
            groq_tts_voice=_get("GROQ_TTS_VOICE", "Ava"),
            groq_tts_format=_get("GROQ_TTS_FORMAT", "mp3"),
            tts_timeout_seconds=_get_float(
                "TTS_TIMEOUT_SECONDS", 25.0, minimum=1.0, maximum=120.0
            ),
        )

    def with_overrides(self, **changes: object) -> "Settings":
        return replace(self, **changes)  # type: ignore[arg-type]

    def public_dict(self) -> dict[str, object]:
        return {
            "llm_mode": "real" if (self.gemini_api_key or self.groq_api_key) else "synthetic",
            "llm_primary": self.llm_provider,
            "llm_model": self.gemini_model if self.llm_provider != "groq" else self.groq_model,
            "llm_fallback_model": (
                self.groq_model if self.llm_provider != "groq" else self.gemini_model
            ),
            "stt_enabled": self.stt_enabled,
            "stt_available": bool(self.stt_enabled and self.groq_api_key),
            "stt_model": self.groq_stt_model,
            "tts_enabled": self.tts_enabled,
            "tts_available": bool(self.tts_enabled and self.groq_api_key),
            "tts_model": self.groq_tts_model,
            "max_audio_bytes": self.max_audio_bytes,
            "max_recording_seconds": self.max_recording_seconds,
        }
