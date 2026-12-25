"""Streaming tool-calling over Gemini, with OpenAI-compatible fallbacks (Groq, OpenRouter)."""

import asyncio
import contextlib
import json
import logging
import math
import random
import re
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from time import monotonic
from typing import Any

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)

RETRYABLE = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529})

# Per-minute limits, plus a second for requests that reach the provider faster than earlier ones.
RATE_WINDOW_SECONDS = 61.0
# A spent daily quota still answers with a retry delay of seconds, which would never succeed.
DAILY_QUOTA_PAUSE_SECONDS = 900.0
# Documented by Google for tool calls Gemini didn't make. Without it, Gemini 3 and later refuse them.
FOREIGN_CALL_SIGNATURE = "skip_thought_signature_validator"

# Named errors inside an OpenAI-compatible stream, for frames that carry no numeric status.
STREAM_ERROR_STATUS = {
    "invalid_request": 400,
    "invalid_request_error": 400,
    "invalid_prompt": 400,
    "tool_use_failed": 400,
    "context_length_exceeded": 400,
    "max_tokens_exceeded": 400,
    "token_limit_exceeded": 400,
    "string_too_long": 400,
    "authentication": 401,
    "authentication_error": 401,
    "invalid_api_key": 401,
    "payment_required": 402,
    "insufficient_quota": 402,
    "permission_denied": 403,
    "permission_error": 403,
    "content_policy_violation": 403,
    "refusal": 403,
    "not_found": 404,
    "not_found_error": 404,
    "model_not_found": 404,
    "payload_too_large": 413,
    "unprocessable": 422,
    "rate_limit_exceeded": 429,
    "rate_limit_error": 429,
}

# USD per million (input, output) tokens; output includes thinking. Checked on 24 December 2026.
PRICES: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-helium": (1.50, 7.50),
    "gemini-4-hydrogen": (1.50, 7.50),
    "openai/gpt-oss-120b": (0.33, 0.71),
    "openai/gpt-oss-20b": (0.17, 0.36),
    "google/gemini-3.5-flash-lite": (0.30, 2.50),
}
PRICES_FROM_2027 = {"gemini-3.8-flash": (1.50, 7.50)}


class LLMError(Exception):
    def __init__(
        self,
        message: str,
        *,
        kind: str = "error",
        status: int | None = None,
        retryable: bool = False,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.retryable = retryable
        self.retry_after = retry_after
        # Filled in by LLM.stream for the error that ends a step.
        self.failures: list[Failure] = []
        self.waited = 0.0


@dataclass(frozen=True)
class Failure:
    """One failed attempt, safe to show: provider messages can name the account, so none is kept."""

    provider: str
    model: str
    kind: str
    status: int | None
    retry_after: float | None


def _parse_retry_after(value: str | None) -> float | None:
    """Parse an HTTP Retry-After header (delta-seconds or HTTP-date) into non-negative seconds."""
    if not value:
        return None
    raw = value.strip()
    # Stricter than float(), which also takes "1_0", "1e3", and "nan".
    if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", raw):
        seconds = float(raw)
        return seconds if math.isfinite(seconds) else None
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - datetime.now(UTC)).total_seconds())


def _error_object(body: Any) -> dict[str, Any]:
    """The "error" object of a response body or stream event, whatever shape it came in."""
    if isinstance(body, list):
        body = body[0] if body else None
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        return error
    return {"message": str(error)} if error else {}


def _error_retry_after(error: dict[str, Any]) -> float | None:
    """Gemini sends no Retry-After header; the wait is a RetryInfo detail in the error itself."""
    details = error.get("details")
    details = [d for d in details if isinstance(d, dict)] if isinstance(details, list) else []
    for detail in details:
        violations = detail.get("violations")
        for violation in violations if isinstance(violations, list) else []:
            if isinstance(violation, dict) and "PerDay" in str(violation.get("quotaId")):
                return DAILY_QUOTA_PAUSE_SECONDS
    for detail in details:
        delay = _parse_retry_after(str(detail.get("retryDelay") or "").removesuffix("s"))
        if delay is not None:
            return delay + 1  # Gemini drops the fraction: 14.3 s is sent as "14s".
    return None


