"""Deterministic, mocked tests for provider classification, retry and fallback."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable

import httpx

from app.ai import (
    AUTH,
    MALFORMED,
    NOT_FOUND,
    PERMISSION,
    RATE_LIMIT,
    FallbackLLM,
    OpenAICompatProvider,
    ProviderError,
    create_llm,
    parse_provider_error,
)
from app.config import Settings


def run(coro):
    return asyncio.run(coro)


class SequenceProvider:
    def __init__(self, name: str, outcomes: list[Exception | str]) -> None:
        self.name = name
        self.model = f"{name}-model"
        self.outcomes = list(outcomes)
        self.calls = 0

    async def generate(self, messages, **kwargs):
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        if isinstance(outcome, Exception):
            raise outcome
        from app.ai import LLMResult

        return LLMResult(text=f"reply-{self.name}-{self.calls}", provider=self.name, model=self.model)


def settings_with(**changes: Any) -> Settings:
    return Settings().with_overrides(**changes)


def orchestrator(providers, settings=None, sleeps=None, now=None):
    sleeps = sleeps if sleeps is not None else []
    now = now if now is not None else [0.0]

    async def no_sleep(delay: float) -> None:
        sleeps.append(delay)

    llm = FallbackLLM(
        providers,
        settings or settings_with(llm_max_retries=1, llm_budget_seconds=10.0),
        sleep=no_sleep,
        rng=lambda: 0.0,
        clock=lambda: now[0],
    )
    return llm, sleeps, now


def _provider(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    name: str = "gemini",
    model: str = "gemini-3.5-flash-lite",
    stream: bool = False,
) -> OpenAICompatProvider:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpenAICompatProvider(
        name=name,
        api_key="test-key-not-real",
        base_url="https://example.invalid/v1",
        model=model,
        timeout=2.0,
        max_tokens=120,
        stream=stream,
        http_client=client,
    )


def _completion(text: str = "Hello there.") -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"role": "assistant", "content": text}}]},
    )


def test_default_gemini_model_is_current_and_env_configurable(monkeypatch):
    assert Settings().gemini_model == "gemini-3.5-flash-lite"
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.8-flash")
    assert Settings.from_env().gemini_model == "gemini-3.8-flash"
    monkeypatch.delenv("GEMINI_MODEL")


def test_empty_completion_is_not_treated_as_success():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "   "}}]}
        )

    provider = _provider(handler)
    groq = SequenceProvider("groq", [])
    llm, _, _ = orchestrator([provider, groq])
    try:
        result = run(llm.generate([{"role": "user", "content": "hi"}]))
        assert result.failed is True
        assert groq.calls == 0
    finally:
        run(provider.aclose())


def test_gemini_3_5_payload_omits_custom_sampling():
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return _completion()

    provider = _provider(handler)
    try:
        result = run(provider.generate([{"role": "user", "content": "hi"}]))
        assert result.text == "Hello there."
        assert seen["model"] == "gemini-3.5-flash-lite"
        assert "temperature" not in seen
        assert seen["max_tokens"] == 120
    finally:
        run(provider.aclose())


def test_gemini_2_5_payload_keeps_sampling_and_configured_model():
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        return _completion()

    provider = _provider(handler, model="gemini-2.5-flash")
    try:
        run(provider.generate([{"role": "user", "content": "hi"}]))
        assert seen["model"] == "gemini-2.5-flash"
        assert seen["temperature"] == 0.6
    finally:
        run(provider.aclose())


def test_short_rpm_429_retries_once_then_succeeds():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "1"},
                json={
                    "error": {
                        "message": "Resource exhausted: requests per minute limit",
                        "details": [{"@type": "RetryInfo", "retryDelay": "2s"}],
                    }
                },
            )
        return _completion("after retry")

    gemini = _provider(handler)
    groq = SequenceProvider("groq", [])
    events: list[tuple[str, dict[str, Any]]] = []
    llm, sleeps, _ = orchestrator([gemini, groq])
    try:
        result = run(
            llm.generate(
                [{"role": "user", "content": "hi"}],
                on_event=lambda kind, detail: events.append((kind, detail)),
            )
        )
        assert result.provider == "gemini" and result.text == "after retry"
        assert len(calls) == 2 and groq.calls == 0
        assert any(kind == "llm_provider_retry" for kind, _ in events)
        rate = [d for k, d in events if k == "llm_rate_limited"]
        assert rate and rate[0]["quota_category"] == "rpm"
        assert sleeps and sleeps[0] <= 2.0  # capped by llm_retry_max_seconds
    finally:
        run(gemini.aclose())


def test_daily_quota_429_skips_same_provider_retry_and_uses_groq():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(
            429,
            json={
                "error": {
                    "message": "Quota exceeded: requests per day limit for this project",
                    "details": [
                        {"@type": "ErrorInfo", "reason": "RATE_LIMIT_EXHAUSTED"}
                    ],
                }
            },
        )

    gemini = _provider(handler)
    groq = SequenceProvider("groq", [])
    events: list[tuple[str, dict[str, Any]]] = []
    llm, sleeps, _ = orchestrator([gemini, groq])
    try:
        result = run(
            llm.generate(
                [{"role": "user", "content": "hi"}],
                on_event=lambda kind, detail: events.append((kind, detail)),
            )
        )
        assert result.provider == "groq"
        assert len(calls) == 1 and sleeps == []
        rate = [d for k, d in events if k == "llm_rate_limited"]
        assert rate and rate[0]["quota_category"] == "rpd"
        assert any(k == "llm_fallback" for k, _ in events)
    finally:
        run(gemini.aclose())


def test_503_retries_then_falls_back_when_both_attempts_fail():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "temporarily unavailable"}})

    gemini = _provider(handler)
    groq = SequenceProvider("groq", [])
    llm, sleeps, _ = orchestrator([gemini, groq], settings_with(llm_max_retries=1))
    try:
        result = run(llm.generate([{"role": "user", "content": "hi"}]))
        assert result.provider == "groq"
        assert len(sleeps) == 1
    finally:
        run(gemini.aclose())


def test_auth_and_permission_errors_stop_fallback_without_retry():
    for status in (401, 403):
        def handler(request: httpx.Request, status=status) -> httpx.Response:
            return httpx.Response(status, json={"error": {"message": "rejected"}})

        gemini = _provider(handler)
        groq = SequenceProvider("groq", [])
        llm, sleeps, _ = orchestrator([gemini, groq])
        try:
            result = run(llm.generate([{"role": "user", "content": "hi"}]))
            assert groq.calls == 0
            assert sleeps == []
            assert result.failed is True
        finally:
            run(gemini.aclose())


def test_invalid_model_404_falls_back_without_retry():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(404, json={"error": {"message": "model not found"}})

    gemini = _provider(handler)
    groq = SequenceProvider("groq", [])
    llm, sleeps, _ = orchestrator([gemini, groq])
    try:
        result = run(llm.generate([{"role": "user", "content": "hi"}]))
        assert result.provider == "groq"
        assert len(calls) == 1 and sleeps == []
    finally:
        run(gemini.aclose())


def test_400_request_error_falls_back_without_retry():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(400, json={"error": {"message": "unsupported parameter"}})

    gemini = _provider(handler)
    groq = SequenceProvider("groq", [])
    llm, sleeps, _ = orchestrator([gemini, groq])
    try:
        result = run(llm.generate([{"role": "user", "content": "hi"}]))
        assert result.provider == "groq"
        assert len(calls) == 1 and sleeps == []
    finally:
        run(gemini.aclose())


def test_timeout_and_network_errors_are_retryable():
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    gemini = _provider(timeout_handler)
    groq = SequenceProvider("groq", [])
    llm, sleeps, _ = orchestrator([gemini, groq])
    try:
        result = run(llm.generate([{"role": "user", "content": "hi"}]))
        assert result.provider == "groq" and len(sleeps) == 1
    finally:
        run(gemini.aclose())


def test_malformed_json_and_incomplete_stream_do_not_persist_partial_text():
    def bad_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"{not json", headers={"content-type": "application/json"})

    gemini = _provider(bad_json)
    groq = SequenceProvider("groq", [])
    llm, _, _ = orchestrator([gemini, groq])
    try:
        result = run(llm.generate([{"role": "user", "content": "hi"}]))
        assert result.failed is True and result.error_category == MALFORMED
        assert groq.calls == 0
    finally:
        run(gemini.aclose())

    sse = b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
    stream = _provider(
        lambda request: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=sse
        ),
        stream=True,
    )
    llm2, _, _ = orchestrator([stream, SequenceProvider("groq", [])])
    try:
        result2 = run(llm2.generate([{"role": "user", "content": "hi"}]))
        assert result2.failed is True
        assert "partial" not in result2.text
    finally:
        run(stream.aclose())


def test_parse_provider_error_extracts_structured_details():
    response = httpx.Response(
        429,
        headers={"retry-after": "3", "x-request-id": "req-123"},
        json={
            "error": {
                "message": "Resource exhausted: input tokens per minute limit",
                "code": "RESOURCE_EXHAUSTED",
                "details": [
                    {"@type": "RetryInfo", "retryDelay": "5s"},
                    {"@type": "ErrorInfo", "reason": "TPM_EXHAUSTED"},
                ],
            }
        },
    )
    info = parse_provider_error(response, "gemini")
    assert info.status == 429
    assert info.quota_category == "tpm"
    assert info.retry_after == 5.0
    assert info.request_id == "req-123"
    assert info.error_code == "TPM_EXHAUSTED"


def test_circuit_breaker_opens_and_half_open_probe_recovers():
    now = [0.0]
    gemini = SequenceProvider(
        "gemini",
        [
            ProviderError(RATE_LIMIT, "gemini", "busy", quota_category="rpm"),
            ProviderError(RATE_LIMIT, "gemini", "busy", quota_category="rpm"),
            "recovered",
        ],
    )
    settings = settings_with(
        llm_max_retries=0,
        llm_circuit_failure_threshold=2,
        llm_circuit_cooldown_seconds=10.0,
        llm_budget_seconds=10.0,
    )
    llm, _, _ = orchestrator([gemini], settings=settings, now=now)
    events: list[tuple[str, dict[str, Any]]] = []
    sink = lambda kind, detail: events.append((kind, detail))

    first = run(llm.generate([{"role": "user", "content": "hi"}], on_event=sink))
    assert first.failed is True
    assert not any(k == "llm_provider_circuit_open" for k, _ in events)

    events.clear()
    second = run(llm.generate([{"role": "user", "content": "hi"}], on_event=sink))
    assert second.failed is True
    assert gemini.calls == 2
    assert any(k == "llm_provider_circuit_open" for k, _ in events)

    events.clear()
    third = run(llm.generate([{"role": "user", "content": "hi"}], on_event=sink))
    assert third.failed is True and gemini.calls == 2  # skipped while open

    now[0] = 11.0
    events.clear()
    fourth = run(llm.generate([{"role": "user", "content": "hi"}], on_event=sink))
    assert fourth.provider == "gemini"
    assert any(k == "llm_provider_circuit_half_open" for k, _ in events)
    assert llm.circuit.status("gemini") == "closed"


def test_one_provider_circuit_does_not_disable_the_other():
    now = [0.0]
    gemini = SequenceProvider(
        "gemini",
        [
            ProviderError(RATE_LIMIT, "gemini", "busy", quota_category="rpm"),
            ProviderError(RATE_LIMIT, "gemini", "busy", quota_category="rpm"),
        ],
    )
    groq = SequenceProvider("groq", ["a", "b"])
    settings = settings_with(
        llm_max_retries=0,
        llm_circuit_failure_threshold=2,
        llm_circuit_cooldown_seconds=100.0,
    )
    llm, _, _ = orchestrator([gemini, groq], settings=settings, now=now)
    first = run(llm.generate([{"role": "user", "content": "hi"}]))
    second = run(llm.generate([{"role": "user", "content": "hi"}]))
    assert first.provider == "groq" and second.provider == "groq"
    assert llm.circuit.status("gemini") == "open"
    assert llm.circuit.status("groq") == "closed"


def test_provider_selection_and_synthetic_mode():
    only_gemini = create_llm(settings_with(gemini_api_key="g", groq_api_key=""))
    assert [p.name for p in only_gemini.providers] == ["gemini"]

    only_groq = create_llm(
        settings_with(llm_provider="groq", gemini_api_key="", groq_api_key="q")
    )
    assert [p.name for p in only_groq.providers] == ["groq"]

    both_reversed = create_llm(
        settings_with(llm_provider="groq", gemini_api_key="g", groq_api_key="q")
    )
    assert [p.name for p in both_reversed.providers] == ["groq", "gemini"]

    synthetic = create_llm(settings_with(gemini_api_key="", groq_api_key=""))
    result = run(
        synthetic.generate(
            [{"role": "user", "content": "hi"}],
            user_text="hi",
            client_message_id="abcdefgh12345678",
        )
    )
    assert result.provider == "synthetic"
