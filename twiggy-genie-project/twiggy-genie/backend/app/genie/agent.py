"""Genie's tool loop. It reaches Twiggy only as an MCP client holding the user's own token.

The model proposes; this module decides. It never gives the model place_order or a recheck token.
Those calls are made here, and only when the user's own message or button press approves the exact
preview they were shown.
"""

import asyncio
import copy
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from typing import Any
from weakref import WeakValueDictionary

import httpx2
from fastapi.concurrency import run_in_threadpool
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types import CallToolResult
from starlette.types import ASGIApp

from app.accounts import AccountService
from app.commerce.service import CommerceService
from app.config import Settings
from app.genie import constraints, prompt
from app.genie.llm import (
    LLM,
    Failure,
    LLMError,
    Message,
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
from app.genie.store import GenieStore
from app.models import ChatMessage, GenieState
from app.schemas import PreviewOut
from app.sse import Event

logger = logging.getLogger(__name__)

HISTORY_MESSAGES = 16
SHOWN_DISHES = 24
MODEL_MATCH_FIELDS = (
    "restaurant_id",
    "name",
    "cuisine",
    "rating",
    "distance_km",
    "matching_dish_count",
)
NOT_CONFIGURED = (
    "Genie's language model isn't set up on this server, so chat can't answer yet. You can still "
    "browse, build a cart, and order from the menu. To turn chat on, set GEMINI_API_KEY "
    "(or GROQ_API_KEY) on the backend and restart it."
)


@dataclass
class Turn:
    user_id: str
    state: GenieState
    started: float = field(default_factory=time.perf_counter)
    text: str = ""
    trace: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] = field(default_factory=dict)
    preview: PreviewOut | None = None
    order: dict[str, Any] | None = None
    needs_preview: bool = False
    unresolved: bool = False
    tool_names: set[str] = field(default_factory=set)
    usage: dict[str, Usage] = field(default_factory=dict)
    provider: str | None = None
    failures: list[Failure] = field(default_factory=list)
    waited: float = 0.0

    def record(self, usage: Usage) -> None:
        total = self.usage.setdefault(usage.model, Usage(usage.model))
        total.input_tokens += usage.input_tokens
        total.output_tokens += usage.output_tokens


def _compact(value: Any) -> Any:
    """Drop empty fields. Tool results are most of the prompt, and free tiers limit tokens."""
    if isinstance(value, dict):
        return {k: _compact(v) for k, v in value.items() if v is not None and v != [] and v != ""}
    if isinstance(value, list):
        return [_compact(item) for item in value]
    return value


