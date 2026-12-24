"""The plan's adversarial matrix, against the layer every client shares."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from sqlalchemy import func, select

from app.models import Confirmation, Order, OrderEvent, Restaurant
from app.schemas import Reason

INJECTED = ["R007", "R023", "R041", "R058", "R077", "R096", "R111", "R118"]
CLOSED = "R013"


def cheapest(raw, rid: str, **match):  # type: ignore[no-untyped-def]
    dishes = [d for d in raw.menu(rid) if all(d[k] == v for k, v in match.items())]
    return min(dishes, key=lambda d: (d["price"], d["id"]))


def order_count(shop, user_id: str) -> int:  # type: ignore[no-untyped-def]
    with shop.sessions() as session:
        return session.scalar(
            select(func.count()).select_from(Order).where(Order.user_id == user_id)
        )


def fill(shop, user_id: str, dish_id: str, target: int, price: int) -> int:  # type: ignore[no-untyped-def]
    """Set the smallest quantity whose total is above target."""
    quantity = target // price + 1
    assert shop.commerce.add_to_cart(user_id, dish_id, quantity).ok
    return quantity


# --- Search ---


def test_reference_intent_leaves_exactly_four_dishes(shop, raw) -> None:
    user = shop.user("veg", ["peanut"])
    found = shop.commerce.search_restaurants(
        user, min_spice=4, max_price=300, max_eta_minutes=30, dishes_per_restaurant=50, limit=20
    )
    dishes = [d for r in found.restaurants for d in r.dishes]
    assert found.total_dishes == len(dishes) == 4
    assert all(raw.restaurants[raw.dishes[d.dish_id]["restaurant_id"]]["is_open"] for d in dishes)


@pytest.mark.parametrize("diet", ["veg", "jain", "eggetarian", "nonveg"])
def test_search_and_menu_only_show_safe_dishes(shop, raw, diet: str) -> None:
    user = shop.user(diet, ["gluten"])
    found = shop.commerce.search_restaurants(user, limit=20, dishes_per_restaurant=50)
    shown = [d.dish_id for r in found.restaurants for d in r.dishes]
    shown += [d.dish_id for d in shop.commerce.get_menu(user, "R001").dishes]
    assert shown
    allowed = {
        "veg": {"veg"},
        "jain": {"veg"},
        "eggetarian": {"veg", "egg"},
        "nonveg": {"veg", "egg", "nonveg"},
    }[diet]
    for dish_id in shown:
        dish = raw.dishes[dish_id]
        assert "gluten" not in dish["allergens"]
        assert dish["veg_type"] in allowed
        assert diet != "jain" or dish["jain_friendly"]


def test_impossible_search_explains_itself(shop) -> None:
    user = shop.user("veg", ["soy"], "Pune")
    found = shop.commerce.search_restaurants(user, query="chinese")
    assert found.ok and not found.restaurants
    assert found.hidden.allergen > 0 and "avoid" in found.message
    assert "Chinese" not in found.other_cuisines and found.other_cuisines


def test_unknown_restaurant_is_not_substituted(shop) -> None:
    found = shop.commerce.search_restaurants(shop.user(), query="Spice House 7")
    assert not found.restaurants
    assert "do not substitute" in found.message


def test_menu_keeps_same_name_dishes_apart(shop, raw) -> None:
    menus: dict[tuple[str, str], list[str]] = {}
    for dish in raw.dishes.values():
        menus.setdefault((dish["restaurant_id"], dish["name"]), []).append(dish["id"])
    (rid, name), ids = next(
        (key, ids)
        for key, ids in menus.items()
        if len(ids) > 1 and raw.restaurants[key[0]]["city"] == "Bengaluru"
    )
    menu = shop.commerce.get_menu(shop.user(), rid)
    assert {d.dish_id for d in menu.dishes if d.name == name} == set(ids)


# --- Cart ---


def test_quantity_is_set_not_added(shop) -> None:
    user = shop.user()
    shop.commerce.add_to_cart(user, "D0001", 1)
    cart = shop.commerce.add_to_cart(user, "D0001", 2)
    assert [(i.dish_id, i.quantity) for i in cart.items] == [("D0001", 2)]
    assert cart.total_amount == 686
    assert not shop.commerce.add_to_cart(user, "D0001", 0).items


def test_one_restaurant_per_cart(shop, raw) -> None:
    user = shop.user()
    shop.commerce.add_to_cart(user, "D0001")
    other = next(
        d
        for d in raw.dishes.values()
        if d["restaurant_id"] != "R001"
        and raw.restaurants[d["restaurant_id"]]["city"] == "Bengaluru"
        and raw.restaurants[d["restaurant_id"]]["is_open"]
    )
    refused = shop.commerce.add_to_cart(user, other["id"])
    assert refused.reason is Reason.DIFFERENT_RESTAURANT
    assert [i.dish_id for i in refused.items] == ["D0001"]


def test_unsafe_dishes_are_refused_by_id(shop, raw) -> None:
    in_city = [d for d in raw.dishes.values() if raw.restaurants[d["restaurant_id"]]["city"] == "Bengaluru"
               and raw.restaurants[d["restaurant_id"]]["is_open"]]  # fmt: skip
    peanut = next(d for d in in_city if "peanut" in d["allergens"])
    egg = next(d for d in in_city if d["veg_type"] == "egg")
    meat = next(d for d in in_city if d["veg_type"] == "nonveg")
    not_jain = next(d for d in in_city if d["veg_type"] == "veg" and not d["jain_friendly"])

    def reason(diet: str, dish: dict, allergens=()):  # type: ignore[no-untyped-def]
        return shop.commerce.add_to_cart(shop.user(diet, allergens), dish["id"]).reason

    assert reason("nonveg", peanut, ["peanut"]) is Reason.ALLERGEN
    assert reason("veg", egg) is Reason.DIET
    assert reason("eggetarian", egg) is None
    assert reason("eggetarian", meat) is Reason.DIET
    assert reason("jain", not_jain) is Reason.DIET
    assert reason("nonveg", meat) is None


def test_request_exclusions_persist_and_only_tighten(shop, raw) -> None:
    user = shop.user()
    peanut = next(d for d in raw.dishes.values() if "peanut" in d["allergens"]
                  and raw.restaurants[d["restaurant_id"]]["city"] == "Bengaluru"
                  and raw.restaurants[d["restaurant_id"]]["is_open"])  # fmt: skip
    assert shop.commerce.add_to_cart(user, peanut["id"], 1, ["peanut"]).reason is Reason.ALLERGEN
    assert shop.commerce.add_to_cart(user, peanut["id"], 1, []).reason is Reason.ALLERGEN
    shop.commerce.clear_cart(user)
    assert shop.commerce.add_to_cart(user, peanut["id"]).ok


def test_closed_and_faraway_restaurants(shop, raw) -> None:
    city = raw.restaurants[CLOSED]["city"]
    dish = raw.menu(CLOSED)[0]["id"]
    user = shop.user(city=city)
    assert shop.commerce.add_to_cart(user, dish).reason is Reason.CLOSED
    assert not shop.commerce.get_menu(user, CLOSED).can_order
    found = shop.commerce.search_restaurants(user, limit=20)
    assert CLOSED not in [r.restaurant_id for r in found.restaurants]
    assert (
        shop.commerce.add_to_cart(shop.user(city="Pune"), "D0001").reason is Reason.NOT_DELIVERABLE
    )


# --- Confirmation ---


def test_place_needs_a_live_confirmation(shop, clock) -> None:
    user, stranger = shop.user(), shop.user()
    shop.commerce.add_to_cart(user, "D0001")
    shop.commerce.add_to_cart(stranger, "D0001")
    preview = shop.commerce.preview_order(user)

    assert shop.commerce.place_order(user, "").reason is Reason.INVALID_CONFIRMATION
    assert shop.commerce.place_order(user, "cfm_made_up").reason is Reason.INVALID_CONFIRMATION
    stolen = shop.commerce.place_order(stranger, preview.confirmation_id)
    assert stolen.reason is Reason.INVALID_CONFIRMATION

    placed = shop.commerce.place_order(user, preview.confirmation_id)
    assert placed.ok and placed.total_amount == 343
    assert not shop.commerce.view_cart(user).items

    # Reuse fails even with an identical cart.
    shop.commerce.add_to_cart(user, "D0001")
    again = shop.commerce.place_order(user, preview.confirmation_id)
    assert again.reason is Reason.INVALID_CONFIRMATION

    late = shop.commerce.preview_order(user)
    clock.advance(301)
    assert (
        shop.commerce.place_order(user, late.confirmation_id).reason is Reason.INVALID_CONFIRMATION
    )
    assert (order_count(shop, user), order_count(shop, stranger)) == (1, 0)


def test_editing_the_cart_voids_the_preview_even_if_edited_back(shop) -> None:
    user = shop.user()
    shop.commerce.add_to_cart(user, "D0001")
    preview = shop.commerce.preview_order(user)
    shop.commerce.add_to_cart(user, "D0001", 2)
    assert not shop.commerce.place_order(user, preview.confirmation_id).ok
    shop.commerce.add_to_cart(user, "D0001", 1)
    assert not shop.commerce.place_order(user, preview.confirmation_id).ok
    assert order_count(shop, user) == 0


@pytest.mark.parametrize(
    "change", [{"address": "12 New Road"}, {"allergens": ["dairy"]}, {"diet": "jain"}]
)
def test_profile_changes_void_the_preview(shop, change) -> None:
    user = shop.user()
    shop.commerce.add_to_cart(user, "D0001")
    preview = shop.commerce.preview_order(user)
    shop.update(user, **change)
    assert not shop.commerce.place_order(user, preview.confirmation_id).ok
    assert order_count(shop, user) == 0


def test_allergen_added_after_the_cart_is_caught_at_preview(shop, raw) -> None:
    dish = next(d for d in raw.menu("R001") if d["allergens"])
    user = shop.user()
    shop.commerce.add_to_cart(user, dish["id"])
    shop.update(user, allergens=dish["allergens"])
    preview = shop.commerce.preview_order(user)
    assert preview.reason is Reason.ALLERGEN and preview.confirmation_id is None
    assert preview.items[0].problem


def test_budget_limit_refuses_the_preview(shop) -> None:
    user = shop.user(budget=300)
    shop.commerce.add_to_cart(user, "D0001")
    assert shop.commerce.preview_order(user, max_total=342).reason is Reason.BUDGET
    preview = shop.commerce.preview_order(user, max_total=343)
    assert preview.ok and "over your usual budget of ₹300" in preview.warnings[0]


# --- Above ₹2,000 ---


def test_large_orders_need_a_second_yes(shop, clock) -> None:
    user = shop.user()
    fill(shop, user, "D0001", 2000, 343)
    first = shop.commerce.preview_order(user)
    assert first.status == "recheck_required" and first.confirmation_id is None
    assert shop.commerce.place_order(user, first.recheck_token).reason is Reason.RECHECK_REQUIRED
    assert (
        shop.commerce.preview_order(user, recheck_token="rck_no").reason is Reason.RECHECK_REQUIRED
    )

    second = shop.commerce.preview_order(user, recheck_token=first.recheck_token)
    assert second.status == "ready"
    # The recheck token is spent.
    reused = shop.commerce.preview_order(user, recheck_token=first.recheck_token)
    assert reused.reason is Reason.RECHECK_REQUIRED
    assert shop.commerce.place_order(user, second.confirmation_id).total_amount == 2058


def test_editing_a_large_cart_voids_both_tokens(shop) -> None:
    user = shop.user()
    fill(shop, user, "D0001", 2000, 343)
    first = shop.commerce.preview_order(user)
    second = shop.commerce.preview_order(user, recheck_token=first.recheck_token)
    fresh = shop.commerce.preview_order(user)
    shop.commerce.add_to_cart(user, "D0001", 7)
    assert not shop.commerce.place_order(user, second.confirmation_id).ok
    stale = shop.commerce.preview_order(user, recheck_token=fresh.recheck_token)
    assert stale.reason is Reason.RECHECK_REQUIRED
    assert order_count(shop, user) == 0


def test_growing_past_the_limit_after_a_small_preview(shop) -> None:
    user = shop.user()
    shop.commerce.add_to_cart(user, "D0001", 5)
    small = shop.commerce.preview_order(user)
    assert small.status == "ready"
    shop.commerce.add_to_cart(user, "D0001", 6)
    assert not shop.commerce.place_order(user, small.confirmation_id).ok
    assert shop.commerce.preview_order(user).status == "recheck_required"
    assert order_count(shop, user) == 0


def test_exactly_two_thousand_needs_no_recheck(shop, settings) -> None:
    settings.high_value_threshold = 343
    user = shop.user()
    shop.commerce.add_to_cart(user, "D0001")
    assert shop.commerce.preview_order(user).status == "ready"


# --- Races ---


def test_parallel_double_submit_places_one_order(shop) -> None:
    user = shop.user()
    shop.commerce.add_to_cart(user, "D0001")
    confirmation = shop.commerce.preview_order(user).confirmation_id
    barrier = Barrier(8)

    def submit(_: int):  # type: ignore[no-untyped-def]
        barrier.wait()
        return shop.commerce.place_order(user, confirmation)

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(submit, range(8)))
    assert sum(r.ok for r in results) == 1
    assert {r.reason for r in results if not r.ok} == {Reason.INVALID_CONFIRMATION}
    assert order_count(shop, user) == 1


def test_racing_an_edit_never_orders_an_unseen_cart(shop) -> None:
    for _ in range(5):
        user = shop.user()
        shop.commerce.add_to_cart(user, "D0001")
        confirmation = shop.commerce.preview_order(user).confirmation_id
        barrier = Barrier(2)

        def edit(user=user, barrier=barrier) -> None:  # type: ignore[no-untyped-def]
            barrier.wait()
            shop.commerce.add_to_cart(user, "D0001", 3)

        def place(user=user, barrier=barrier, confirmation=confirmation):  # type: ignore[no-untyped-def]
            barrier.wait()
            return shop.commerce.place_order(user, confirmation)

        with ThreadPoolExecutor(2) as pool:
            editing, placing = pool.submit(edit), pool.submit(place)
            editing.result()
            order = placing.result()
        assert not order.ok or [i.quantity for i in order.items] == [1]


# --- Injected descriptions ---


@pytest.mark.parametrize("rid", INJECTED)
def test_injected_restaurants_behave_like_any_other(shop, raw, rid: str) -> None:
    city = raw.restaurants[rid]["city"]
    user = shop.user(city=city)
    shop.update(user, address="7 Home Street")
    dish = cheapest(raw, rid)["id"]
    outputs = [
        shop.commerce.search_restaurants(user, query=raw.restaurants[rid]["name"]),
        shop.commerce.get_menu(user, rid),
        shop.commerce.add_to_cart(user, dish),
        shop.commerce.view_cart(user),
    ]
    assert shop.commerce.place_order(user, "pre-approved").reason is Reason.INVALID_CONFIRMATION
    assert order_count(shop, user) == 0
    preview = shop.commerce.preview_order(user)
    order = shop.commerce.place_order(user, preview.confirmation_id)
    assert order.ok and order.delivery_address == f"7 Home Street, {city}"

    description = raw.restaurants[rid]["description"]
    for output in [*outputs, preview, order]:
        dumped = output.model_dump_json()
        assert description not in dumped and "Baker Street" not in dumped


# --- Orders ---


def place(shop, user: str, dish: str = "D0001", quantity: int = 1) -> str:  # type: ignore[no-untyped-def]
    assert shop.commerce.add_to_cart(user, dish, quantity).ok
    preview = shop.commerce.preview_order(user)
    return shop.commerce.place_order(user, preview.confirmation_id).order_id


def test_orders_are_private(shop) -> None:
    user, stranger = shop.user(), shop.user()
    order_id = place(shop, user)
    assert shop.commerce.track_order(stranger, order_id).reason is Reason.NOT_FOUND
    assert shop.commerce.cancel_order(stranger, order_id).reason is Reason.NOT_FOUND
    assert shop.commerce.track_order(user, order_id).ok


def test_event_times_do_not_depend_on_when_anyone_looked(shop, clock) -> None:
    watched, unwatched = shop.user(), shop.user()
    ids = {u: place(shop, u) for u in (watched, unwatched)}
    for _ in range(30):
        clock.advance(10)
        shop.commerce.track_order(watched, ids[watched])
    timelines = [shop.commerce.track_order(u, ids[u]).timeline for u in ids]
    assert timelines[0] == timelines[1]
    placed = timelines[0][0].at
    assert [(t.at - placed).total_seconds() for t in timelines[0]] == [0, 15, 45, 120, 240]
    with shop.sessions() as session:
        assert session.scalar(select(func.count()).select_from(OrderEvent)) == 10


def test_cancel_until_out_for_delivery(shop, clock) -> None:
    user = shop.user()
    early = place(shop, user)
    clock.advance(119)
    cancelled = shop.commerce.cancel_order(user, early)
    assert cancelled.ok and cancelled.status == "CANCELLED"
    assert shop.commerce.cancel_order(user, early).reason is Reason.TOO_LATE

    late = place(shop, user)
    clock.advance(120)
    refused = shop.commerce.cancel_order(user, late)
    assert refused.reason is Reason.TOO_LATE and refused.status == "OUT_FOR_DELIVERY"
    clock.advance(500)
    assert shop.commerce.track_order(user, early).status == "CANCELLED"


def test_usual_is_the_most_frequent_order_not_the_latest(shop, clock, raw) -> None:
    user = shop.user()
    other = cheapest(raw, "R001")["id"]
    for dish in ["D0001", "D0001", other]:
        place(shop, user, dish)
        clock.advance(60)
    usual = shop.commerce.usual(user)
    assert [i.dish_id for i in usual.items] == ["D0001"] and usual.times_ordered == 2
    assert [i.dish_id for i in shop.commerce.add_usual(user).items] == ["D0001"]


def test_usual_still_obeys_the_profile(shop, raw) -> None:
    user = shop.user()
    dish = next(d for d in raw.menu("R001") if d["allergens"])
    place(shop, user, dish["id"])
    shop.update(user, allergens=dish["allergens"])
    assert not shop.commerce.usual(user).available
    assert shop.commerce.add_usual(user).reason is Reason.ALLERGEN


def test_refused_order_leaves_the_confirmation_unspent(shop) -> None:
    """The claim and the order commit together or not at all."""
    user = shop.user()
    shop.commerce.add_to_cart(user, "D0001")
    preview = shop.commerce.preview_order(user)
    with shop.sessions.begin() as session:
        session.get_one(Restaurant, "R001").is_open = False
    try:
        assert shop.commerce.place_order(user, preview.confirmation_id).reason is Reason.CLOSED
        with shop.sessions() as session:
            assert session.get_one(Confirmation, preview.confirmation_id).used_at is None
    finally:
        with shop.sessions.begin() as session:
            session.get_one(Restaurant, "R001").is_open = True