def _error_status(error: dict[str, Any]) -> int | None:
    """The HTTP status an error stands for, from its number or from a name we know."""
    metadata = error.get("metadata")
    names = [error.get("code"), error.get("status_code"), error.get("status")]
    names += [metadata.get("error_type") if isinstance(metadata, dict) else None, error.get("type")]
    for name in names:
        try:
            status = int(name)  # type: ignore[arg-type]
        except (TypeError, ValueError, OverflowError):
            continue
        if 100 <= status <= 599:
            return status
    known = [STREAM_ERROR_STATUS.get(name) for name in names if isinstance(name, str)]
    return next((status for status in known if status), None)


def _retry_delay(base: float, max_delay: float, attempt: int) -> float:
    """Bounded exponential backoff with equal jitter (0.5x..1.0x of the capped delay)."""
    capped = min(base * 2**attempt, max_delay)
    if capped <= 0:
        return 0.0
    return capped * (0.5 + 0.5 * random.random())


class LLMNotConfigured(LLMError):
    pass


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class Usage:
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass(frozen=True)
class TextDelta:
    text: str


@dataclass(frozen=True)
class Restart:
    """Text streamed so far in this step came from a failed attempt; discard it."""


@dataclass
class Step:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    # Gemini's own parts, sent back untouched because they carry required thought signatures.
    gemini_parts: list[dict[str, Any]] | None = None
    # Set by LLM.stream: who answered, and what it took to get the answer.
    provider: str = ""
    failures: list[Failure] = field(default_factory=list)
    waited: float = 0.0


@dataclass
class UserMessage:
    text: str


@dataclass
class ModelMessage:
    text: str
    step: Step | None = None


@dataclass
class ToolMessage:
    results: list[tuple[ToolCall, dict[str, Any]]]


Message = UserMessage | ModelMessage | ToolMessage


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    schema: dict[str, Any]


def cost_usd(usage: Usage, on: date | None = None) -> float | None:
    """Cost at list price, or None for a model whose price isn't recorded here."""
    on = on or datetime.now(UTC).date()
    price = PRICES.get(usage.model)
    if on.year >= 2027:
        price = PRICES_FROM_2027.get(usage.model, price)
    if price is None:
        return None
    return (usage.input_tokens * price[0] + usage.output_tokens * price[1]) / 1_000_000


class Provider(ABC):
    name: str
    model: str

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    @abstractmethod
    def stream(
        self, system: str, messages: list[Message], tools: list[ToolSpec]
    ) -> AsyncIterator[TextDelta | Step]:
        """Yield text as it arrives, then exactly one Step."""

    async def _events(
        self, url: str, headers: dict[str, str], body: dict[str, Any]
    ) -> AsyncIterator[dict[str, Any]]:
        try:
            async with self._client.stream("POST", url, headers=headers, json=body) as response:
                if response.status_code != 200:
                    detail = (await response.aread()).decode(errors="replace")
                    retry_after = _parse_retry_after(response.headers.get("retry-after"))
                    if retry_after is None:
                        with contextlib.suppress(json.JSONDecodeError):
                            retry_after = _error_retry_after(_error_object(json.loads(detail)))
                    logger.warning(
                        "%s returned %s (retry-after=%s): %s",
                        self.name,
                        response.status_code,
                        retry_after,
                        detail[:500],
                    )
                    retryable = response.status_code in RETRYABLE
                    raise LLMError(
                        f"{self.name} returned HTTP {response.status_code}",
                        kind="http",
                        status=response.status_code,
                        retryable=retryable,
                        retry_after=retry_after if retryable else None,
                    )
                async for line in response.aiter_lines():
                    data = line.removeprefix("data:").strip()
                    if line.startswith("data:") and data and data != "[DONE]":
                        yield json.loads(data)
        except httpx.TransportError as exc:
            raise LLMError(
                f"{self.name} is unreachable ({type(exc).__name__})", kind="network", retryable=True
            ) from exc
        except json.JSONDecodeError as exc:
            raise LLMError(
                f"{self.name} sent a malformed event", kind="malformed", retryable=True
            ) from exc

    def _stream_error(self, event: dict[str, Any], *, retry_unknown: bool) -> LLMError:
        """An error sent inside a 200 stream, judged by the status it stands for."""
        error = _error_object(event)
        status = _error_status(error)
        retryable = retry_unknown if status is None else status in RETRYABLE
        return LLMError(
            f"{self.name}: {error.get('message') or 'stream error'}",
            kind="stream",
            status=status,
            retryable=retryable,
            retry_after=_error_retry_after(error) if retryable else None,
        )