def _best_matches(restaurants: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Cut a broad search to about SHOWN_DISHES dishes, keeping the best few at every restaurant."""
    counts = [len(match.get("dishes", [])) for match in restaurants]
    each = max(counts, default=0)
    while each > 1 and sum(min(count, each) for count in counts) > SHOWN_DISHES:
        each -= 1
    return [match | {"dishes": match.get("dishes", [])[:each]} for match in restaurants]


def _dish_line(dish: dict[str, Any]) -> str:
    """Everything needed to choose a dish and order it safely, at half the size of its JSON."""
    return " | ".join(
        [
            dish["dish_id"],
            dish["name"],
            f"₹{dish['price']}",
            dish["veg_type"],
            "Jain-friendly" if dish["jain_friendly"] else "not Jain-friendly",
            f"spice {dish['spice_level']}/5",
            f"allergens: {', '.join(dish['allergens']) or 'none'}",
            f"rating {dish['rating']}",
            f"{dish['eta_minutes']} min",
        ]
    )


def _for_model(result: dict[str, Any]) -> dict[str, Any]:
    """A tool result as the model sees it.

    Approval tokens stay out: the model can't use them and shouldn't quote them. Search results and
    menus are condensed, because every later step in the turn sends them again. MCP clients, the
    app, and the saved trace still get the full result.
    """
    hidden = ("confirmation_id", "recheck_token", "restaurants", "dishes")
    out = _compact({key: value for key, value in result.items() if key not in hidden})
    if result.get("dishes"):
        out["dishes"] = [_dish_line(dish) for dish in result["dishes"]]
    if restaurants := result.get("restaurants"):
        best = _best_matches(restaurants)
        out["restaurants"] = [
            {key: match[key] for key in MODEL_MATCH_FIELDS if key in match}
            | {"dishes": [_dish_line(dish) for dish in match["dishes"]]}
            for match in best
        ]
        if best != restaurants:
            out["note"] = (
                "Only the best matches at each restaurant are listed. For others, search more "
                "narrowly or use get_menu."
            )
    return out


def _payload(result: CallToolResult) -> dict[str, Any]:
    if isinstance(result.structured_content, dict):
        return result.structured_content
    text = " ".join(block.text for block in result.content if block.type == "text")
    return {"ok": not result.is_error, "reason": "invalid_input", "message": text}


def _refusal(reason: str, message: str) -> dict[str, Any]:
    return {"ok": False, "reason": reason, "message": message}


class Genie:
    def __init__(
        self,
        settings: Settings,
        commerce: CommerceService,
        accounts: AccountService,
        store: GenieStore,
        llm: LLM,
        mcp_app: ASGIApp,
    ) -> None:
        self._settings = settings
        self._commerce = commerce
        self._accounts = accounts
        self._store = store
        self._llm = llm
        self._mcp_app = mcp_app
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def close(self) -> None:
        await self._llm.close()

    # --- Entry points: one per thing a user can do in chat ---

    async def chat(self, user_id: str, token: str, message: str) -> AsyncIterator[Event]:
        async with self._lock(user_id):
            state = await run_in_threadpool(self._store.state, user_id)
            pending = state.pending_id is not None
            deterministic = pending and (constraints.is_yes(message) or constraints.is_no(message))
            if not deterministic and not self._llm.configured:
                yield Event("error", {"code": "genie_not_configured", "message": NOT_CONFIGURED})
                return

            history = await run_in_threadpool(self._store.history, user_id, HISTORY_MESSAGES)
            await run_in_threadpool(self._store.add_message, user_id, "user", message)
            turn = Turn(user_id, state)
            if not deterministic:
                action = self._converse(turn, token, message, history)
            elif constraints.is_yes(message):
                action = self._approve(turn, token)
            else:
                action = self._decline(turn)
            async for event in self._finish(turn, action):
                yield event

    async def preview(self, user_id: str, token: str) -> AsyncIterator[Event]:
        """The cart panel's Review order button. Needs no model."""
        async with self._lock(user_id):
            turn = Turn(user_id, await run_in_threadpool(self._store.state, user_id))
            async for event in self._finish(turn, self._preview_only(turn, token)):
                yield event

    async def confirm(self, user_id: str, token: str, pending_id: str) -> AsyncIterator[Event]:
        """The Confirm button. Approves only the preview it was drawn for."""
        async with self._lock(user_id):
            state = await run_in_threadpool(self._store.state, user_id)
            if state.pending_id != pending_id:
                yield Event(
                    "error",
                    {
                        "code": "stale_preview",
                        "message": "That preview has been replaced. Review the latest one instead.",
                    },
                )
                return
            await run_in_threadpool(self._store.add_message, user_id, "user", "Yes")
            turn = Turn(user_id, state)
            async for event in self._finish(turn, self._approve(turn, token)):
                yield event

    def _lock(self, user_id: str) -> asyncio.Lock:
        lock = self._locks.get(user_id)
        if lock is None:
            lock = self._locks[user_id] = asyncio.Lock()
        return lock

    def history(self, user_id: str) -> list[dict[str, Any]]:
        pending_id = self._store.state(user_id).pending_id
        if pending_id and not self._commerce.preview_is_live(user_id, pending_id):
            pending_id = None
        return [
            {
                "id": row.id,
                "role": row.role,
                "content": row.content,
                "tool_calls": row.tool_calls,
                "preview": row.meta.get("preview"),
                "order_id": row.meta.get("order_id"),
                "awaiting_yes": pending_id is not None
                and pending_id in _pending_ids(row.meta.get("preview")),
            }
            for row in self._store.history(user_id, 100)
        ]

    def clear(self, user_id: str) -> None:
        self._commerce.discard_previews(user_id)
        self._store.clear(user_id)

    def forget_request(self, user_id: str) -> None:
        """Limits like "under 300, no peanuts" belong to one order. Emptying the cart ends it."""
        self._store.update_state(
            user_id, pending_kind=None, pending_id=None, stated_budget=None, stated_allergens=[]
        )

    # --- Deterministic actions ---

    async def _approve(self, turn: Turn, token: str) -> AsyncIterator[Event]:
        """Act on a yes. The database, not the transcript, says whether the preview still holds."""
        pending_id = turn.state.pending_id or ""
        live = await run_in_threadpool(self._commerce.preview_is_live, turn.user_id, pending_id)
        async with self._mcp(token) as mcp:
            if not live:
                yield self._say(turn, "That preview is out of date, so here is a fresh one.")
                turn.needs_preview = True
            elif turn.state.pending_kind == "recheck":
                async for event in self._call(
                    turn, mcp, "preview_order", {"recheck_token": pending_id}
                ):
                    yield event
            else:
                async for event in self._call(
                    turn, mcp, "place_order", {"confirmation_id": pending_id}
                ):
                    yield event
                if turn.order:
                    yield self._say(
                        turn,
                        f"Your order from {turn.order['restaurant_name']} is placed: "
                        f"₹{turn.order['total_amount']:,}, about {turn.order['eta_minutes']} min. "
                        "I'll post updates here.",
                    )
                else:
                    yield self._say(
                        turn, turn.result.get("message") or "I couldn't place that order."
                    )
            async for event in self._ensure_preview(turn, mcp):
                yield event

    async def _decline(self, turn: Turn) -> AsyncIterator[Event]:
        await run_in_threadpool(self._commerce.discard_previews, turn.user_id)
        await self._set_pending(turn, None)
        yield self._say(
            turn, "Okay, I won't place it. Your cart is still here if you want changes."
        )

    async def _preview_only(self, turn: Turn, token: str) -> AsyncIterator[Event]:
        turn.needs_preview = True
        async with self._mcp(token) as mcp:
            async for event in self._ensure_preview(turn, mcp):
                yield event

    async def _ensure_preview(self, turn: Turn, mcp: Client) -> AsyncIterator[Event]:
        """Every cart change ends with a preview, whether or not the model remembered."""
        if not turn.needs_preview:
            return
        async for event in self._call(turn, mcp, "preview_order", self._with_budget(turn, {})):
            yield event
        if not turn.preview and turn.result.get("reason") != "empty_cart":
            message = turn.result.get("message") or "I couldn't preview this order."
            if turn.result.get("reason") == "budget":
                message += (
                    " Give me a new limit, say “go over”, or I can look for something cheaper."
                )
            yield self._say(turn, message)
        elif not turn.preview and not turn.text:
            yield self._say(turn, "Your cart is empty. What would you like to eat?")

    # --- The model loop ---

    async def _converse(
        self, turn: Turn, token: str, message: str, history: list[ChatMessage]
    ) -> AsyncIterator[Event]:
        cart = await run_in_threadpool(self._commerce.view_cart, turn.user_id)
        await self._remember_constraints(turn, message, cart_has_items=bool(cart.items))
        turn.unresolved = not history and not cart.items and constraints.is_unresolved(message)
        had_pending = turn.state.pending_id is not None
        system = f"{prompt.SYSTEM}\n" + prompt.context(
            profile=await run_in_threadpool(self._accounts.profile, turn.user_id),
            cart=cart,
            usual=await run_in_threadpool(self._commerce.usual, turn.user_id),
            suggestions=await run_in_threadpool(self._commerce.suggestions, turn.user_id),
            stated_budget=turn.state.stated_budget,
            stated_allergens=turn.state.stated_allergens,
            shown=_recently_shown(history),
            has_pending=had_pending,
            unresolved=turn.unresolved,
        )
        messages: list[Message] = [*_as_messages(history), UserMessage(message)]

        async with self._mcp(token) as mcp:
            tools = _model_tools((await mcp.list_tools()).tools)
            turn.tool_names = {tool.name for tool in tools}
            for _ in range(self._settings.genie_max_steps):
                step = Step()
                before = turn.text
                async for item in self._llm.stream(system, messages, tools, prefer=turn.provider):
                    match item:
                        case TextDelta(text):
                            yield self._say(turn, text, separate=turn.text == before)
                        case Restart():
                            turn.text = before
                            yield Event("text_reset", {"text": before})
                        case Step():
                            step = item
                turn.provider = step.provider
                turn.failures += step.failures
                turn.waited += step.waited
                turn.record(step.usage)
                if not step.tool_calls:
                    break
                results = []
                for call in step.tool_calls:
                    async for event in self._call(
                        turn, mcp, call.name, call.arguments, guarded=True
                    ):
                        yield event
                    results.append((call, _for_model(turn.result)))
                messages += [ModelMessage(step.text, step), ToolMessage(results)]
            else:
                yield self._say(turn, "I couldn't finish that. Could you ask in a simpler way?")
            async for event in self._ensure_preview(turn, mcp):
                yield event

        if had_pending and not turn.preview and turn.state.pending_id:
            async for event in self._remind(turn):
                yield event

    async def _remember_constraints(
        self, turn: Turn, message: str, *, cart_has_items: bool
    ) -> None:
        old_budget = turn.state.stated_budget
        budget = constraints.stated_budget(message)
        if budget is None and not constraints.drops_budget(message):
            budget = old_budget
        new_allergens = constraints.stated_allergens(message) - {*turn.state.stated_allergens}
        if budget == old_budget and not new_allergens:
            return
        turn.state = await run_in_threadpool(
            self._store.update_state,
            turn.user_id,
            stated_budget=budget,
            stated_allergens=sorted({*turn.state.stated_allergens, *new_allergens}),
        )
        if new_allergens:
            await run_in_threadpool(
                self._commerce.tighten_exclusions, turn.user_id, sorted(new_allergens)
            )
        raised = old_budget is not None and (budget is None or budget > old_budget)
        if cart_has_items and (turn.state.pending_id or raised):
            # The preview on screen was checked against the old limits, so a yes can't approve it.
            await run_in_threadpool(self._commerce.discard_previews, turn.user_id)
            await self._set_pending(turn, None)
            turn.needs_preview = True

    async def _remind(self, turn: Turn) -> AsyncIterator[Event]:
        """Keep the last question on screen the one a "yes" will answer."""
        pending_id = turn.state.pending_id or ""
        if await run_in_threadpool(self._commerce.preview_is_live, turn.user_id, pending_id):
            cart = await run_in_threadpool(self._commerce.view_cart, turn.user_id)
            yield self._say(
                turn,
                f"Your ₹{cart.total_amount:,} order from {cart.restaurant_name} is still waiting. "
                "Reply yes to "
                + (
                    "go to the final check."
                    if turn.state.pending_kind == "recheck"
                    else "place it."
                ),
            )

    # --- Tool calls ---

    def _guard(
        self, turn: Turn, name: str, arguments: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Apply what the user said to a call the model proposed, or refuse the call."""
        if name == "place_order" or (name == "preview_order" and arguments.get("recheck_token")):
            return arguments, _refusal(
                "user_confirmation_required",
                "Only the user can approve this. The app will act when they reply yes.",
            )
        if name not in turn.tool_names:
            return arguments, _refusal("not_found", f"There is no tool named {name}.")
        if turn.unresolved and name in ("add_to_cart", "preview_order"):
            return arguments, _refusal(
                "needs_clarification",
                "The user hasn't said what they want. Ask one question first.",
            )
        if (
            name in ("search_restaurants", "get_menu", "add_to_cart")
            and turn.state.stated_allergens
        ):
            given = arguments.get("exclude_allergens") or []
            arguments = arguments | {
                "exclude_allergens": sorted({*given, *turn.state.stated_allergens})
            }
        if name == "preview_order":
            arguments = self._with_budget(turn, arguments)
        return arguments, None

    @staticmethod
    def _with_budget(turn: Turn, arguments: dict[str, Any]) -> dict[str, Any]:
        stated = turn.state.stated_budget
        if stated is None:
            return arguments
        given = arguments.get("max_total")
        return arguments | {"max_total": min(given, stated) if isinstance(given, int) else stated}

    async def _call(
        self,
        turn: Turn,
        mcp: Client,
        name: str,
        arguments: dict[str, Any],
        *,
        guarded: bool = False,
    ) -> AsyncIterator[Event]:
        """Run one tool, stream its trace, and leave the payload in turn.result."""
        refusal = None
        if guarded:
            arguments, refusal = self._guard(turn, name, arguments)
        call_id = len(turn.trace)
        yield Event("tool_start", {"id": call_id, "name": name, "arguments": arguments})
        started = time.perf_counter()
        turn.result = refusal or _payload(await mcp.call_tool(name, arguments))
        entry = {
            "id": call_id,
            "name": name,
            "arguments": arguments,
            "ok": bool(turn.result.get("ok")),
            "result": _compact(turn.result),
            "ms": round((time.perf_counter() - started) * 1000),
        }
        turn.trace.append(entry)
        yield Event("tool_end", entry)
        if refusal is None:
            await self._after_call(turn, name)
            if name == "add_to_cart":
                yield Event("cart", turn.result)
            elif name == "place_order" and turn.order:
                cart = await run_in_threadpool(self._commerce.view_cart, turn.user_id)
                yield Event("cart", cart.model_dump(mode="json"))
            if name in ("place_order", "track_order", "cancel_order") and turn.result.get("ok"):
                yield Event("order", turn.result)

    async def _after_call(self, turn: Turn, name: str) -> None:
        """Keep the yes-gate in step with what actually happened."""
        ok = bool(turn.result.get("ok"))
        if name == "add_to_cart" and ok:
            turn.preview = None
            turn.needs_preview = True
            await self._set_pending(turn, None)
        elif name == "preview_order":
            turn.needs_preview = False
            turn.preview = PreviewOut.model_validate(turn.result) if ok else None
            await self._set_pending(turn, turn.preview)
        elif name == "place_order":
            await self._set_pending(turn, None)
            if ok:
                turn.order = turn.result
                turn.state = await run_in_threadpool(
                    self._store.update_state, turn.user_id, stated_budget=None, stated_allergens=[]
                )

    async def _set_pending(self, turn: Turn, preview: PreviewOut | None) -> None:
        pending_id = (preview.confirmation_id or preview.recheck_token) if preview else None
        kind = None
        if preview and pending_id:
            kind = "confirm" if preview.confirmation_id else "recheck"
        turn.state = await run_in_threadpool(
            self._store.update_state, turn.user_id, pending_kind=kind, pending_id=pending_id
        )

    @asynccontextmanager
    async def _mcp(self, token: str) -> AsyncIterator[Client]:
        """A real MCP session over HTTP semantics, served in-process: same auth, same tools."""
        try:
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=self._mcp_app),
                headers={"Authorization": f"Bearer {token}"},
                timeout=30,
            ) as http:
                transport = streamable_http_client("http://localhost/mcp", http_client=http)
                async with Client(transport) as client:
                    yield client
        except BaseExceptionGroup as group:
            # The MCP client runs in task groups, which wrap a model error raised inside them.
            if model_errors := group.subgroup(LLMError):
                raise _first_leaf(model_errors) from group
            raise

    # --- Output ---

    @staticmethod
    def _say(turn: Turn, text: str, *, separate: bool = True) -> Event:
        if separate and turn.text:
            text = "\n\n" + text.lstrip()
        turn.text += text
        return Event("text", {"delta": text})

    async def _finish(self, turn: Turn, action: AsyncIterator[Event]) -> AsyncIterator[Event]:
        """Stream an action, then save and summarize the turn even if the model failed midway."""
        failed = False
        try:
            async for event in action:
                yield event
        except LLMError as exc:
            failed = True
            turn.failures += exc.failures
            turn.waited += exc.waited
            logger.warning("Genie turn failed: %s", exc)
            message = "I couldn't reach my language model just now. Please try again in a moment."
            if turn.trace:
                message += " Your cart shows anything I had already changed."
            turn.text = f"{turn.text}\n\n{message}".strip()
            yield Event("error", {"code": "model_unavailable", "message": message})

        preview = turn.preview.model_dump(mode="json") if turn.preview else None
        if preview:
            yield Event("preview", preview)
        meta: dict[str, Any] = {}
        if preview:
            meta["preview"] = preview
        if turn.order:
            meta["order_id"] = turn.order["order_id"]
        if failed:
            meta["failed"] = True
        reply = turn.text
        if turn.preview:
            reply = f"{reply}\n\n{prompt.preview_text(turn.preview)}".strip()
        message_id = await run_in_threadpool(
            self._store.add_message, turn.user_id, "assistant", turn.text, turn.trace, meta
        )
        costs = [cost_usd(usage) for usage in turn.usage.values()]
        yield Event(
            "done",
            {
                "message_id": message_id,
                "reply": reply,
                "ok": not failed,
                "tool_calls": len(turn.trace),
                "models": list(turn.usage),
                "input_tokens": sum(u.input_tokens for u in turn.usage.values()),
                "output_tokens": sum(u.output_tokens for u in turn.usage.values()),
                "cost_usd": None if None in costs else sum(c for c in costs if c is not None),
                "latency_ms": round((time.perf_counter() - turn.started) * 1000),
                "model_wait_ms": round(turn.waited * 1000),
                "provider_errors": [asdict(failure) for failure in turn.failures],
            },
        )


def _first_leaf(group: BaseExceptionGroup) -> BaseException:
    first = group.exceptions[0]
    return _first_leaf(first) if isinstance(first, BaseExceptionGroup) else first


def _pending_ids(preview: dict[str, Any] | None) -> tuple[Any, ...]:
    return (preview.get("confirmation_id"), preview.get("recheck_token")) if preview else ()


def _model_tools(tools: list[Any]) -> list[ToolSpec]:
    """The published tools, minus the two abilities that belong to the user."""
    specs = []
    for tool in tools:
        if tool.name == "place_order":
            continue
        schema = copy.deepcopy(tool.input_schema)
        if tool.name == "preview_order":
            schema.get("properties", {}).pop("recheck_token", None)
        specs.append(ToolSpec(tool.name, tool.description or "", schema))
    return specs


def _as_messages(history: list[ChatMessage]) -> list[Message]:
    messages: list[Message] = []
    for row in history:
        if row.role == "user":
            messages.append(UserMessage(row.content))
            continue
        text = row.content
        if preview := row.meta.get("preview"):
            text = f"{text}\n\n{prompt.preview_text(PreviewOut.model_validate(preview))}".strip()
        if order_id := row.meta.get("order_id"):
            text = f"{text}\nOrder ID: {order_id}"
        if messages and text:
            messages.append(ModelMessage(text))
    return messages


def _recently_shown(history: list[ChatMessage]) -> list[dict[str, Any]]:
    """Dishes from recent searches, newest first, so "the second one" can be resolved to an ID."""
    shown: dict[str, dict[str, Any]] = {}
    for row in reversed(history[-6:]):
        for call in row.tool_calls:
            result = call.get("result", {})
            # The same cut the model saw, so every dish it could have named is here.
            groups = _best_matches(result.get("restaurants", [])) or [
                {**result.get("restaurant", {}), "dishes": result.get("dishes", [])}
            ]
            for group in groups:
                for dish in group.get("dishes", []):
                    shown.setdefault(
                        dish["dish_id"],
                        {
                            "dish_id": dish["dish_id"],
                            "name": dish["name"],
                            "price": dish["price"],
                            "spice": dish["spice_level"],
                            "restaurant": group.get("name"),
                        },
                    )
    return list(shown.values())[:SHOWN_DISHES]
