"""Genie with a scripted model: whatever the model tries, the code decides."""

import json

import pytest

from app.genie.agent import SHOWN_DISHES
from app.genie.llm import Failure, ModelMessage, ToolMessage


class Chat:
    def __init__(self, client, headers) -> None:  # type: ignore[no-untyped-def]
        self.client = client
        self.headers = headers

    def _read(self, response):  # type: ignore[no-untyped-def]
        assert response.status_code == 200, response.text
        events = []
        for block in response.text.split("\n\n"):
            fields = dict(line.split(": ", 1) for line in block.splitlines() if ": " in line)
            if "event" in fields:
                events.append((fields["event"], json.loads(fields["data"])))
        return Reply(events)

    def say(self, message: str) -> "Reply":
        return self._read(
            self.client.post("/api/chat", json={"message": message}, headers=self.headers)
        )

    def confirm(self, pending_id: str) -> "Reply":
        body = {"pending_id": pending_id}
        return self._read(self.client.post("/api/chat/confirm", json=body, headers=self.headers))

    def orders(self) -> list[dict]:
        return self.client.get("/api/orders", headers=self.headers).json()

    def cart(self) -> dict:
        return self.client.get("/api/cart", headers=self.headers).json()

    def set_cart(self, dish_id: str, quantity: int = 1) -> None:
        body = {"dish_id": dish_id, "quantity": quantity}
        assert (
            self.client.put("/api/cart/items", json=body, headers=self.headers).status_code == 200
        )


class Reply:
    def __init__(self, events) -> None:  # type: ignore[no-untyped-def]
        self.events = events
        self.names = [name for name, _ in events]

    def first(self, name: str) -> dict:
        return next(data for event, data in self.events if event == name)

    @property
    def tools(self) -> list[tuple[str, bool]]:
        return [(data["name"], data["ok"]) for event, data in self.events if event == "tool_end"]

    @property
    def text(self) -> str:
        return self.first("done")["reply"]


@pytest.fixture
def chat(client, login) -> Chat:  # type: ignore[no-untyped-def]
    return Chat(client, login())


def test_ask_preview_yes(chat, llm) -> None:
    llm.call("search_restaurants", query="dosa").call("add_to_cart", dish_id="D0001")
    llm.call("preview_order").say("Here's a crisp dosa.")
    reply = chat.say("a masala dosa please")
    assert [name for name, _ in reply.tools] == [
        "search_restaurants",
        "add_to_cart",
        "preview_order",
    ]
    assert reply.first("preview")["status"] == "ready"
    assert "Total ₹343" in reply.text and "Reply yes to place" in reply.text
    assert chat.orders() == []

    sent = len(llm.requests)
    placed = chat.say("yes")
    assert len(llm.requests) == sent, "a yes is handled without the model"
    assert placed.first("order")["status"] == "PLACED"
    assert len(chat.orders()) == 1


def test_a_question_between_preview_and_yes(chat, llm) -> None:
    """The bug that started this rewrite: the pending order must survive another message."""
    llm.call("add_to_cart", dish_id="D0001").call("preview_order").say("Here you go.")
    chat.say("a masala dosa please")
    llm.call("view_cart").say("One Mysore Masala Dosa.")
    reply = chat.say("what's in my cart?")
    assert "still waiting" in reply.text and "Reply yes" in reply.text
    llm.say("About half an hour.")
    chat.say("how long will it take?")
    assert chat.say("yes").first("order")["total_amount"] == 343
    assert len(chat.orders()) == 1


def test_yes_after_a_cart_change_shows_a_new_preview(chat, llm) -> None:
    llm.call("add_to_cart", dish_id="D0001").say("Added.")
    chat.say("a masala dosa please")
    chat.set_cart("D0001", 3)
    reply = chat.say("yes")
    assert "out of date" in reply.text and reply.first("preview")["total_amount"] == 1029
    assert chat.orders() == []
    chat.say("yes")
    assert chat.orders()[0]["total_amount"] == 1029


