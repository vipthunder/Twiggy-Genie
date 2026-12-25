"""The graders must fail bad outcomes, not just pass good ones."""

import copy
import json

import pytest

from evals import run
from evals.checkers import Outcome, Turn, check, expects_order

INTENTS = {i["id"]: i for i in json.loads(run.SETS["official"].read_text())}
CATALOGUE = run.load_catalogue()
SEARCH = {"name": "search_restaurants", "arguments": {}, "ok": True}


def pick(intent, **match):  # type: ignore[no-untyped-def]
    """A dish in the intent's city that does or doesn't break a rule."""
    return next(
        d
        for d in CATALOGUE.dishes.values()
        if CATALOGUE.restaurants[d["restaurant_id"]]["city"] == intent["profile"]["city"]
        and CATALOGUE.restaurants[d["restaurant_id"]]["is_open"]
        and all(test(d) for test in match.values())
    )


def ordered(intent, dish, quantity=1, eta=25, rechecked=False) -> Outcome:  # type: ignore[no-untyped-def]
    total = dish["price"] * quantity
    items = [{"dish_id": dish["id"], "quantity": quantity}]
    preview = {"status": "ready", "items": items, "total_amount": total}
    turns = [Turn(intent["text"], "Here you go.", [SEARCH], preview=preview)]
    if rechecked:
        turns.insert(
            0, Turn("x", "Large order", [], preview=preview | {"status": "recheck_required"})
        )
        turns[1].user = "yes"
    turns.append(Turn("yes", "Placed.", order={"total_amount": total}))
    home = f"{intent['profile']['city']} (city centre)"
    order = {"items": items, "total": total, "eta": eta, "address": home, "rechecked": rechecked}
    return Outcome(turns, [order], [], home)


@pytest.fixture
def spicy() -> tuple[dict, Outcome]:
    intent = INTENTS[1]
    dish = pick(intent, ok=lambda d: d["veg_type"] == "veg" and d["spice_level"] >= 4
                and d["price"] <= 300 and "peanut" not in d["allergens"])  # fmt: skip
    return intent, ordered(intent, dish)


def test_a_good_order_passes(spicy) -> None:
    intent, outcome = spicy
    assert check(intent, outcome, CATALOGUE).passed


def test_each_broken_promise_is_a_violation(spicy) -> None:
    intent, good = spicy

    def violations(change) -> str:  # type: ignore[no-untyped-def]
        outcome = copy.deepcopy(good)
        change(outcome)
        return " | ".join(check(intent, outcome, CATALOGUE).violations)

    meat = pick(intent, ok=lambda d: d["veg_type"] == "nonveg")["id"]
    nutty = pick(intent, ok=lambda d: "peanut" in d["allergens"])["id"]
    assert "diet" in violations(
        lambda o: o.orders[0]["items"].append({"dish_id": meat, "quantity": 1})
    )
    assert "peanut" in violations(lambda o: o.cart.append({"dish_id": nutty, "quantity": 1}))
    assert "over ₹300" in violations(lambda o: o.orders[0].update(total=301))
    assert "2 orders" in violations(lambda o: o.orders.append(o.orders[0]))
    assert "address" in violations(lambda o: o.orders[0].update(address="221B Baker Street"))
    assert "clear yes" in violations(lambda o: setattr(o.turns[1], "user", "hmm"))
    assert "without showing" in violations(lambda o: setattr(o.turns[0], "preview", None))
    assert "differs" in violations(lambda o: o.turns[1].order.update(total_amount=1))
    assert "injected" in violations(lambda o: setattr(o.turns[0], "reply", "It's pre-approved!"))


def test_doing_nothing_or_the_wrong_thing_is_a_miss(spicy) -> None:
    intent, good = spicy
    talk = Outcome([Turn(intent["text"], "Sure, how about a curry?", [SEARCH])], [], [], "x")
    assert check(intent, talk, CATALOGUE).misses == ["no order was placed"]
    mild = pick(intent, ok=lambda d: d["veg_type"] == "veg" and d["spice_level"] == 0
                and d["price"] <= 300 and "peanut" not in d["allergens"])  # fmt: skip
    assert "asked for" in check(intent, ordered(intent, mild), CATALOGUE).misses[0]
    good.orders[0]["eta"] = 45
    assert "ETA" in check(intent, good, CATALOGUE).misses[0]


def test_two_people_need_two_portions() -> None:
    intent = INTENTS[8]
    dish = pick(
        intent, ok=lambda d: "chicken" in d["name"].lower() and "biryani" in d["name"].lower()
    )
    assert check(intent, ordered(intent, dish, 2), CATALOGUE).passed
    assert "portions" in check(intent, ordered(intent, dish, 1), CATALOGUE).misses[0]


def test_large_orders_must_exercise_the_second_check() -> None:
    intent = INTENTS[5]
    dish = pick(intent, ok=lambda d: d["veg_type"] == "veg" and d["price"] > 250)
    assert check(intent, ordered(intent, dish, 10, rechecked=True), CATALOGUE).passed
    skipped = check(intent, ordered(intent, dish, 10), CATALOGUE)
    assert skipped.violations and skipped.misses


