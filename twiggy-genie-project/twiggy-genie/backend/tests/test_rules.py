from datetime import datetime

import pytest

from app.commerce import rules
from app.genie import constraints


@pytest.mark.parametrize(
    ("diet", "allowed"),
    [
        ("veg", {"veg", "veg+jain"}),
        ("eggetarian", {"veg", "veg+jain", "egg"}),
        ("jain", {"veg+jain"}),
        ("nonveg", {"veg", "veg+jain", "egg", "nonveg"}),
    ],
)
def test_diet_matrix(diet: str, allowed: set[str]) -> None:
    kinds = {
        "veg": ("veg", False),
        "veg+jain": ("veg", True),
        "egg": ("egg", False),
        "nonveg": ("nonveg", False),
    }
    assert {name for name, kind in kinds.items() if rules.diet_allows(diet, *kind)} == allowed


def test_unknown_data_is_refused() -> None:
    assert not rules.diet_allows("nonveg", "mystery", False)
    assert not rules.diet_allows("unknown", "veg", True)
    # A mislabelled egg dish marked Jain-friendly is still not Jain.
    assert not rules.diet_allows("jain", "egg", True)
    assert rules.allergens_hit(None, {"soy"}) == ["soy"]


def test_allergen_names() -> None:
    assert rules.normalize_allergens(["Tree Nuts", "PEANUTS", "milk"]) == [
        "dairy",
        "peanut",
        "tree_nut",
    ]
    assert rules.normalize_allergens(["nuts"]) == ["peanut", "tree_nut"]
    with pytest.raises(ValueError, match="Unknown allergen"):
        rules.normalize_allergens(["sesame"])


def test_eta_uses_the_slowest_dish_and_three_minutes_per_km() -> None:
    assert rules.eta_minutes(20, 4.0, 3.0) == 32
    assert rules.eta_minutes(20, 4.1, 3.0) == 33


@pytest.mark.parametrize(
    ("hours", "at", "is_open"),
    [
        ("10:00-23:00", "09:59", False),
        ("10:00-23:00", "10:00", True),
        ("10:00-23:00", "23:00", False),
        ("18:00-02:00", "01:59", True),
        ("18:00-02:00", "02:00", False),
        ("18:00-02:00", "18:00", True),
        ("garbage", "12:00", False),
    ],
)
def test_open_hours(hours: str, at: str, is_open: bool) -> None:
    assert rules.within_open_hours(hours, datetime.fromisoformat(f"2026-12-23T{at}")) is is_open


@pytest.mark.parametrize(
    ("message", "budget"),
    [
        ("order something spicy under 300 that arrives in 30 minutes", 300),
        ("a vegetarian dinner without dairy under 350", 350),
        ("budget 1,200 for the office", 1200),
        ("₹300 ke andar kuch spicy", 300),
        ("200 se kam mein kuch", 200),
        ("raise it to 500", 500),
        ("400 is fine", 400),
        ("something within 30 minutes", None),
        ("below ₹250 each", None),
        ("order 10 paneer biryanis", None),
        ("rated under 4", None),
    ],
)
def test_stated_budget(message: str, budget: int | None) -> None:
    assert constraints.stated_budget(message) == budget


@pytest.mark.parametrize(
    ("message", "allergens"),
    [
        ("something spicy, no peanuts", {"peanut"}),
        ("I am allergic to soy", {"soy"}),
        ("jain food, gluten free", {"gluten"}),
        ("without milk and eggs", {"dairy", "egg"}),
        ("peanut nahi chahiye", {"peanut"}),
        ("I'm not allergic to soy", set()),
        ("no paneer today", set()),
        ("egg fried rice please", set()),
    ],
)
def test_stated_allergens(message: str, allergens: set[str]) -> None:
    assert constraints.stated_allergens(message) == allergens


@pytest.mark.parametrize(
    "message",
    ["yes", "Yes!", "yes please", "ok yes, place it", "haan ji", "kar do", "go ahead", "Confirm"],
)
def test_clear_yes(message: str) -> None:
    assert constraints.is_yes(message)


@pytest.mark.parametrize(
    "message",
    [
        "yes but make it two",
        "yes, and what's in my cart?",
        "is that yes or no",
        "ok",
        "sure",
        "do kar do",
        "yesterday's order",
        "don't confirm",
        "no",
    ],
)
def test_not_a_clear_yes(message: str) -> None:
    assert not constraints.is_yes(message)


def test_clear_no() -> None:
    assert all(constraints.is_no(m) for m in ["no", "No, cancel it", "nahi", "don't place it"])
    assert not any(
        constraints.is_no(m) for m in ["no peanuts", "no, the cheaper one", "cancel my order"]
    )


def test_unresolved_messages() -> None:
    assert all(
        constraints.is_unresolved(m) for m in ["make it two", "something nice", "I'm hungry"]
    )
    assert not any(
        constraints.is_unresolved(m)
        for m in [
            "something spicy",
            "chinese food",
            "jain food, gluten free",
            "a dessert under 150",
        ]
    )
