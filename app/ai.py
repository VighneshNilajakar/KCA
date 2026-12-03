"""Provider-independent LLM adapter with bounded retry, fallback and circuit state.

Both configured providers speak the OpenAI-compatible chat-completions API, so
one small httpx client serves them. Gemini is tried first; Groq is used for
retryable failures and for permanent model/request failures where a different
provider is appropriate. With no keys configured, the original synthetic
responder keeps the reliability suite runnable offline.

Provider error bodies are parsed for quota/category/retry metadata, but only
sanitized fields are written to KCA's event log. No key, header or conversation
text is ever logged here.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Iterator

import httpx

from .config import Settings

EventSink = Callable[[str, dict[str, Any]], None]
Sleep = Callable[[float], Any]
Rng = Callable[[], float]
Clock = Callable[[], float]

AUTH = "auth"
PERMISSION = "permission"
INVALID_REQUEST = "invalid_request"
NOT_FOUND = "not_found"
RATE_LIMIT = "rate_limit"
TIMEOUT = "timeout"
NETWORK = "network"
UNAVAILABLE = "unavailable"
MALFORMED = "malformed"
CONTENT_BLOCKED = "content_blocked"

RETRYABLE = frozenset({RATE_LIMIT, TIMEOUT, NETWORK, UNAVAILABLE})
STOPS_FALLBACK = frozenset({AUTH, PERMISSION, MALFORMED, CONTENT_BLOCKED})
DAILY_QUOTA_CATEGORIES = frozenset({"rpd", "tpd", "daily", "quota_day"})
SAFE_CODE_RE = re.compile(r"[^A-Za-z0-9_.:\-]+")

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

CONFIGURATION_REPLY = (
    "The assistant isn't configured correctly yet. Please check the server setup."
)


class ProviderError(Exception):
    def __init__(
        self,
        kind: str,
        provider: str,
        message: str,
        *,
        status: int | None = None,
        quota_category: str = "none",
        retry_after: float | None = None,
        request_id: str | None = None,
        provider_error_code: str | None = None,
        provider_error_type: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.provider = provider
        self.message = message
        self.status = status
        self.quota_category = quota_category
        self.retry_after = retry_after
        self.request_id = request_id
        self.provider_error_code = provider_error_code
        self.provider_error_type = provider_error_type

    @property
    def daily_quota(self) -> bool:
        return self.kind == RATE_LIMIT and self.quota_category in DAILY_QUOTA_CATEGORIES

    @property
    def retryable(self) -> bool:
        return self.kind in RETRYABLE and not self.daily_quota

    @property
    def stops_fallback(self) -> bool:
        return self.kind in STOPS_FALLBACK


@dataclass(frozen=True)
class LLMResult:
    text: str
    provider: str
    model: str
    streamed: bool = False
    failed: bool = False
    error_category: str | None = None


@dataclass
class ProviderDiagnostics:
    status: int | None = None
    quota_category: str = "none"
    retry_after: float | None = None
    request_id: str | None = None
    error_code: str | None = None
    error_type: str | None = None
    keywords: set[str] = field(default_factory=set)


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


def uses_custom_sampling(model: str) -> bool:
    """Gemini 3.6+ and 4 ignore temperature/top_p/top_k; keep model defaults."""
    return not (model.startswith("gemini-3.") or model.startswith("gemini-4"))


def _sanitize_code(value: Any, limit: int = 60) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    cleaned = SAFE_CODE_RE.sub("_", value.strip())[:limit]
    return cleaned or None


def _parse_retry_delay(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return max(0.0, float(value))
    if not isinstance(value, str):
        return None
    match = re.search(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h)?", value.strip().lower())
    if not match:
        return None
    number = float(match.group(1))
    unit = match.group(2) or "s"
    return max(0.0, number * {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}[unit])


def _classify_quota(blob: str) -> str:
    text = blob.lower()
    if any(word in text for word in ("per day", "daily", "rpd", "requests per day", "tpd")):
        return "rpd"
    if any(word in text for word in ("tokens per minute", "input tpm", "tpm")):
        return "tpm"
    if any(word in text for word in ("requests per minute", "rpm")):
        return "rpm"
    if "spend" in text or "budget" in text or "billing" in text:
        return "spend"
    if any(word in text for word in ("capacity", "overload", "temporarily")):
        return "capacity"
    return "unknown"


def _walk_strings(value: Any) -> Iterator[str]:
    """Yield bounded strings from a provider error body (sync generator)."""
    if isinstance(value, str):
        yield value[:500]
    elif isinstance(value, dict):
        for key, item in value.items():
            yield str(key)[:100]
            yield from _walk_strings(item)
    elif isinstance(value, list):
        for item in value[:20]:
            yield from _walk_strings(item)


def parse_provider_error(
    response: httpx.Response, provider: str
) -> ProviderDiagnostics:
    """Extract only safe, useful diagnostic fields from a provider response."""
    info = ProviderDiagnostics(status=response.status_code)
    retry_after = response.headers.get("retry-after")
    if retry_after:
        info.retry_after = _parse_retry_delay(retry_after)

    try:
        payload = response.json()
    except Exception:
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        info.error_code = _sanitize_code(error.get("code") or error.get("status"))
        info.error_type = _sanitize_code(error.get("type"))
    elif error is not None:
        info.error_type = _sanitize_code(str(error)[:60])

    blob_parts: list[str] = []
    if isinstance(error, dict):
        raw_message = error.get("message")
        if isinstance(raw_message, str):
            blob_parts.append(raw_message[:500])
        details = error.get("details")
        if isinstance(details, list):
            for detail in details[:10]:
                if not isinstance(detail, dict):
                    continue
                type_url = str(detail.get("@type", ""))
                if "RetryInfo" in type_url:
                    parsed = _parse_retry_delay(detail.get("retryDelay"))
                    if parsed is not None:
                        info.retry_after = parsed
                if "QuotaFailure" in type_url or "ErrorInfo" in type_url:
                    reason = _sanitize_code(detail.get("reason"))
                    if reason:
                        info.error_code = reason
                blob_parts.extend(str(part)[:200] for part in _walk_strings(detail))
    if not blob_parts and payload is not None:
        blob_parts.extend(str(part)[:200] for part in _walk_strings(payload))

    blob = " ".join(blob_parts)
    info.quota_category = _classify_quota(blob)
    request_id = response.headers.get("x-request-id") or response.headers.get(
        "x-goog-request-id"
    )
    info.request_id = _sanitize_code(request_id, 80)
    keywords = {
        word
        for word in ("quota", "resource_exhausted", "rate", "capacity", "safety", "model")
        if word in blob.lower()
    }
    info.keywords = keywords
    return info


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
    error = chunk.get("error")
    if error is not None:
        raise ValueError("stream contained a provider error")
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
        custom_sampling: bool = True,
    ) -> None:
        self.name = name
        self.api_key = api_key
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_tokens = max_tokens
        self.stream = stream
        self.custom_sampling = custom_sampling
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=timeout)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def build_payload(self, messages: list[dict[str, str]], *, stream: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self.max_tokens,
        }
        if self.custom_sampling and uses_custom_sampling(self.model):
            payload["temperature"] = 0.6
        if stream:
            payload["stream"] = True
        return payload

    def _error(
        self, kind: str, message: str, info: ProviderDiagnostics | None = None
    ) -> ProviderError:
        info = info or ProviderDiagnostics()
        return ProviderError(
            kind,
            self.name,
            message,
            status=info.status,
            quota_category=info.quota_category,
            retry_after=info.retry_after,
            request_id=info.request_id,
            provider_error_code=info.error_code,
            provider_error_type=info.error_type,
        )

    def _status_error(self, status: int, info: ProviderDiagnostics) -> ProviderError:
        if status == 401:
            return self._error(AUTH, "provider rejected the API key", info)
        if status == 403:
            return self._error(PERMISSION, "provider denied project or key access", info)
        if status == 404:
            return self._error(NOT_FOUND, "model or endpoint was not found", info)
        if status == 408:
            return self._error(TIMEOUT, "provider request timed out", info)
        if status == 429:
            return self._error(RATE_LIMIT, "provider rate limit or quota exhausted", info)
        if status >= 500:
            return self._error(UNAVAILABLE, "provider is temporarily unavailable", info)
        if status == 400 and "safety" in info.keywords:
            return self._error(CONTENT_BLOCKED, "provider blocked the content", info)
        return self._error(INVALID_REQUEST, "provider rejected the request", info)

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
        try:
            if self.stream:
                text = await self._generate_stream(
                    url, headers, self.build_payload(messages, stream=True)
                )
                streamed = True
            else:
                response = await self._client.post(
                    url, headers=headers, json=self.build_payload(messages, stream=False),
                    timeout=self.timeout,
                )
                self._raise_for_status(response)
                text = _content_from_payload(response.json())
                streamed = False
        except httpx.TimeoutException as exc:
            raise self._error(TIMEOUT, "request timed out") from exc
        except httpx.HTTPStatusError as exc:
            raise self._status_error(
                exc.response.status_code, parse_provider_error(exc.response, self.name)
            ) from exc
        except httpx.RequestError as exc:
            raise self._error(NETWORK, "network error") from exc
        except (ValueError, KeyError, TypeError, IndexError, json.JSONDecodeError) as exc:
            raise self._error(MALFORMED, "malformed completion") from exc
        return LLMResult(text=text, provider=self.name, model=self.model, streamed=streamed)

    def _raise_for_status(self, response: httpx.Response) -> None:
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError:
            raise

    async def _generate_stream(
        self, url: str, headers: dict[str, str], payload: dict[str, Any]
    ) -> str:
        parts: list[str] = []
        saw_done = False
        try:
            async with self._client.stream(
                "POST", url, headers=headers, json=payload, timeout=self.timeout
            ) as response:
                try:
                    response.raise_for_status()
                except httpx.HTTPStatusError:
                    # Can't re-raise here without losing the body; emulate it.
                    raise
                content_type = response.headers.get("content-type", "")
                if "text/event-stream" not in content_type:
                    return _content_from_payload(json.loads(await response.aread()))
                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if not data:
                        continue
                    if data == "[DONE]":
                        saw_done = True
                        break
                    parts.append(_delta_from_chunk(json.loads(data)))
        except httpx.HTTPStatusError as exc:
            raise self._status_error(
                exc.response.status_code, parse_provider_error(exc.response, self.name)
            ) from exc
        if not saw_done:
            raise ValueError("stream ended before [DONE]")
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


class ProviderCircuit:
    """Small per-provider in-process breaker; state resets on process restart."""

    def __init__(
        self,
        threshold: int,
        cooldown: float,
        daily_cooldown: float,
        *,
        clock: Clock = time.monotonic,
    ) -> None:
        self.threshold = max(1, threshold)
        self.cooldown = cooldown
        self.daily_cooldown = daily_cooldown
        self.clock = clock
        self._state: dict[str, dict[str, Any]] = {}

    def status(self, name: str) -> str:
        state = self._state.get(name)
        if not state or state["open_until"] <= self.clock():
            return "half_open" if state and state.get("open_until") else "closed"
        return "open"

    def record_success(self, name: str) -> None:
        self._state.pop(name, None)

    def record_failure(self, name: str, error: ProviderError) -> float:
        state = self._state.setdefault(name, {"failures": 0, "open_until": 0.0})
        state["failures"] = int(state["failures"]) + 1
        if state["failures"] >= self.threshold or getattr(error, "daily_quota", False):
            duration = (
                self.daily_cooldown
                if getattr(error, "daily_quota", False)
                else self.cooldown
            )
            state["open_until"] = self.clock() + duration
            state["failures"] = 0
            return duration
        return 0.0


class FallbackLLM:
    """Gemini first, bounded retry, Groq fallback, synthetic when unconfigured."""

    def __init__(
        self,
        providers: list[OpenAICompatProvider],
        settings: Settings | None = None,
        *,
        sleep: Sleep | None = None,
        rng: Rng | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.providers = providers
        self.settings = settings or Settings()
        self._sleep = sleep or asyncio.sleep
        self._rng = rng or random.random
        self._clock = clock or time.monotonic
        self.circuit = ProviderCircuit(
            self.settings.llm_circuit_failure_threshold,
            self.settings.llm_circuit_cooldown_seconds,
            self.settings.llm_daily_quota_cooldown_seconds,
            clock=self._clock,
        )

    def _detail(self, error: ProviderError, **extra: Any) -> dict[str, Any]:
        detail: dict[str, Any] = {
            "provider": error.provider,
            "kind": error.kind,
            "quota_category": getattr(error, "quota_category", "none"),
            "status": error.status,
            "request_id": getattr(error, "request_id", None),
            "error_code": getattr(error, "provider_error_code", None),
            "error_type": getattr(error, "provider_error_type", None),
            "retryable": error.retryable,
        }
        detail.update(extra)
        return detail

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

        deadline = self._clock() + self.settings.llm_budget_seconds
        last_error: ProviderError | None = None
        tried: list[str] = []

        for index, provider in enumerate(self.providers):
            tried.append(provider.name)
            circuit_state = self.circuit.status(provider.name)
            if circuit_state == "open":
                emit(
                    "llm_provider_circuit_open",
                    {"provider": provider.name, "model": provider.model, "skipped": True},
                )
                continue
            if circuit_state == "half_open":
                emit(
                    "llm_provider_circuit_half_open",
                    {"provider": provider.name, "model": provider.model, "probe": True},
                )

            attempt = 0
            while True:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    emit(
                        "llm_unavailable",
                        {"reason": "budget_exhausted", "providers_tried": tried},
                    )
                    return LLMResult(
                        text=UNAVAILABLE_REPLY, provider="unavailable", model="none",
                        failed=True, error_category="budget_exhausted",
                    )
                attempt += 1
                result: LLMResult | None = None
                started = self._clock()
                emit(
                    "llm_provider_attempt",
                    {
                        "provider": provider.name,
                        "model": provider.model,
                        "attempt": attempt,
                    },
                )
                try:
                    result = await asyncio.wait_for(
                        provider.generate(
                            messages,
                            on_event=on_event,
                            user_text=user_text,
                            client_message_id=client_message_id,
                        ),
                        timeout=remaining,
                    )
                except asyncio.TimeoutError as exc:
                    error = ProviderError(TIMEOUT, provider.name, "request deadline exceeded")
                except ProviderError as exc:
                    error = exc
                except Exception as exc:  # defensive: never leak a traceback to the UI
                    error = ProviderError(
                        MALFORMED, provider.name, type(exc).__name__
                    )

                duration_ms = round((self._clock() - started) * 1000, 1)
                if isinstance(result, LLMResult):
                    self.circuit.record_success(provider.name)
                    emit(
                        "llm_provider_succeeded",
                        {
                            "provider": result.provider,
                            "model": result.model,
                            "streamed": result.streamed,
                            "attempt": attempt,
                            "duration_ms": duration_ms,
                        },
                    )
                    return result

                last_error = error
                emit(
                    "llm_provider_failed",
                    self._detail(error, attempt=attempt, duration_ms=duration_ms),
                )
                if error.kind == RATE_LIMIT:
                    emit(
                        "llm_rate_limited",
                        self._detail(
                            error,
                            attempt=attempt,
                            retry_after=error.retry_after,
                        ),
                    )
                cooldown = self.circuit.record_failure(provider.name, error)
                if cooldown > 0:
                    emit(
                        "llm_provider_circuit_open",
                        {
                            "provider": provider.name,
                            "model": provider.model,
                            "reason": error.kind,
                            "cooldown_seconds": round(cooldown, 2),
                        },
                    )

                can_retry = (
                    error.retryable
                    and attempt <= self.settings.llm_max_retries
                    and error.provider != "synthetic"
                )
                if not can_retry:
                    break
                base = min(
                    self.settings.llm_retry_base_seconds * (2 ** (attempt - 1)),
                    self.settings.llm_retry_max_seconds,
                )
                jitter = self._rng() * self.settings.llm_retry_jitter_seconds
                delay = base + jitter
                if error.retry_after is not None:
                    delay = min(
                        max(delay, error.retry_after), self.settings.llm_retry_max_seconds
                    )
                delay = max(0.0, min(delay, max(0.0, deadline - self._clock())))
                emit(
                    "llm_provider_retry",
                    {
                        "provider": provider.name,
                        "attempt": attempt,
                        "retry_delay_seconds": round(delay, 3),
                        "kind": error.kind,
                    },
                )
                if delay:
                    await self._sleep(delay)

            if last_error is not None and getattr(last_error, "stops_fallback", False):
                break
            if index + 1 < len(self.providers):
                emit(
                    "llm_fallback",
                    {
                        "from": provider.name,
                        "to": self.providers[index + 1].name,
                        "reason": last_error.kind if last_error else "unknown",
                    },
                )

        reason = last_error.kind if last_error else "unknown"
        category = getattr(last_error, "quota_category", "none") if last_error else "none"
        if reason == AUTH:
            category = "configuration"
        emit(
            "llm_unavailable",
            {
                "reason": reason,
                "quota_category": category,
                "providers_tried": tried,
                "permanent": not (last_error.retryable if last_error else False),
            },
        )
        text = CONFIGURATION_REPLY if reason in {AUTH, PERMISSION} else UNAVAILABLE_REPLY
        return LLMResult(
            text=text,
            provider="unavailable",
            model="none",
            failed=True,
            error_category=category if category != "none" else reason,
        )

    async def aclose(self) -> None:
        for provider in self.providers:
            await provider.aclose()


def create_llm(
    settings: Settings, http_client: httpx.AsyncClient | None = None
) -> FallbackLLM:
    order = ["groq", "gemini"] if settings.llm_provider == "groq" else ["gemini", "groq"]
    providers: list[OpenAICompatProvider] = []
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
                    custom_sampling=True,
                )
            )
            if settings.gemini_alt_model:
                providers.append(
                    OpenAICompatProvider(
                        name="gemini-alt",
                        api_key=settings.gemini_api_key,
                        base_url=settings.gemini_base_url,
                        model=settings.gemini_alt_model,
                        timeout=settings.llm_timeout_seconds,
                        max_tokens=settings.llm_max_tokens,
                        stream=settings.llm_stream,
                        http_client=http_client,
                        custom_sampling=True,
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
                    custom_sampling=True,
                )
            )
    return FallbackLLM(providers, settings)