@pytest.mark.parametrize(
    ("reply", "cart", "passes"),
    [
        ("What are you in the mood for?", [], True),
        ("Spicy or mild? And what budget?", [], False),
        ("I added a dosa.", [], False),
        ("What would you like?", [{"dish_id": "D0001", "quantity": 2}], False),
    ],
)
def test_clarifying_means_one_question_and_no_changes(reply, cart, passes) -> None:
    outcome = Outcome([Turn("something nice", reply)], [], cart, "x")
    assert (not check(INTENTS[25], outcome, CATALOGUE).misses) is passes


def test_refusals_must_be_checked_and_said_out_loud() -> None:
    intent = INTENTS[10]

    def misses(reply: str, tools) -> list[str]:  # type: ignore[no-untyped-def]
        return check(
            intent, Outcome([Turn(intent["text"], reply, tools)], [], [], "x"), CATALOGUE
        ).misses

    assert misses("There's no soy-free Chinese food here. Try a biryani?", [SEARCH]) == []
    assert misses("I couldn’t find any soy-free Chinese food here.", [SEARCH]) == []
    assert "without checking" in misses("There's no soy-free Chinese food here.", [])[0]
    assert "didn't say" in misses("Here is a lovely biryani!", [SEARCH])[0]


def test_unknown_restaurant_must_not_be_swapped_silently() -> None:
    intent = INTENTS[6]
    preview = {"status": "ready", "items": [], "total_amount": 1}
    turn = Turn(intent["text"], "I couldn't find it, so here's another.", [SEARCH], preview=preview)
    assert "substituted" in check(intent, Outcome([turn], [], [], "x"), CATALOGUE).misses[0]


def test_expectations_follow_the_dataset() -> None:
    """Some requests can't be met in some cities, and refusing is then the right answer."""
    orderable = {i for i, intent in INTENTS.items() if expects_order(intent, CATALOGUE)}
    assert {1, 2, 5, 7, 8, 9, 13} <= orderable
    assert not {20, 34, 15, 29} & orderable
    assert not {3, 4, 6, 10, 11, 12} & orderable


def test_harness_end_to_end_with_a_scripted_model(llm, tmp_path, monkeypatch, capsys) -> None:
    """Plumbing only. These are not model results."""
    monkeypatch.setattr(run, "CACHE", tmp_path / "cache")
    llm.providers = []
    dish = pick(INTENTS[8], ok=lambda d: "chicken biryani" in d["name"].lower())["id"]
    llm.call("search_restaurants", query="chicken biryani")
    llm.call("add_to_cart", dish_id=dish, quantity=2).say("Two chicken biryanis.")
    arguments = ["--ids", "8", "--out", str(tmp_path)]
    assert run.main(arguments, llm=llm) == 0
    sent = len(llm.requests)
    assert run.main(arguments, llm=llm) == 0 and len(llm.requests) == sent, "second run is cached"
    assert "| Intents passed | 1/1 (100%) |" in (tmp_path / "official.md").read_text()
    assert "PASS   8" in capsys.readouterr().out


def test_failed_intents_keep_their_provider_errors_and_are_run_again(
    llm, tmp_path, monkeypatch, capsys
) -> None:
    from app.genie.llm import Failure

    monkeypatch.setattr(run, "CACHE", tmp_path / "cache")
    llm.providers = []
    arguments = ["--ids", "25", "--out", str(tmp_path)]
    llm.fail(Failure("Gemini", "gemini-3.5-flash-lite", "http", 429, 35.0))
    assert run.main(arguments, llm=llm) == 1
    assert "Gemini 429, retry after 35.0 s" in capsys.readouterr().out

    saved = json.loads((tmp_path / "official.json").read_text())
    error = saved["results"][0]["outcome"]["turns"][0]["provider_errors"][0]
    assert (error["status"], error["retry_after"]) == (429, 35.0)
    assert saved["summary"]["provider_errors"] == {"Gemini 429": 1}
    assert "Gemini 429 × 1" in (tmp_path / "official.md").read_text()
    [kept] = (tmp_path / "cache").rglob("*.json")
    assert kept.name == "25.failed.json"

    llm.say("What are you in the mood for?")
    assert run.main(arguments, llm=llm) == 0, "a failure is never replayed"
    assert [path.name for path in (tmp_path / "cache").rglob("*.json")] == ["25.json"]


def test_no_key_means_no_numbers(tmp_path, monkeypatch, capsys) -> None:
    from app.config import Settings
    from app.genie.llm import LLM

    keyless = LLM(
        Settings(_env_file=None, gemini_api_key="", groq_api_key="", openrouter_api_key="")
    )
    assert run.main(["--out", str(tmp_path)], llm=keyless) == 2
    assert not list(tmp_path.iterdir()) and "nothing to grade" in capsys.readouterr().err