class GeminiProvider(Provider):
    name = "Gemini"

    def __init__(self, client: httpx.AsyncClient, settings: Settings) -> None:
        super().__init__(client)
        self.model = settings.gemini_model
        self._key = settings.gemini_api_key
        self._thinking = settings.gemini_thinking_level
        self._url = (
            f"{settings.gemini_base_url.rstrip('/')}/v1beta/models/{self.model}"
            ":streamGenerateContent?alt=sse"
        )

    @staticmethod
    def _content(message: Message) -> dict[str, Any]:
        match message:
            case UserMessage(text):
                return {"role": "user", "parts": [{"text": text}]}
            case ModelMessage(text, step):
                if step and step.gemini_parts:
                    return {"role": "model", "parts": step.gemini_parts}
                calls: list[dict[str, Any]] = [
                    {"functionCall": {"id": call.id, "name": call.name, "args": call.arguments}}
                    for call in (step.tool_calls if step else [])
                ]
                if calls:
                    # Another provider made these. Only the first call of a step carries a signature.
                    calls[0]["thoughtSignature"] = FOREIGN_CALL_SIGNATURE
                return {
                    "role": "model",
                    "parts": ([{"text": text}] if text or not calls else []) + calls,
                }
            case ToolMessage(results):
                return {
                    "role": "user",
                    "parts": [
                        {"functionResponse": {"id": call.id, "name": call.name, "response": result}}
                        for call, result in results
                    ],
                }

    async def stream(
        self, system: str, messages: list[Message], tools: list[ToolSpec]
    ) -> AsyncIterator[TextDelta | Step]:
        # No temperature: sampling parameters are deprecated from Gemini 3.5 Flash-Lite onwards.
        body: dict[str, Any] = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [self._content(message) for message in messages],
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": tool.name,
                            "description": tool.description,
                            "parametersJsonSchema": tool.schema,
                        }
                        for tool in tools
                    ]
                }
            ],
        }
        if self._thinking:
            body["generationConfig"] = {"thinkingConfig": {"thinkingLevel": self._thinking}}

        step = Step(usage=Usage(self.model), gemini_parts=[])
        finish = ""
        async for event in self._events(self._url, {"x-goog-api-key": self._key}, body):
            if event.get("error"):
                raise self._stream_error(event, retry_unknown=False)
            if usage := event.get("usageMetadata"):
                step.usage.input_tokens = usage.get("promptTokenCount", 0)
                step.usage.output_tokens = usage.get("candidatesTokenCount", 0) + usage.get(
                    "thoughtsTokenCount", 0
                )
            for candidate in event.get("candidates", [])[:1]:
                finish = candidate.get("finishReason", finish)
                for part in candidate.get("content", {}).get("parts", []):
                    step.gemini_parts.append(part)  # type: ignore[union-attr]
                    if call := part.get("functionCall"):
                        step.tool_calls.append(
                            ToolCall(
                                id=call.get("id") or f"call_{len(step.tool_calls)}",
                                name=call["name"],
                                arguments=call.get("args") or {},
                            )
                        )
                    elif part.get("text") and not part.get("thought"):
                        step.text += part["text"]
                        yield TextDelta(part["text"])
        if not step.text and not step.tool_calls:
            raise LLMError(
                f"Gemini returned nothing (finish reason: {finish or 'none'})",
                kind="empty",
                retryable=True,
            )
        yield step