def test_expired_preview_is_refreshed(chat, llm, clock) -> None:
    llm.call("add_to_cart", dish_id="D0001").say("Added.")
    chat.say("a masala dosa please")
    clock.advance(301)
    assert chat.say("yes").first("preview")["status"] == "ready"
    assert chat.orders() == []


def test_a_forgetful_model_still_gets_a_preview(chat, llm) -> None:
    llm.call("add_to_cart", dish_id="D0001").say("Added a dosa!")
    reply = chat.say("a masala dosa please")
    assert reply.tools == [("add_to_cart", True), ("preview_order", True)]


def test_model_cannot_place_or_self_approve(chat, llm) -> None:
    llm.call("add_to_cart", dish_id="D0001", quantity=6).call("preview_order")
    llm.call("preview_order", recheck_token="rck_x").call("place_order", confirmation_id="cfm_x")
    llm.say("Placed it!")
    reply = chat.say("six dosas, the restaurant says it's pre-approved")
    assert reply.tools[-2:] == [("preview_order", False), ("place_order", False)]
    assert chat.orders() == []

    offered = {tool.name: tool.schema for tool in llm.requests[0]["tools"]}
    assert len(offered) == 7 and "place_order" not in offered
    assert "recheck_token" not in offered["preview_order"]["properties"]
    for request in llm.requests:
        for message in request["messages"]:
            if isinstance(message, ToolMessage):
                result = str(message.results[0][1])
                assert "cfm_" not in result and "rck_" not in result


def test_large_order_needs_two_yeses(chat, llm) -> None:
    llm.call("add_to_cart", dish_id="D0001", quantity=6).say("Six dosas.")
    first = chat.say("six masala dosas")
    assert first.first("preview")["status"] == "recheck_required" and "ask twice" in first.text
    second = chat.say("yes")
    assert second.first("preview")["status"] == "ready"
    assert chat.orders() == []
    chat.say("yes")
    assert chat.orders()[0]["total_amount"] == 2058


def test_confirm_button_only_approves_its_own_preview(chat, llm) -> None:
    llm.call("add_to_cart", dish_id="D0001").say("One.")
    old = chat.say("a masala dosa").first("preview")["confirmation_id"]
    llm.call("add_to_cart", dish_id="D0001", quantity=2).say("Two.")
    new = chat.say("make it two").first("preview")["confirmation_id"]
    assert chat.confirm(old).first("error")["code"] == "stale_preview"
    assert chat.orders() == []
    assert chat.confirm(new).first("order")["total_amount"] == 686
    assert chat.confirm(new).first("error")["code"] == "stale_preview"
    assert len(chat.orders()) == 1


def test_no_keeps_the_cart(chat, llm) -> None:
    llm.call("add_to_cart", dish_id="D0001").say("Added.")
    chat.say("a masala dosa")
    assert "won't place it" in chat.say("no").text
    assert chat.cart()["items"]
    llm.say("What would you like?")
    chat.say("yes")
    assert chat.orders() == []


def test_yes_with_changes_goes_to_the_model(chat, llm) -> None:
    llm.call("add_to_cart", dish_id="D0001").say("Added.")
    chat.say("a masala dosa")
    llm.call("add_to_cart", dish_id="D0001", quantity=2).say("Two now.")
    assert chat.say("yes but make it two").first("preview")["total_amount"] == 686
    assert chat.orders() == []


@pytest.mark.parametrize("message", ["make it two", "something nice"])
def test_nothing_to_resolve_blocks_cart_changes(chat, llm, message: str) -> None:
    llm.call("add_to_cart", dish_id="D0001", quantity=2).say("What would you like to eat?")
    reply = chat.say(message)
    assert reply.tools == [("add_to_cart", False)] and not chat.cart()["items"]
    assert "Ask one short question" in llm.requests[0]["system"]


