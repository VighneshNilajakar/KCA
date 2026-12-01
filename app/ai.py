"""Provider-independent LLM adapter.

Both configured providers speak the OpenAI-compatible chat-completions API, so
one small httpx client serves them. Gemini is tried first; Groq is used only
for retryable provider/network errors and only when a Groq key is configured.
With no keys configured, the original synthetic responder is used so the
reliability suite runs offline with no paid API access.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, AsyncIterator, Callable, Iterable

import httpx

from .config import Settings

EventSink = Callable[[str, dict[str, Any]], None]

AUTH = "auth"
INVALID_REQUEST = "invalid_request"
RATE_LIMIT = "rate_limit"
TIMEOUT = "timeout"
NETWORK = "network"
UNAVAILABLE = "unavailable"
MALFORMED = "malformed"

RETRYABLE = frozenset({RATE_LIMIT, TIMEOUT, NETWORK, UNAVAILABLE})

SYSTEM_PROMPT = (
    "You are KCA, a friendly conversational assistant. Reply in one to three "
    "short sentences using plain, natural language. Be helpful and concise. "
    "Never mention models, providers, APIs, WebSockets, databases, or any "
    "internal implementation detail. If you do not know something, say so."
)

UNAVAILABLE_REPLY = (
    "I'm having trouble reaching my language service right now. "
    "Please try again in a moment."
)


class ProviderError(Exception):
    def __init__(
        self,
        kind: str,
        provider: str,
        message: str,
        *,
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.provider = provider
        self.message = message
        self.status = status

    @property
    def retryable(self) -> bool:
        return self.kind in RETRYABLE


@dataclass(frozen=True)
class LLMResult:
    text: str
    provider: str
    model: str
    streamed: bool = False


def synthetic_response_text(user_text: str, client_message_id: str) -> str:
    """Original offline responder; keeps the reliability suite self-contained."""
    excerpt = " ".join(user_text.split())[:120]
    return (
        f"Synthetic reply for request {client_message_id[:8]}: "
        f"you said \u201c{excerpt}\u201d."
    )


def build_chat_messages(
    prior_turns: Iterable[dict[str, Any]],
    current_text: str,
    context_turns: int,
) -> list[dict[str, str]]:
    """Build a bounded history from one session only; system text stays separate."""
    messages: list[dict[str, str]] = [{"role": "system", "content": SYSTEM_PROMPT}]
    for turn in list(prior_turns)[-max(1, context_turns) :]:
        user_text = str(turn.get("user_text") or "")[:2000]
        if user_text:
            messages.append({"role": "user", "content": user_text})
        response = turn.get("response") or {}
        reply = str(response.get("text") or "")[:2000]
        if reply:
            messages.append({"role": "assistant", "content": reply})
    messages.append({"role": "user", "content": str(current_text)[:2000]})
    return messages


def _content_from_payload(payload: Any) -> str:
    if not isinstance(payload, dict):
        raise ValueError("completion was not a JSON object")
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ValueError("completion had no choices")
    first = choices[0]
    if not isinstance(first, dict):
        raise ValueError("completion choice was malformed")
    message = first.get("message")
    if not isinstance(message, dict):
        raise ValueError("completion choice had no message")
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict)
        )
    if not isinstance(content, str) or not content.strip():
        raise ValueError("completion content was empty")
    return content.strip()


def _delta_from_chunk(chunk: Any) -> str:
    if not isinstance(chunk, dict):
        raise ValueError("stream chunk was malformed")
    choices = chunk.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        raise ValueError("stream choice was malformed")
    delta = first.get("delta")
    if not isinstance(delta, dict):
        return ""
    content = delta.get("content") or ""
    if isinstance(content, list):
        content = "".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict)
        )
    return str(content)


class OpenAICompatProvider:
    """One chat-completions client, configured for either provider."""

    def __init__(
        self,
        *,
        name: str,
        api_key: str,
        base_url: str,
        model: str,
        timeout: float,
        max_tokens: int,
        stream: bool,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.name = name
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.stream = stream
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=timeout)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _status_error(self, status: int) -> ProviderError:
        if status in (401, 403):
            kind = AUTH
        elif status == 429:
            kind = RATE_LIMIT
        elif status >= 500:
            kind = UNAVAILABLE
        else:
            kind = INVALID_REQUEST
        return ProviderError(
            kind,
            self.name,
            f"provider returned HTTP {status}",
            status=status,
        )

    async def generate(
        self,
        messages: list[dict[str, str]],
        *,
        on_event: EventSink | None = None,
        user_text: str = "",
        client_message_id: str = "",
    ) -> LLMResult:
        del on_event, user_text, client_message_id  # interface compatibility
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self.max_tokens,
            "temperature": 0.6,
        }
        try:
            if self.stream:
                text = await self._generate_stream(url, headers, payload)
                streamed = True
            else:
                response = await self._client.post(
                    url, headers=headers, json=payload, timeout=self.timeout
                )
                response.raise_for_status()
                text = _content_from_payload(response.json())
                streamed = False
        except httpx.TimeoutException as exc:
            raise ProviderError(TIMEOUT, self.name, "request timed out") from exc
        except httpx.HTTPStatusError as exc:
            raise self._status_error(exc.response.status_code) from exc
        except httpx.RequestError as exc:
            raise ProviderError(NETWORK, self.name, "network error") from exc
        except (ValueError, KeyError, TypeError, IndexError, json.JSONDecodeError) as exc:
            raise ProviderError(MALFORMED, self.name, "malformed completion") from exc
        return LLMResult(text=text, provider=self.name, model=self.model, streamed=streamed)

    async def _generate_stream(
        self, url: str, headers: dict[str, str], payload: dict[str, Any]
    ) -> str:
        body = {**payload, "stream": True}
        parts: list[str] = []
        async with self._client.stream(
            "POST", url, headers=headers, json=body, timeout=self.timeout
        ) as response:
            response.raise_for_status()
            content_type = response.headers.get("content-type", "")
            if "text/event-stream" not in content_type:
                return _content_from_payload(json.loads(await response.aread()))
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if not data or data == "[DONE]":
                    continue
                parts.append(_delta_from_chunk(json.loads(data)))
        text = "".join(parts).strip()
        if not text:
            raise ValueError("stream was empty")
        return text


class SyntheticProvider:
    name = "synthetic"
    model = "synthetic"

    async def generate(
        self,
        messages: list[dict[str, str]],
        *,
        on_event: EventSink | None = None,
        user_text: str = "",
        client_message_id: str = "",
    ) -> LLMResult:
        del messages
        if on_event:
            on_event(
                "llm_provider_attempt",
                {"provider": self.name, "model": self.model, "reason": "no_api_key"},
            )
        return LLMResult(
            text=synthetic_response_text(user_text, client_message_id),
            provider=self.name,
            model=self.model,
        )


class FallbackLLM:
    """Gemini first, Groq for retryable failures, synthetic when unconfigured."""

    def __init__(self, providers: list[OpenAICompatProvider]) -> None:
        self.providers = providers

    async def generate(
        self,
        messages: list[dict[str, str]],
        *,
        on_event: EventSink | None = None,
        user_text: str = "",
        client_message_id: str = "",
    ) -> LLMResult:
        def emit(event_type: str, detail: dict[str, Any]) -> None:
            if on_event:
                on_event(event_type, detail)

        if not self.providers:
            emit(
                "llm_fallback",
                {"reason": "no_provider_configured", "provider": "synthetic"},
            )
            return await SyntheticProvider().generate(
                messages,
                on_event=on_event,
                user_text=user_text,
                client_message_id=client_message_id,
            )

        last_error: ProviderError | None = None
        tried: list[str] = []
        for provider in self.providers:
            tried.append(provider.name)
            emit(
                "llm_provider_attempt",
                {"provider": provider.name, "model": provider.model},
            )
            try:
                result = await provider.generate(
                    messages,
                    on_event=on_event,
                    user_text=user_text,
                    client_message_id=client_message_id,
                )
            except ProviderError as exc:
                last_error = exc
                emit(
                    "llm_provider_failed",
                    {
                        "provider": provider.name,
                        "kind": exc.kind,
                        "retryable": exc.retryable,
                        "status": exc.status,
                    },
                )
                if not exc.retryable:
                    break
                continue
            emit(
                "llm_provider_succeeded",
                {
                    "provider": result.provider,
                    "model": result.model,
                    "streamed": result.streamed,
                    "text_len": len(result.text),
                },
            )
            return result
        reason = last_error.kind if last_error else "unknown"
        emit("llm_unavailable", {"reason": reason, "providers_tried": tried})
        return LLMResult(
            text=UNAVAILABLE_REPLY,
            provider="unavailable",
            model="none",
        )

    async def aclose(self) -> None:
        for provider in self.providers:
            await provider.aclose()


def create_llm(settings: Settings, http_client: httpx.AsyncClient | None = None) -> FallbackLLM:
    providers: list[OpenAICompatProvider] = []
    order = ["groq"] if settings.llm_provider == "groq" else ["gemini", "groq"]
    for name in order:
        if name == "gemini" and settings.gemini_api_key:
            providers.append(
                OpenAICompatProvider(
                    name="gemini",
                    api_key=settings.gemini_api_key,
                    base_url=settings.gemini_base_url,
                    model=settings.gemini_model,
                    timeout=settings.llm_timeout_seconds,
                    max_tokens=settings.llm_max_tokens,
                    stream=settings.llm_stream,
                    http_client=http_client,
                )
            )
        elif name == "groq" and settings.groq_api_key:
            providers.append(
                OpenAICompatProvider(
                    name="groq",
                    api_key=settings.groq_api_key,
                    base_url=settings.groq_base_url,
                    model=settings.groq_model,
                    timeout=settings.llm_timeout_seconds,
                    max_tokens=settings.llm_max_tokens,
                    stream=settings.llm_stream,
                    http_client=http_client,
                )
            )
    return FallbackLLM(providers)