class OpenAICompatibleProvider(Provider):
    def __init__(
        self,
        client: httpx.AsyncClient,
        name: str,
        base_url: str,
        key: str,
        model: str,
        max_tokens: int = 0,
    ) -> None:
        super().__init__(client)
        self._max_tokens = max_tokens
        self.name = name
        self.model = model
        self._key = key
        self._url = f"{base_url.rstrip('/')}/chat/completions"

    @staticmethod
    def _messages(system: str, messages: list[Message]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for message in messages:
            match message:
                case UserMessage(text):
                    out.append({"role": "user", "content": text})
                case ModelMessage(text, step):
                    entry: dict[str, Any] = {"role": "assistant", "content": text}
                    if step and step.tool_calls:
                        entry["tool_calls"] = [
                            {
                                "id": call.id,
                                "type": "function",
                                "function": {
                                    "name": call.name,
                                    "arguments": json.dumps(call.arguments),
                                },
                            }
                            for call in step.tool_calls
                        ]
                    out.append(entry)
                case ToolMessage(results):
                    out += [
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "content": json.dumps(
                                result, ensure_ascii=False, separators=(",", ":")
                            ),
                        }
                        for call, result in results
                    ]
        return out

    async def stream(
        self, system: str, messages: list[Message], tools: list[ToolSpec]
    ) -> AsyncIterator[TextDelta | Step]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": self._messages(system, messages),
            "tools": [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": tool.schema,
                    },
                }
                for tool in tools
            ],
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if self._max_tokens:
            body["max_tokens"] = self._max_tokens
        step = Step(usage=Usage(self.model))
        finish = ""
        partial: dict[int, dict[str, str]] = {}
        async for event in self._events(self._url, {"Authorization": f"Bearer {self._key}"}, body):
            if event.get("error"):
                # A frame we can't classify is usually an upstream that dropped mid-reply.
                raise self._stream_error(event, retry_unknown=True)
            if usage := event.get("usage"):
                step.usage.input_tokens = usage.get("prompt_tokens", 0)
                step.usage.output_tokens = usage.get("completion_tokens", 0)
            for choice in event.get("choices", [])[:1]:
                finish = choice.get("finish_reason") or finish
                delta = choice.get("delta", {})
                if text := delta.get("content"):
                    step.text += text
                    yield TextDelta(text)
                for piece in delta.get("tool_calls") or []:
                    call = partial.setdefault(
                        piece["index"], {"id": "", "name": "", "arguments": ""}
                    )
                    call["id"] = piece.get("id") or call["id"]
                    function = piece.get("function", {})
                    call["name"] += function.get("name") or ""
                    call["arguments"] += function.get("arguments") or ""
        # The same request would run out of room again, so another provider has to take it.
        truncated = finish == "length"
        for index, call in sorted(partial.items()):
            try:
                arguments = json.loads(call["arguments"] or "{}")
            except json.JSONDecodeError as exc:
                raise LLMError(
                    f"{self.name} sent malformed tool arguments (finish reason: "
                    f"{finish or 'none'})",
                    kind="malformed",
                    retryable=not truncated,
                ) from exc
            step.tool_calls.append(ToolCall(call["id"] or f"call_{index}", call["name"], arguments))
        if not step.text and not step.tool_calls:
            raise LLMError(
                f"{self.name} returned nothing (finish reason: {finish or 'none'})",
                kind="empty",
                retryable=not truncated,
            )
        yield step


class Pace:
    """When one provider may be called next. Shared by every turn in this process, because the
    provider's limits are too."""

    def __init__(self, per_minute: int = 0) -> None:
        self._per_minute = per_minute
        self._slots: deque[float] = deque(maxlen=per_minute or 1)
        self.ready_at = 0.0

    def wait(self, now: float) -> float:
        at = max(now, self.ready_at)
        if self._per_minute and len(self._slots) == self._per_minute:
            at = max(at, self._slots[0] + RATE_WINDOW_SECONDS)
        return round(at - now, 6)

    def reserve(self, at: float) -> None:
        """Take a slot before sleeping, so turns that wait together don't all wake into it."""
        self._slots.append(at)