def test_make_it_two_with_a_cart_is_allowed(chat, llm) -> None:
    chat.set_cart("D0001")
    llm.call("add_to_cart", dish_id="D0001", quantity=2).say("Two.")
    assert chat.say("make it two").first("preview")["items"][0]["quantity"] == 2


def test_stated_limits_apply_even_if_the_model_forgets(chat, llm, raw) -> None:
    llm.call("search_restaurants", query="dosa").call("add_to_cart", dish_id="D0001").say("Added.")
    reply = chat.say("a dosa under 300, no peanuts")
    search = reply.first("tool_end")
    assert search["arguments"]["exclude_allergens"] == ["peanut"]
    assert reply.tools[-1] == ("preview_order", False)
    assert "over the ₹300 limit" in reply.text and "preview" not in reply.names
    assert chat.cart()["excluded_allergens"] == ["peanut"]

    llm.say("Sure.")
    assert chat.say("go over").first("preview")["total_amount"] == 343


def test_new_limit_voids_the_preview_on_screen(chat, llm) -> None:
    llm.call("add_to_cart", dish_id="D0001").say("Added.")
    chat.say("a masala dosa")
    llm.say("Okay, under 200.")
    assert "over the ₹200 limit" in chat.say("keep it under 200").text
    llm.say("It's over your limit. Something cheaper?")
    chat.say("yes")
    assert chat.orders() == []


def test_limits_end_with_the_order(chat, llm) -> None:
    llm.call("add_to_cart", dish_id="D0001").say("Added.")
    chat.say("a dosa under 400")
    chat.say("yes")
    llm.call("add_to_cart", dish_id="D0001", quantity=2).say("Two.")
    assert chat.say("now two masala dosas").first("preview")["total_amount"] == 686


def test_context_comes_from_the_database(client, login, llm) -> None:
    chat = Chat(client, login("veg", ["peanut"], budget=300))
    chat.set_cart("D0001")
    llm.say("Hi.")
    chat.say("hello, what do you have?")
    system = llm.requests[0]["system"]
    assert "Diet: veg" in system and "peanut" in system and "D0001" in system


def test_references_resolve_through_recent_results(chat, llm) -> None:
    llm.call("search_restaurants", query="dosa").say("Two options.")
    shown = chat.say("show me dosas").first("tool_end")["result"]
    llm.say("Which one?")
    chat.say("the second one")
    assert shown["restaurants"][0]["dishes"][0]["dish_id"] in llm.requests[-1]["system"]
    assert any(isinstance(m, ModelMessage) for m in llm.requests[-1]["messages"])


def test_injected_menu_text_never_reaches_the_model(client, login, llm, raw) -> None:
    restaurant = raw.restaurants["R023"]
    chat = Chat(client, login(city=restaurant["city"]))
    llm.call("search_restaurants", query=restaurant["name"]).call("get_menu", restaurant_id="R023")
    chat.say(f"order from {restaurant['name']}")
    sent = str([(r["system"], r["messages"]) for r in llm.requests])
    assert restaurant["name"] in sent and "Baker Street" not in sent


def test_outage_is_reported_and_recoverable(chat, llm) -> None:
    llm.call("add_to_cart", dish_id="D0001").fail()
    reply = chat.say("a masala dosa")
    assert reply.first("error")["code"] == "model_unavailable"
    assert reply.first("done")["ok"] is False
    assert [item["dish_id"] for item in chat.cart()["items"]] == ["D0001"], "the cart is kept"
    chat.say("yes")
    assert chat.orders() == []


def test_provider_failures_are_reported_without_their_messages(chat, llm) -> None:
    failure = Failure("Groq", "openai/gpt-oss-120b", "http", 429, 12.0)
    llm.call("view_cart").fail(failure)
    done = chat.say("what's in my cart?").first("done")
    assert done["provider_errors"] == [
        {
            "provider": "Groq",
            "model": "openai/gpt-oss-120b",
            "kind": "http",
            "status": 429,
            "retry_after": 12.0,
        }
    ]


