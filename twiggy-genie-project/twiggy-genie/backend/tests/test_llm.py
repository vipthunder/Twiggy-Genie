"""Wire formats, retries, and fallback, against recorded-shape responses. No network, no key."""

import json
from collections.abc import Callable
from datetime import date

import httpx
import pytest

from app.config import Settings
from app.genie.llm import (
    LLM,
    LLMError,
    LLMNotConfigured,
    ModelMessage,
    Restart,
    Step,
    TextDelta,
    ToolMessage,
    ToolSpec,
    Usage,
    UserMessage,
    cost_usd,
)

TOOLS = [ToolSpec("view_cart", "Show the cart.", {"type": "object", "properties": {}})]


def sse(*events: dict | str) -> httpx.Response:
    lines = [f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n" for e in events]
    return httpx.Response(200, text="".join(lines))


def gemini(*parts: dict, finish: str = "STOP") -> dict:
    return {
        "candidates": [
            {"content": {"role": "model", "parts": list(parts)}, "finishReason": finish}
        ],
        "usageMetadata": {
            "promptTokenCount": 50,
            "candidatesTokenCount": 7,
            "thoughtsTokenCount": 13,
        },
    }


def make(handler: Callable[[httpx.Request], httpx.Response], **config) -> LLM:  # type: ignore[no-untyped-def]
    defaults = {
        "gemini_api_key": "g",
        "groq_api_key": "",
        "openrouter_api_key": "",
        "llm_backoff_seconds": 0,
    }
    settings = Settings(_env_file=None, **(defaults | config))
    return LLM(settings, httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def run(llm: LLM, messages=None, **options):  # type: ignore[no-untyped-def]
    messages = messages or [UserMessage("hi")]
    return [item async for item in llm.stream("system", messages, TOOLS, **options)]


async def test_gemini_round_trip() -> None:
    requests: list[httpx.Request] = []
    call_part = {
        "functionCall": {"id": "fc1", "name": "view_cart", "args": {}},
        "thoughtSignature": "sig==",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return sse(
                gemini({"text": "hmm", "thought": True}, {"text": "Look"}), gemini(call_part)
            )
        return sse(gemini({"text": "Empty."}))

    llm = make(handler)
    items = await run(llm)
    step = items[-1]
    assert items[0] == TextDelta("Look")
    assert step.text == "Look" and step.tool_calls[0].id == "fc1"
    assert (step.usage.input_tokens, step.usage.output_tokens) == (50, 20)

    result = ToolMessage([(step.tool_calls[0], {"ok": True})])
    await run(llm, [UserMessage("hi"), ModelMessage(step.text, step), result])
    first, second = (json.loads(r.content) for r in requests)
    assert requests[0].headers["x-goog-api-key"] == "g" and "g" not in requests[0].url.params
    assert "gemini-3.5-flash-lite:streamGenerateContent" in str(requests[0].url)
    assert first["generationConfig"] == {"thinkingConfig": {"thinkingLevel": "medium"}}
    assert call_part in second["contents"][1]["parts"], "thought signatures go back untouched"
    assert second["contents"][2]["parts"][0]["functionResponse"]["id"] == "fc1"


async def test_openai_compatible_round_trip() -> None:
    bodies: list[dict] = []

    def chunk(delta: dict) -> dict:
        return {"choices": [{"delta": delta}]}

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer q"
        bodies.append(json.loads(request.content))
        piece = {"index": 0, "id": "t1", "function": {"name": "view_cart", "arguments": '{"a"'}}
        return sse(
            chunk({"content": "Lo"}),
            chunk({"content": "ok"}),
            chunk({"tool_calls": [piece]}),
            chunk({"tool_calls": [{"index": 0, "function": {"arguments": ": 1}"}}]}),
            {"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 4}},
            "[DONE]",
        )

    llm = make(handler, gemini_api_key="", groq_api_key="q")
    step = (await run(llm))[-1]
    assert step.text == "Look"
    assert (step.tool_calls[0].name, step.tool_calls[0].arguments) == ("view_cart", {"a": 1})
    assert step.usage == Usage("openai/gpt-oss-120b", 9, 4)

    await run(
        llm,
        [UserMessage("hi"), ModelMessage("Look", step), ToolMessage([(step.tool_calls[0], {})])],
    )
    assert [m["role"] for m in bodies[1]["messages"]] == ["system", "user", "assistant", "tool"]
    assert bodies[1]["messages"][3]["tool_call_id"] == "t1"


async def test_transient_errors_are_retried() -> None:
    replies = [httpx.Response(429), httpx.Response(503), sse(gemini({"text": "Hello"}))]
    items = await run(make(lambda _: replies.pop(0)))
    assert items[-1].text == "Hello" and not replies


async def test_permanent_sse_error_falls_back_without_retrying() -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)

        if "google" in request.url.host:
            return sse({
                "error": {
                    "message": "Insufficient credits",
                    "code": 402,
                }
            })

        return sse({"choices": [{"delta": {"content": "Fallback works"}}]})

    llm = make(handler, groq_api_key="q")
    items = await run(llm)

    assert items[-1].text == "Fallback works"
    assert hosts == [
        "generativelanguage.googleapis.com",
        "api.groq.com",
    ]


async def test_fallback_to_groq_and_staying_there() -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if "google" in request.url.host:
            return httpx.Response(503)
        return sse({"choices": [{"delta": {"content": "Hi"}}]})

    llm = make(handler, groq_api_key="q")
    step = (await run(llm))[-1]
    assert step.usage.model == "openai/gpt-oss-120b"
    assert [h.split(".")[-2] for h in hosts] == ["googleapis"] * 3 + ["groq"]
    await run(llm, prefer=step.usage.model)
    assert hosts[-1] == "api.groq.com" and len(hosts) == 5


async def test_a_bad_key_falls_back_without_retrying() -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if "google" in request.url.host:
            return httpx.Response(400)
        return sse({"choices": [{"delta": {"content": "Hi"}}]})

    await run(make(handler, groq_api_key="q"))
    assert len(hosts) == 2


async def test_text_from_a_broken_stream_is_withdrawn() -> None:
    replies = [
        sse(gemini({"text": "Half a rep"}, finish=""), "{broken"),
        sse(gemini({"text": "Whole reply"})),
    ]
    items = await run(make(lambda _: replies.pop(0)))
    assert items[:3] == [TextDelta("Half a rep"), Restart(), TextDelta("Whole reply")]
    assert isinstance(items[-1], Step)


async def test_failures_surface_as_one_error() -> None:
    def refuse(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    with pytest.raises(LLMError, match="unreachable"):
        await run(make(refuse))
    with pytest.raises(LLMError, match="returned nothing"):
        await run(make(lambda _: sse(gemini(finish="SAFETY"))))
    with pytest.raises(LLMNotConfigured):
        await run(make(refuse, gemini_api_key=""))


def test_provider_order_and_model_override() -> None:
    llm = make(lambda _: sse(), groq_api_key="q", llm_provider="groq", gemini_model="gemini-x")
    assert [p.model for p in llm.providers] == ["openai/gpt-oss-120b", "gemini-x"]


def test_prices() -> None:
    usage = Usage("gemini-3.8-flash", 1_000_000, 1_000_000)
    assert cost_usd(usage, date(2026, 12, 31)) == pytest.approx(4.50)
    assert cost_usd(usage, date(2027, 1, 1)) == pytest.approx(9.00)
    assert cost_usd(Usage("mystery", 1, 1)) is None


async def test_gemini_429_respects_retry_after(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("app.genie.llm.asyncio.sleep", fake_sleep)

    # Short Retry-After is honored directly and retries Gemini.
    replies = [
        httpx.Response(429, headers={"Retry-After": "2"}),
        sse(gemini({"text": "Recovered"})),
    ]
    items = await run(make(lambda _: replies.pop(0), llm_backoff_seconds=1.0))
    assert items[-1].text == "Recovered"
    assert sleeps == [2.0]

    # Long Retry-After fails over immediately when a fallback provider exists.
    sleeps.clear()
    hosts: list[str] = []

    def handler_long_with_fallback(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if "google" in request.url.host:
            return httpx.Response(429, headers={"Retry-After": "30"})
        return sse({"choices": [{"delta": {"content": "Groq handled it"}}]})

    items = await run(
        make(
            handler_long_with_fallback,
            groq_api_key="q",
            llm_backoff_seconds=1.0,
            llm_max_backoff_seconds=10.0,
        )
    )
    assert items[-1].text == "Groq handled it"
    assert hosts == ["generativelanguage.googleapis.com", "api.groq.com"]
    assert sleeps == []

    # Without a fallback provider, Retry-After is capped at llm_max_backoff_seconds.
    sleeps.clear()
    replies = [
        httpx.Response(429, headers={"Retry-After": "60"}),
        sse(gemini({"text": "Eventually ok"})),
    ]
    items = await run(
        make(lambda _: replies.pop(0), llm_backoff_seconds=1.0, llm_max_backoff_seconds=10.0)
    )
    assert items[-1].text == "Eventually ok"
    assert sleeps == [10.0]


async def test_gemini_429_retry_after_http_date_and_invalid(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from datetime import UTC, datetime, timedelta
    from email.utils import format_datetime

    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("app.genie.llm.asyncio.sleep", fake_sleep)
    monkeypatch.setattr("app.genie.llm.random.random", lambda: 1.0)

    future = format_datetime(datetime.now(UTC) + timedelta(seconds=3), usegmt=True)
    replies = [
        httpx.Response(429, headers={"Retry-After": future}),
        httpx.Response(429, headers={"Retry-After": "not-a-delay"}),
        sse(gemini({"text": "Done"})),
    ]
    items = await run(make(lambda _: replies.pop(0), llm_backoff_seconds=1.0))
    assert items[-1].text == "Done"
    assert len(sleeps) == 2
    assert 0.0 < sleeps[0] <= 3.5
    assert sleeps[1] == 2.0


async def test_gemini_429_without_retry_after_uses_bounded_jittered_backoff(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    sleeps: list[float] = []
    samples = iter([0.0, 1.0, 0.5])

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("app.genie.llm.asyncio.sleep", fake_sleep)
    monkeypatch.setattr("app.genie.llm.random.random", lambda: next(samples))

    replies = [
        httpx.Response(429),
        httpx.Response(429),
        httpx.Response(429),
        sse(gemini({"text": "Fourth try"})),
    ]
    items = await run(
        make(
            lambda _: replies.pop(0),
            llm_backoff_seconds=1.0,
            llm_max_backoff_seconds=2.5,
            llm_max_attempts=4,
        )
    )
    assert items[-1].text == "Fourth try"
    assert sleeps == [0.5, 2.0, 1.875]


async def test_gemini_503_retries_with_backoff_and_falls_back(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    sleeps: list[float] = []
    hosts: list[str] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("app.genie.llm.asyncio.sleep", fake_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if "google" in request.url.host:
            return httpx.Response(503)
        return sse({"choices": [{"delta": {"content": "Fallback after 503"}}]})

    items = await run(
        make(handler, groq_api_key="q", llm_backoff_seconds=1.0, llm_max_backoff_seconds=10.0)
    )
    assert items[-1].text == "Fallback after 503"
    assert hosts == ["generativelanguage.googleapis.com"] * 3 + ["api.groq.com"]
    assert len(sleeps) == 2
    assert 0.5 <= sleeps[0] <= 1.0
    assert 1.0 <= sleeps[1] <= 2.0


async def test_gemini_permanent_400_falls_back_without_sleeping(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    sleeps: list[float] = []
    hosts: list[str] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("app.genie.llm.asyncio.sleep", fake_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        if "google" in request.url.host:
            return httpx.Response(400, headers={"Retry-After": "5"})
        return sse({"choices": [{"delta": {"content": "Fallback after 400"}}]})

    items = await run(make(handler, groq_api_key="q", llm_backoff_seconds=1.0))
    assert items[-1].text == "Fallback after 400"
    assert hosts == ["generativelanguage.googleapis.com", "api.groq.com"]
    assert sleeps == []
