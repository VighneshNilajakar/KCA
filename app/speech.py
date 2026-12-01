"""Groq speech-to-text and text-to-speech clients.

Raw audio is never written to disk and is never logged. Provider errors are
converted into short, friendly messages without exposing keys or audio data.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from .config import Settings

ALLOWED_AUDIO_TYPES = frozenset(
    {
        "audio/webm",
        "audio/ogg",
        "audio/mp4",
        "audio/mpeg",
        "audio/mp3",
        "audio/wav",
        "audio/x-wav",
        "audio/aac",
        "audio/3gpp",
        "audio/4gpp",
        "audio/flac",
    }
)


class SpeechError(Exception):
    def __init__(self, code: str, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def validate_upload(data: bytes, content_type: str, max_bytes: int) -> None:
    """Validate audio before any provider call, regardless of provider implementation."""
    base_type = (content_type or "").split(";", 1)[0].strip().lower()
    if base_type not in ALLOWED_AUDIO_TYPES:
        raise SpeechError(
            "unsupported_audio_type",
            "That recording format is not supported. Please try again.",
        )
    if not data:
        raise SpeechError("empty_audio", "No audio was recorded. Please try again.")
    if len(data) > max_bytes:
        raise SpeechError(
            "audio_too_large",
            "The recording is too long. Please keep it under 30 seconds.",
        )


@dataclass(frozen=True)
class TranscribeResult:
    status: str
    text: str
    method: str
    error: str | None = None
    error_code: str | None = None


@dataclass(frozen=True)
class AudioResult:
    content: bytes
    content_type: str
    format: str
    provider: str = "groq"


class SpeechService:
    def __init__(
        self, settings: Settings, http_client: httpx.AsyncClient | None = None
    ) -> None:
        self.settings = settings
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=settings.tts_timeout_seconds)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    @property
    def stt_available(self) -> bool:
        return self.settings.stt_enabled and bool(self.settings.groq_api_key)

    @property
    def tts_available(self) -> bool:
        return self.settings.tts_enabled and bool(self.settings.groq_api_key)

    @staticmethod
    def validate_upload(data: bytes, content_type: str, max_bytes: int) -> None:
        validate_upload(data, content_type, max_bytes)

    async def transcribe(
        self, data: bytes, content_type: str, filename: str = "recording.webm"
    ) -> TranscribeResult:
        if not self.settings.stt_enabled:
            return TranscribeResult(
                status="error",
                text="",
                method="none",
                error="Speech transcription is turned off on this server.",
                error_code="stt_disabled",
            )
        if not self.settings.groq_api_key:
            return TranscribeResult(
                status="error",
                text="",
                method="browser",
                error="Server transcription is not configured; using browser speech if available.",
                error_code="provider_unavailable",
            )
        try:
            self.validate_upload(data, content_type, self.settings.max_audio_bytes)
        except SpeechError as exc:
            return TranscribeResult(
                status="error",
                text="",
                method="groq_whisper",
                error=exc.message,
                error_code=exc.code,
            )

        url = f"{self.settings.groq_stt_base_url.rstrip('/')}/audio/transcriptions"
        headers = {"Authorization": f"Bearer {self.settings.groq_api_key}"}
        files = {"file": (filename or "recording.webm", data, content_type)}
        form = {"model": self.settings.groq_stt_model}
        try:
            response = await self._client.post(
                url, headers=headers, data=form, files=files, timeout=self.timeout
            )
            response.raise_for_status()
            payload = response.json()
            text = payload.get("text") if isinstance(payload, dict) else None
            if not isinstance(text, str) or not text.strip():
                raise ValueError("empty transcript")
        except httpx.TimeoutException:
            return TranscribeResult(
                status="error",
                text="",
                method="groq_whisper",
                error="Transcription took too long. Please try again.",
                error_code="timeout",
            )
        except httpx.HTTPStatusError as exc:
            code = "rate_limit" if exc.response.status_code == 429 else "provider_error"
            message = (
                "The speech service is busy. Please try again shortly."
                if code == "rate_limit"
                else "Transcription is unavailable right now. You can type instead."
            )
            return TranscribeResult(
                status="error", text="", method="groq_whisper",
                error=message, error_code=code,
            )
        except (httpx.RequestError, ValueError, KeyError, TypeError):
            return TranscribeResult(
                status="error",
                text="",
                method="groq_whisper",
                error="Transcription did not succeed. You can type instead.",
                error_code="transcription_failed",
            )
        return TranscribeResult(
            status="ok", text=text.strip(), method="groq_whisper"
        )

    async def synthesize(self, text: str, response_id: str) -> AudioResult:
        del response_id  # cache key is handled by the application
        if not self.settings.tts_enabled or not self.settings.groq_api_key:
            raise SpeechError("tts_unavailable", "Speech output is not configured.")
        url = f"{self.settings.groq_tts_base_url.rstrip('/')}/audio/speech"
        headers = {"Authorization": f"Bearer {self.settings.groq_api_key}"}
        payload = {
            "model": self.settings.groq_tts_model,
            "input": text[:2000],
            "voice": self.settings.groq_tts_voice,
            "response_format": self.settings.groq_tts_format,
        }
        try:
            response = await self._client.post(
                url, headers=headers, json=payload, timeout=self.timeout
            )
            response.raise_for_status()
            content = response.content
        except httpx.TimeoutException as exc:
            raise SpeechError("tts_timeout", "Speech generation timed out.") from exc
        except httpx.HTTPStatusError as exc:
            code = "tts_rate_limit" if exc.response.status_code == 429 else "tts_provider_error"
            raise SpeechError(
                code,
                "Speech generation is unavailable right now.",
                status=exc.response.status_code,
            ) from exc
        except httpx.RequestError as exc:
            raise SpeechError("tts_network", "Speech generation could not be reached.") from exc
        if not content:
            raise SpeechError("tts_empty", "Speech generation returned no audio.")
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip()
        if not content_type.startswith("audio/"):
            content_type = {
                "mp3": "audio/mpeg",
                "wav": "audio/wav",
                "ogg": "audio/ogg",
                "flac": "audio/flac",
                "aac": "audio/aac",
                "pcm": "audio/L16",
            }.get(self.settings.groq_tts_format, "audio/mpeg")
        return AudioResult(
            content=content,
            content_type=content_type,
            format=self.settings.groq_tts_format,
        )

    @property
    def timeout(self) -> float:
        return self.settings.tts_timeout_seconds
