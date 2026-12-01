"""Mocked tests for the provider-independent LLM adapter (no paid API access)."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable

import httpx

from app.ai import (
    AUTH,
    MALFORMED,
    NETWORK,
    RATE_LIMIT,
    TIMEOUT,
    FallbackLLM,
    OpenAICompatProvider,
    ProviderError,
    build_chat_messages,
    create_llm,
)
from app.config import Settings


class FakeProvider:
    def __init__(self, name: str, error: ProviderError | None = None) -> None:
        self.name = name
        self.model = f"{name}-model"
        self.error = error
        self.calls: list[list[dict[str, str]]] = []

    async def generate(self, messages, **kwargs):
        self.calls.append(messages)
        if self.error:
            raise self.error
        from app.ai import LLMResult

        return LLMResult(text=f"hello from {self.name}", provider=self.name, model=self.model)


def run(coro):
    return asyncio.run(coro)


def test_gemini_success_logs_attempt():
    gemini = FakeProvider("gemini")
    llm = FallbackLLM([gemini])  # type: ignore[list-item]
    events: list[tuple[str, dict[str, Any]]] = []

    result = run(
        llm.generate(
            [{"role": "user", "content": "hi"}],
            on_event=lambda kind, detail: events.append((kind, detail)),
        )
    )

    assert result.provider == "gemini"
    assert result.text == "hello from gemini"
    assert [kind for kind, _ in events] == [
        "llm_provider_attempt", "llm_provider_succeeded"
    ]


def test_gemini_provider_error_falls_back_to_groq():
    gemini = FakeProvider(
        "gemini", ProviderError(NETWORK, "gemini", "network error")
    )
    groq = FakeProvider("groq")
    llm = FallbackLLM([gemini, groq])  # type: ignore[list-item]
    events: list[tuple[str, dict[str, Any]]] = []

    result = run(
        llm.generate(
            [{"role": "user", "content": "hi"}],
            on_event=lambda kind, detail: events.append((kind, detail)),
        )
    )

    assert result.provider == "groq"
    assert len(groq.calls) == 1
    failed = [detail for kind, detail in events if kind == "llm_provider_failed"]
    assert failed[0]["kind"] == NETWORK and failed[0]["retryable"] is True


def test_auth_error_is_not_silently_fallen_back():
    gemini = FakeProvider("gemini", ProviderError(AUTH, "gemini", "bad key", status=401))
    groq = FakeProvider("groq")
    llm = FallbackLLM([gemini, groq])  # type: ignore[list-item]
    events: list[tuple[str, dict[str, Any]]] = []

    result = run(
        llm.generate(
            [{"role": "user", "content": "hi"}],
            on_event=lambda kind, detail: events.append((kind, detail)),
        )
    )

    assert len(groq.calls) == 0
    assert result.provider == "unavailable"
    failed = [detail for kind, detail in events if kind == "llm_provider_failed"][0]
    assert failed["kind"] == AUTH and failed["retryable"] is False
    assert any(kind == "llm_unavailable" for kind, _ in events)


def test_malformed_response_is_recorded_without_fallback():
    gemini = FakeProvider(
        "gemini", ProviderError(MALFORMED, "gemini", "malformed completion")
    )
    groq = FakeProvider("groq")
    llm = FallbackLLM([gemini, groq])  # type: ignore[list-item]
    events: list[tuple[str, dict[str, Any]]] = []

    run(
        llm.generate(
            [{"role": "user", "content": "hi"}],
            on_event=lambda kind, detail: events.append((kind, detail)),
        )
    )

    assert len(groq.calls) == 0
    failed = [detail for kind, detail in events if kind == "llm_provider_failed"][0]
    assert failed["kind"] == MALFORMED


def test_both_providers_unavailable_returns_friendly_reply():
    error = ProviderError(TIMEOUT, "gemini", "timeout")
    gemini = FakeProvider("gemini", error)
    groq = FakeProvider("groq", error)
    llm = FallbackLLM([gemini, groq])  # type: ignore[list-item]

    result = run(llm.generate([{"role": "user", "content": "hi"}]))

    assert result.provider == "unavailable"
    assert "trouble reaching" in result.text.lower()


def test_missing_keys_use_synthetic_responder():
    settings = Settings.from_env().with_overrides(gemini_api_key="", groq_api_key="")
    llm = create_llm(settings)
    events: list[tuple[str, dict[str, Any]]] = []
    result = run(
        llm.generate(
            [{"role": "user", "content": "hello there"}],
            on_event=lambda kind, detail: events.append((kind, detail)),
            user_text="hello there",
            client_message_id="abcdefgh12345678",
        )
    )
    assert result.provider == "synthetic"
    assert "abcdefgh" in result.text and "hello there" in result.text
    assert any(kind == "llm_fallback" for kind, _ in events)


def _provider(
    handler: Callable[[httpx.Request], httpx.Response], *, stream: bool = False
) -> OpenAICompatProvider:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpenAICompatProvider(
        name="gemini",
        api_key="test-key-not-real",
        base_url="https://example.invalid/v1",
        model="test-model",
        timeout=2.0,
        max_tokens=50,
        stream=stream,
        http_client=client,
    )


def test_http_429_is_rate_limit_and_401_is_auth():
    def rate_limited(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "slow down"})

    provider = _provider(rate_limited)
    try:
        try:
            run(provider.generate([{"role": "user", "content": "hi"}]))
        except ProviderError as exc:
            assert exc.kind == RATE_LIMIT and exc.retryable is True
        else:
            raise AssertionError("expected rate limit error")
    finally:
        run(provider.aclose())

    def unauthorized(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "bad key"})

    provider = _provider(unauthorized)
    try:
        try:
            run(provider.generate([{"role": "user", "content": "hi"}]))
        except ProviderError as exc:
            assert exc.kind == AUTH and exc.retryable is False
        else:
            raise AssertionError("expected auth error")
    finally:
        run(provider.aclose())


def test_streaming_completion_accumulates_delta_text():
    sse = (
        b'data: {"choices":[{"delta":{"content":"Hello "}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"there."}}]}\n\n'
        b"data: [DONE]\n\n"
    )

    def stream_handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["stream"] is True
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        )

    provider = _provider(stream_handler, stream=True)
    try:
        result = run(provider.generate([{"role": "user", "content": "hi"}]))
        assert result.text == "Hello there."
        assert result.streamed is True
    finally:
        run(provider.aclose())


def test_context_is_bounded_and_session_isolated():
    turns = [
        {
            "user_text": f"session A message {index}",
            "response": {"text": f"session A reply {index}"},
        }
        for index in range(5)
    ]
    messages = build_chat_messages(turns, "current question", 2)
    assert messages[0]["role"] == "system"
    assert messages[-1] == {"role": "user", "content": "current question"}
    assert "session A message 4" in [item["content"] for item in messages]
    assert "session A message 0" not in [item["content"] for item in messages]
    assert "session B" not in json.dumps(messages)