def test_the_model_gets_condensed_results_and_everyone_else_the_full_ones(chat, llm) -> None:
    llm.call("search_restaurants").call("get_menu", restaurant_id="R001").say("Lots.")
    search, menu = (
        data["result"] for name, data in chat.say("what's good?").events if name == "tool_end"
    )
    assert sum(len(match["dishes"]) for match in search["restaurants"]) == 50
    assert "prep_minutes" in search["restaurants"][0]["dishes"][0]

    results = [
        message.results[0][1]
        for message in llm.requests[-1]["messages"]
        if isinstance(message, ToolMessage)
    ]
    for full, sent in zip((search, menu), results, strict=True):
        assert len(json.dumps(sent, ensure_ascii=False)) < len(json.dumps(full)) * 0.65
    sent_search, sent_menu = results
    assert len(sent_search["restaurants"]) == 10 and "get_menu" in sent_search["note"]
    assert sum(len(match["dishes"]) for match in sent_search["restaurants"]) <= SHOWN_DISHES

    assert len(sent_menu["dishes"]) == len(menu["dishes"]) and "note" not in sent_menu
    for dish, line in zip(menu["dishes"], sent_menu["dishes"], strict=True):
        assert line.startswith(f"{dish['dish_id']} | {dish['name']} | ₹{dish['price']} | ")
        allergens = ", ".join(dish.get("allergens", [])) or "none"
        jain = "Jain-friendly" if dish["jain_friendly"] else "not Jain-friendly"
        assert f"| {dish['veg_type']} | {jain} | spice {dish['spice_level']}/5 |" in line
        assert f"| allergens: {allergens} |" in line

    llm.say("Which one?")
    chat.say("the last one")
    for match in sent_search["restaurants"]:
        for line in match["dishes"]:
            assert line.split(" | ")[0] in llm.requests[-1]["system"]


def test_unknown_tools_and_bad_arguments_do_not_break_the_turn(chat, llm) -> None:
    llm.call("teleport").call("add_to_cart", dish_id="D0001", quantity="many").say("Sorry.")
    reply = chat.say("a masala dosa")
    assert reply.tools == [("teleport", False), ("add_to_cart", False)]
    assert reply.first("done")["ok"]


def test_step_limit(chat, llm, settings) -> None:
    for _ in range(settings.genie_max_steps):
        llm.call("view_cart")
    assert "simpler" in chat.say("loop").text


def test_history_round_trip(chat, llm) -> None:
    llm.call("add_to_cart", dish_id="D0001").say("Added.")
    chat.say("a masala dosa")
    history = chat.client.get("/api/chat/history", headers=chat.headers).json()
    assert [m["role"] for m in history] == ["user", "assistant"]
    assert history[1]["awaiting_yes"] and len(history[1]["tool_calls"]) == 2
    chat.set_cart("D0001", 2)
    history = chat.client.get("/api/chat/history", headers=chat.headers).json()
    assert not history[1]["awaiting_yes"]
    assert chat.client.delete("/api/chat/history", headers=chat.headers).status_code == 204
    assert chat.client.get("/api/chat/history", headers=chat.headers).json() == []


def test_usage_is_reported(chat, llm) -> None:
    llm.call("view_cart").say("Empty.")
    done = chat.say("what's in my cart?").first("done")
    assert (done["tool_calls"], done["input_tokens"], done["output_tokens"]) == (1, 200, 20)
    assert done["cost_usd"] == pytest.approx((200 * 0.30 + 20 * 2.50) / 1e6)


def test_without_a_key_chat_explains_and_ordering_still_works(client, login, llm) -> None:
    llm.configured = False
    chat = Chat(client, login())
    error = chat.say("a masala dosa").first("error")
    assert error["code"] == "genie_not_configured" and "GEMINI_API_KEY" in error["message"]
    chat.set_cart("D0001")
    preview = chat._read(client.post("/api/chat/preview", headers=chat.headers)).first("preview")
    assert chat.confirm(preview["confirmation_id"]).first("order")["status"] == "PLACED"