class LLM:
    """The configured providers in order.

    Transient errors are retried, then the next provider takes over. A provider that says how long
    to wait is left alone for that long, by this call and by every later one.
    """

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._client = client or httpx.AsyncClient(timeout=settings.llm_timeout_seconds)
        available: dict[str, Provider] = {}
        if settings.gemini_api_key:
            available["gemini"] = GeminiProvider(self._client, settings)
        if settings.groq_api_key:
            available["groq"] = OpenAICompatibleProvider(
                self._client,
                "Groq",
                settings.groq_base_url,
                settings.groq_api_key,
                settings.groq_model,
            )
        if settings.openrouter_api_key:
            available["openrouter"] = OpenAICompatibleProvider(
                self._client,
                "OpenRouter",
                settings.openrouter_base_url,
                settings.openrouter_api_key,
                settings.openrouter_model,
                settings.openrouter_max_tokens,
            )
        first = settings.llm_provider.lower()
        self.providers = [
            available[name]
            for name in sorted(available, key=lambda n: (n != first, list(available).index(n)))
        ]
        self._paces = {
            provider.name: Pace(
                settings.gemini_requests_per_minute if provider.name == "Gemini" else 0
            )
            for provider in self.providers
        }

    @property
    def configured(self) -> bool:
        return bool(self.providers)

    async def close(self) -> None:
        await self._client.aclose()

    async def stream(
        self,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
        *,
        prefer: str | None = None,
    ) -> AsyncIterator[TextDelta | Restart | Step]:
        """One step of a turn. `prefer` names the provider that served the previous step.

        That provider goes first, so a turn doesn't hop between models. The others stay available:
        each adapter can replay tool calls another provider made, so moving back is safe.

        The first provider that can answer within llm_max_backoff_seconds gets the call. If none
        can, the one that recovers soonest is waited for, up to llm_max_wait_seconds in total.
        """
        if not self.providers:
            raise LLMNotConfigured("No model API key is set.")
        patience = self._settings.llm_max_backoff_seconds
        order = sorted(self.providers, key=lambda provider: provider.name != prefer)
        tries = {provider.name: 0 for provider in order}
        failures: list[Failure] = []
        last: LLMError | None = None
        waited = 0.0
        now = monotonic()

        def fail(provider: Provider, exc: LLMError) -> LLMError:
            failures.append(
                Failure(provider.name, provider.model, exc.kind, exc.status, exc.retry_after)
            )
            return exc

        while order:
            left = self._settings.llm_max_wait_seconds - waited
            waits = [(self._paces[p.name].wait(now), p) for p in order]
            wait, provider = next(
                (entry for entry in waits if entry[0] <= min(patience, left)),
                min(waits, key=lambda entry: entry[0]),
            )
            if wait > left:
                last = last or fail(
                    provider,
                    LLMError(
                        f"{provider.name} is rate limited for another {wait:.0f} s",
                        kind="cooldown",
                        retry_after=wait,
                    ),
                )
                break

            pace = self._paces[provider.name]
            slot = now + wait
            pace.reserve(slot)
            if wait > 0:
                waited += wait
                await asyncio.sleep(wait)
                now = max(monotonic(), slot)
                if pace.ready_at > now:
                    continue  # Another turn was told to back off while this one slept.

            streamed = False
            try:
                async for item in provider.stream(system, messages, tools):
                    streamed = streamed or isinstance(item, TextDelta)
                    if isinstance(item, Step):
                        item.provider, item.failures, item.waited = provider.name, failures, waited
                    yield item
                return
            except LLMError as exc:
                last = fail(provider, exc)
                tries[provider.name] += 1
                logger.warning("Model attempt %s failed: %s", tries[provider.name], exc)
                if streamed:
                    yield Restart()
            now = max(monotonic(), now)
            if not last.retryable:
                order.remove(provider)
                continue

            spent = tries[provider.name] >= self._settings.llm_max_attempts
            pause = last.retry_after
            if pause is None:
                pause = _retry_delay(
                    self._settings.llm_backoff_seconds, patience, tries[provider.name] - 1
                )
            if last.status == 429:
                # Asking again within the minute only uses up more of the limit, so don't if
                # someone else can answer now or if backing off has already failed.
                other_ready = any(
                    self._paces[p.name].wait(now) <= patience for p in order if p is not provider
                )
                if spent or (last.retry_after is None and other_ready):
                    pause = max(pause, RATE_WINDOW_SECONDS)
            pace.ready_at = max(pace.ready_at, now + pause)
            # A rate limit clears by itself, so it gets one more try after that longer pause.
            if spent and (
                last.status != 429 or tries[provider.name] > self._settings.llm_max_attempts
            ):
                order.remove(provider)

        error = last or LLMError("No model answered.")
        error.failures, error.waited = failures, waited
        raise error
