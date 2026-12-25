"""Wire formats, retries, and fallback, against recorded-shape responses. No network, no key."""

import json
from collections.abc import Callable
from datetime import date

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.genie.llm import (
    LLM,
    RATE_WINDOW_SECONDS,
    Failure,
    LLMError,
    LLMNotConfigured,
    ModelMessage,
    Restart,
    Step,
    TextDelta,
    ToolCall,
    ToolMessage,
    ToolSpec,
    Usage,
    UserMessage,
    _parse_retry_after,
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
    await run(llm, prefer=step.provider)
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

    # Without a fallback provider, the whole Retry-After is waited out. Asking sooner would only be
    # refused again.
    sleeps.clear()
    replies = [
        httpx.Response(429, headers={"Retry-After": "60"}),
        sse(gemini({"text": "Eventually ok"})),
    ]
    items = await run(
        make(lambda _: replies.pop(0), llm_backoff_seconds=1.0, llm_max_backoff_seconds=10.0)
    )
    assert items[-1].text == "Eventually ok"
    assert sleeps == [60.0]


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


# --- Rate limits ---


class FakeTime:
    """A clock that only moves when something sleeps on it."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def fake_time(monkeypatch) -> FakeTime:  # type: ignore[no-untyped-def]
    fake = FakeTime()
    monkeypatch.setattr("app.genie.llm.monotonic", lambda: fake.now)
    monkeypatch.setattr("app.genie.llm.asyncio.sleep", fake.sleep)
    return fake


class Providers:
    """Answers per provider from a queue; an empty queue means a plain success."""

    def __init__(self, **replies: list[httpx.Response]) -> None:
        self.replies = replies
        self.calls: list[str] = []
        self.bodies: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        name = "gemini" if "google" in host else "groq" if "groq" in host else "openrouter"
        self.calls.append(name)
        self.bodies.append(json.loads(request.content))
        if queue := self.replies.get(name):
            return queue.pop(0)
        if name == "gemini":
            return sse(gemini({"text": "gemini"}))
        return sse({"choices": [{"delta": {"content": name}}]})


def gemini_429(delay: str = "34s", window: str = "PerMinute") -> httpx.Response:
    """The shape Gemini really sends: no Retry-After header, the wait is in the body."""
    quota = f"GenerateRequests{window}PerProjectPerModel-FreeTier"
    details = [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [{"quotaId": quota}]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": delay},
    ]
    return httpx.Response(429, json={"error": {"code": 429, "details": details}})


def limited(seconds: str) -> httpx.Response:
    return httpx.Response(429, headers={"Retry-After": seconds})


async def test_gemini_retry_delay_is_read_from_the_error_body(fake_time) -> None:
    providers = Providers(gemini=[gemini_429("14s")])
    step = (await run(make(providers)))[-1]
    assert step.text == "gemini" and fake_time.sleeps == [15.0]
    assert step.failures == [Failure("Gemini", "gemini-3.5-flash-lite", "http", 429, 15.0)]
    assert step.waited == 15.0


async def test_a_cooldown_outlives_the_call_that_met_it(fake_time) -> None:
    providers = Providers(gemini=[gemini_429("34s")])
    llm = make(providers, groq_api_key="q")
    for _ in range(3):
        assert (await run(llm))[-1].provider == "Groq"
    assert providers.calls == ["gemini", "groq", "groq", "groq"] and fake_time.sleeps == []
    fake_time.now += 36
    assert (await run(llm))[-1].provider == "Gemini"


async def test_a_429_without_a_hint_goes_straight_to_a_ready_fallback(fake_time) -> None:
    providers = Providers(gemini=[httpx.Response(429)] * 3)
    llm = make(providers, groq_api_key="q", llm_backoff_seconds=1.0)
    await run(llm)
    await run(llm)
    assert providers.calls == ["gemini", "groq", "groq"] and fake_time.sleeps == []


async def test_calls_are_paced_to_the_provider_limit(fake_time) -> None:
    sent: list[float] = []

    def handler(_: httpx.Request) -> httpx.Response:
        sent.append(fake_time.now)
        # Retries count too: every fourth request fails.
        return httpx.Response(503) if len(sent) % 4 == 0 else sse(gemini({"text": "ok"}))

    llm = make(handler, gemini_requests_per_minute=5)
    for _ in range(12):
        await run(llm)
    assert len(sent) == 15
    for start in sent:
        assert sum(start <= at < start + 60 for at in sent) <= 5


async def test_pacing_uses_a_ready_fallback_and_can_be_turned_off(fake_time) -> None:
    providers = Providers()
    llm = make(providers, groq_api_key="q", gemini_requests_per_minute=2)
    for _ in range(3):
        await run(llm)
    assert providers.calls == ["gemini", "gemini", "groq"]

    providers = Providers()
    llm = make(providers, gemini_requests_per_minute=0)
    for _ in range(40):
        await run(llm)
    assert fake_time.sleeps == []


async def test_turns_waiting_together_take_separate_slots(fake_time) -> None:
    llm = make(Providers(), gemini_requests_per_minute=1, llm_max_wait_seconds=200)
    streams = [llm.stream("system", [UserMessage("hi")], TOOLS) for _ in range(3)]
    for stream in streams:
        await anext(stream)
    assert fake_time.sleeps == [RATE_WINDOW_SECONDS] * 2
    for stream in streams:
        await stream.aclose()


async def test_a_long_wait_is_waited_out_when_the_fallback_is_broken(fake_time) -> None:
    providers = Providers(gemini=[gemini_429("30s")], groq=[httpx.Response(401)])
    step = (await run(make(providers, groq_api_key="q")))[-1]
    assert step.text == "gemini" and providers.calls == ["gemini", "groq", "gemini"]
    assert fake_time.sleeps == [31.0]
    assert [failure.status for failure in step.failures] == [429, 401]


async def test_when_everyone_is_limited_the_soonest_is_waited_for(fake_time) -> None:
    providers = Providers(gemini=[gemini_429("50s")], groq=[limited("20")])
    step = (await run(make(providers, groq_api_key="q")))[-1]
    assert step.provider == "Groq" and fake_time.sleeps == [20.0]


async def test_a_limit_that_outlasts_backoff_gets_one_try_after_the_window(fake_time) -> None:
    providers = Providers(gemini=[httpx.Response(429)] * 3)
    step = (await run(make(providers, llm_backoff_seconds=1.0)))[-1]
    assert step.text == "gemini" and len(providers.calls) == 4
    assert fake_time.sleeps[-1] == RATE_WINDOW_SECONDS


async def test_waiting_is_bounded_and_a_known_limit_costs_no_request(fake_time) -> None:
    providers = Providers(gemini=[limited("3600")])
    llm = make(providers)
    with pytest.raises(LLMError) as first:
        await run(llm)
    assert first.value.status == 429 and first.value.failures[0].retry_after == 3600
    with pytest.raises(LLMError, match="rate limited for another 3600 s") as second:
        await run(llm)
    assert second.value.failures[0].kind == "cooldown"
    assert len(providers.calls) == 1 and fake_time.sleeps == []


async def test_a_spent_daily_quota_is_not_retried_after_seconds(fake_time) -> None:
    providers = Providers(gemini=[gemini_429("34s", window="PerDay")])
    llm = make(providers, groq_api_key="q")
    await run(llm)
    fake_time.now += 60
    await run(llm)
    assert providers.calls == ["gemini", "groq", "groq"]


# --- Changing provider inside a turn ---


async def test_a_turn_returns_to_gemini_when_its_fallback_is_limited(fake_time) -> None:
    call = {"functionCall": {"id": "g1", "name": "view_cart", "args": {}}, "thoughtSignature": "s"}
    piece = {"index": 0, "id": "q1", "function": {"name": "view_cart", "arguments": "{}"}}
    providers = Providers(
        gemini=[sse(gemini(call)), gemini_429("20s")],
        groq=[sse({"choices": [{"delta": {"tool_calls": [piece]}}]}), limited("40")],
    )
    llm = make(providers, groq_api_key="q")
    messages = [UserMessage("hi")]
    prefer = None
    for expected in ("Gemini", "Groq", "Gemini"):
        step = (await run(llm, messages, prefer=prefer))[-1]
        assert step.provider == expected
        prefer = step.provider
        messages += [
            ModelMessage(step.text, step),
            ToolMessage([(call, {"ok": True}) for call in step.tool_calls]),
        ]
    assert providers.calls == ["gemini", "gemini", "groq", "groq", "gemini"]
    own, foreign = (providers.bodies[-1]["contents"][i]["parts"] for i in (1, 3))
    assert own == [call], "Gemini's own signature is untouched"
    assert foreign == [
        {
            "functionCall": {"id": "q1", "name": "view_cart", "args": {}},
            "thoughtSignature": "skip_thought_signature_validator",
        }
    ]
    answer = providers.bodies[-1]["contents"][4]["parts"][0]["functionResponse"]
    assert (answer["id"], answer["name"]) == ("q1", "view_cart")


async def test_only_the_first_foreign_call_of_a_step_is_signed() -> None:
    providers = Providers()
    calls = [ToolCall("a", "view_cart", {}), ToolCall("b", "view_cart", {})]
    step = Step(text="Looking", tool_calls=calls)
    history = [
        UserMessage("hi"),
        ModelMessage("Looking", step),
        ToolMessage([(call, {}) for call in calls]),
    ]
    await run(make(providers), history)
    parts = providers.bodies[0]["contents"][1]["parts"]
    assert parts[0] == {"text": "Looking"}
    assert ["thoughtSignature" in part for part in parts[1:]] == [True, False]


async def test_staying_is_by_provider_not_by_model_name() -> None:
    providers = Providers()
    llm = make(
        providers,
        gemini_api_key="",
        groq_api_key="q",
        openrouter_api_key="o",
        openrouter_model="openai/gpt-oss-120b",
    )
    assert (await run(llm, prefer="OpenRouter"))[-1].provider == "OpenRouter"
    assert providers.calls == ["openrouter"]


# --- OpenAI-compatible details ---


@pytest.mark.parametrize(
    "error",
    [
        *({"code": code, "message": "no"} for code in (400, 401, 402, 403, 404)),
        {"code": "402", "message": "no"},
        {"code": "tool_use_failed", "type": "invalid_request_error", "status_code": 400},
        {"type": "authentication_error"},
        {"message": "no", "metadata": {"error_type": "payment_required"}},
    ],
)
@pytest.mark.parametrize("key", ["groq_api_key", "openrouter_api_key"])
async def test_permanent_stream_errors_are_not_retried(error, key) -> None:
    providers = Providers()

    def handler(request: httpx.Request) -> httpx.Response:
        providers(request)
        return sse({"error": error, "choices": [{"delta": {"content": ""}}]})

    with pytest.raises(LLMError) as raised:
        await run(make(handler, gemini_api_key="", **{key: "k"}))
    assert len(providers.calls) == 1 and 400 <= raised.value.status < 405


@pytest.mark.parametrize(
    "error",
    [
        {"code": 503, "message": "busy"},
        {"code": "rate_limit_exceeded", "type": "tokens"},
        {"code": "server_error", "message": "Provider disconnected"},
        "upstream went away",
    ],
)
async def test_transient_stream_errors_are_retried(error, fake_time) -> None:
    providers = Providers(groq=[sse({"error": error})])
    items = await run(make(providers, gemini_api_key="", groq_api_key="q"))
    assert items[-1].text == "groq" and len(providers.calls) == 2


async def test_max_tokens_goes_to_openrouter_only() -> None:
    providers = Providers()
    await run(make(providers, gemini_api_key="", groq_api_key="q"))
    await run(make(providers, gemini_api_key="", openrouter_api_key="o"))
    await run(
        make(providers, gemini_api_key="", openrouter_api_key="o", openrouter_max_tokens=0)
    )
    assert [body.get("max_tokens") for body in providers.bodies] == [None, 2048, None]


async def test_a_reply_cut_off_by_its_limit_is_not_repeated() -> None:
    piece = {"index": 0, "id": "t", "function": {"name": "view_cart", "arguments": '{"a'}}
    for delta in ({"content": ""}, {"tool_calls": [piece]}):
        cut = sse({"choices": [{"delta": delta, "finish_reason": "length"}]})
        providers = Providers(openrouter=[cut])
        with pytest.raises(LLMError, match="finish reason: length"):
            await run(make(providers, gemini_api_key="", openrouter_api_key="o"))
        assert len(providers.calls) == 1


# --- Settings and parsing ---


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("2", 2.0), (" 7.66 ", 7.66), ("0", 0.0)]
    + [(bad, None) for bad in ("1_0", "1e3", "+5", "-5", "nan", "inf", "٣", "9" * 400, "", None)],
)
def test_retry_after_accepts_only_plain_seconds(value, seconds) -> None:
    assert _parse_retry_after(value) == seconds


@pytest.mark.parametrize(
    "field", ["llm_backoff_seconds", "llm_max_backoff_seconds", "llm_max_wait_seconds"]
)
@pytest.mark.parametrize("value", [-1, float("nan"), float("inf")])
def test_waits_cannot_be_negative_or_endless(field, value) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **{field: value})
    assert getattr(Settings(_env_file=None, **{field: 0}), field) == 0
