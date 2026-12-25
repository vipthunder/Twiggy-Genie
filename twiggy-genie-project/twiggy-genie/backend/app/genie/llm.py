"""Streaming tool-calling over Gemini, with OpenAI-compatible fallbacks (Groq, OpenRouter)."""

import asyncio
import json
import logging
import math
import random
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)

RETRYABLE = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529})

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
        self, message: str, *, retryable: bool = False, retry_after: float | None = None
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after


def _parse_retry_after(value: str | None) -> float | None:
    """Parse an HTTP Retry-After header (delta-seconds or HTTP-date) into non-negative seconds."""
    if not value:
        return None
    raw = value.strip()
    try:
        seconds = float(raw)
    except ValueError:
        try:
            when = parsedate_to_datetime(raw)
        except (TypeError, ValueError, OverflowError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0.0, (when - datetime.now(UTC)).total_seconds())
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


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
                    detail = (await response.aread()).decode(errors="replace")[:500]
                    raw_retry_after = response.headers.get("retry-after")
                    retry_after = _parse_retry_after(raw_retry_after)
                    logger.warning(
                        "%s returned %s (retry-after=%s): %s",
                        self.name,
                        response.status_code,
                        raw_retry_after,
                        detail,
                    )
                    retryable = response.status_code in RETRYABLE
                    raise LLMError(
                        f"{self.name} returned HTTP {response.status_code}",
                        retryable=retryable,
                        retry_after=retry_after if retryable else None,
                    )
                async for line in response.aiter_lines():
                    data = line.removeprefix("data:").strip()
                    if line.startswith("data:") and data and data != "[DONE]":
                        yield json.loads(data)
        except httpx.TransportError as exc:
            raise LLMError(
                f"{self.name} is unreachable ({type(exc).__name__})", retryable=True
            ) from exc
        except json.JSONDecodeError as exc:
            raise LLMError(f"{self.name} sent a malformed event", retryable=True) from exc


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
                parts = step.gemini_parts if step and step.gemini_parts else [{"text": text}]
                return {"role": "model", "parts": parts}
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
            if error := event.get("error"):
                try:
                    code: int | None = int(error.get("code"))
                except (TypeError, ValueError):
                    code = None
                raise LLMError(
                    f"{self.name}: {error.get('message') or 'stream error'}",
                    retryable=code in RETRYABLE,
                )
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
                f"Gemini returned nothing (finish reason: {finish or 'none'})", retryable=True
            )
        yield step


class OpenAICompatibleProvider(Provider):
    def __init__(
        self, client: httpx.AsyncClient, name: str, base_url: str, key: str, model: str
    ) -> None:
        super().__init__(client)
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
                            "content": json.dumps(result, ensure_ascii=False),
                        }
                        for call, result in results
                    ]
        return out

    async def stream(
        self, system: str, messages: list[Message], tools: list[ToolSpec]
    ) -> AsyncIterator[TextDelta | Step]:
        body = {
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
        step = Step(usage=Usage(self.model))
        partial: dict[int, dict[str, str]] = {}
        async for event in self._events(self._url, {"Authorization": f"Bearer {self._key}"}, body):
            if error := event.get("error"):
                raise LLMError(
                    f"{self.name}: {error.get('message', 'stream error')}", retryable=True
                )
            if usage := event.get("usage"):
                step.usage.input_tokens = usage.get("prompt_tokens", 0)
                step.usage.output_tokens = usage.get("completion_tokens", 0)
            for choice in event.get("choices", [])[:1]:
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
        for index, call in sorted(partial.items()):
            try:
                arguments = json.loads(call["arguments"] or "{}")
            except json.JSONDecodeError as exc:
                raise LLMError(
                    f"{self.name} sent malformed tool arguments", retryable=True
                ) from exc
            step.tool_calls.append(ToolCall(call["id"] or f"call_{index}", call["name"], arguments))
        if not step.text and not step.tool_calls:
            raise LLMError(f"{self.name} returned nothing", retryable=True)
        yield step


class LLM:
    """The configured providers in order. Retries transient errors, then falls back to the next."""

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
            )
        first = settings.llm_provider.lower()
        self.providers = [
            available[name]
            for name in sorted(available, key=lambda n: (n != first, list(available).index(n)))
        ]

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
        """`prefer` names the model that served earlier steps of this turn, so a turn that fell
        back stays there instead of mixing providers' tool-call histories."""
        if not self.providers:
            raise LLMNotConfigured("No model API key is set.")
        names = [provider.model for provider in self.providers]
        start = names.index(prefer) if prefer in names else 0
        providers = self.providers[start:]
        max_delay = self._settings.llm_max_backoff_seconds
        last: LLMError | None = None
        for index, provider in enumerate(providers):
            has_fallback = index + 1 < len(providers)
            for attempt in range(self._settings.llm_max_attempts):
                streamed = False
                try:
                    async for item in provider.stream(system, messages, tools):
                        streamed = streamed or isinstance(item, TextDelta)
                        yield item
                    return
                except LLMError as exc:
                    last = exc
                    logger.warning("Model attempt %s failed: %s", attempt + 1, exc)
                    if streamed:
                        yield Restart()
                    if not exc.retryable:
                        break
                    if (
                        exc.retry_after is not None
                        and has_fallback
                        and exc.retry_after > max_delay
                    ):
                        break
                    delay = (
                        min(exc.retry_after, max_delay)
                        if exc.retry_after is not None
                        else _retry_delay(self._settings.llm_backoff_seconds, max_delay, attempt)
                    )
                if attempt + 1 < self._settings.llm_max_attempts:
                    await asyncio.sleep(delay)
        raise last or LLMError("No model answered.")
