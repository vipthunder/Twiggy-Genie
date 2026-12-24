"""Pure safety and pricing rules. Anything that cannot be verified is refused."""

import hashlib
import json
import math
from collections.abc import Iterable
from datetime import datetime, time

# The seven tags that occur in dishes.json. seed.py refuses a dataset whose tags differ.
ALLERGEN_TAGS = ("dairy", "egg", "gluten", "peanut", "shellfish", "soy", "tree_nut")
DIETS = ("veg", "jain", "eggetarian", "nonveg")
CITIES = ("Bengaluru", "Chennai", "Delhi", "Hyderabad", "Mumbai", "Pune")

_SYNONYMS: dict[str, tuple[str, ...]] = {
    "dairy": ("milk", "lactose", "cheese", "paneer", "butter", "ghee", "curd", "cream"),
    "egg": ("anda",),
    "gluten": ("wheat", "maida"),
    "peanut": ("groundnut", "moongphali", "mungfali"),
    "shellfish": ("prawn", "shrimp", "crab", "crustacean", "lobster"),
    "soy": ("soya", "soybean", "soyabean", "tofu"),
    "tree_nut": ("cashew", "almond", "walnut", "pistachio", "kaju", "badam"),
}
_CITY_ALIASES = {
    "bangalore": "Bengaluru",
    "madras": "Chennai",
    "new delhi": "Delhi",
    "bombay": "Mumbai",
    "poona": "Pune",
}
_DIET_ALIASES = {
    "vegetarian": "veg",
    "eggitarian": "eggetarian",
    "nonvegetarian": "nonveg",
}


def _key(value: str) -> str:
    return " ".join(value.lower().replace("_", " ").replace("-", " ").split())


def build_allergen_aliases(tags: Iterable[str]) -> dict[str, tuple[str, ...]]:
    """Map every accepted spelling to dataset tags, starting from the tags themselves."""
    aliases: dict[str, tuple[str, ...]] = {}
    for tag in tags:
        for word in (_key(tag), *_SYNONYMS.get(tag, ())):
            for spelling in (word, word + "s", word.replace(" ", "")):
                aliases[spelling] = (tag,)
        aliases[_key(tag).replace(" ", "") + "s"] = (tag,)
    # A bare "nuts" could mean either, so it excludes both.
    aliases["nut"] = aliases["nuts"] = ("peanut", "tree_nut")
    return aliases


ALLERGEN_ALIASES = build_allergen_aliases(ALLERGEN_TAGS)


def normalize_allergens(values: Iterable[str] | None) -> list[str]:
    found: set[str] = set()
    for value in values or ():
        tags = ALLERGEN_ALIASES.get(_key(value))
        if tags is None:
            raise ValueError(f"Unknown allergen {value!r}. Use one of: {', '.join(ALLERGEN_TAGS)}.")
        found.update(tags)
    return sorted(found)


def normalize_diet(value: str) -> str:
    key = _key(value).replace(" ", "")
    key = _DIET_ALIASES.get(key, key)
    if key not in DIETS:
        raise ValueError(f"Unknown diet {value!r}. Use one of: {', '.join(DIETS)}.")
    return key


def normalize_city(value: str) -> str:
    key = _key(value)
    for city in CITIES:
        if key == city.lower():
            return city
    if key in _CITY_ALIASES:
        return _CITY_ALIASES[key]
    raise ValueError(f"Unknown city {value!r}. Use one of: {', '.join(CITIES)}.")


def diet_allows(diet: str, veg_type: str, jain_friendly: bool) -> bool:
    if veg_type not in ("veg", "egg", "nonveg"):
        return False
    match diet:
        case "veg":
            return veg_type == "veg"
        case "eggetarian":
            return veg_type in ("veg", "egg")
        case "jain":
            return veg_type == "veg" and jain_friendly is True
        case "nonveg":
            return True
    return False


def allergens_hit(dish_allergens: Iterable[str] | None, forbidden: Iterable[str]) -> list[str]:
    """Forbidden tags present in the dish. A dish with no allergen data hits all of them."""
    blocked = set(forbidden)
    return sorted(blocked if dish_allergens is None else blocked & set(dish_allergens))


def within_open_hours(open_hours: str, local: datetime) -> bool:
    """Handle ranges that wrap past midnight, such as 18:00-02:00."""
    try:
        opens, closes = (time.fromisoformat(part) for part in open_hours.split("-"))
    except ValueError:
        return False
    now = local.time()
    if opens <= closes:
        return opens <= now < closes
    return now >= opens or now < closes


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(a))


def eta_minutes(max_prep_minutes: int, distance_km: float, minutes_per_km: float) -> int:
    return math.ceil(max_prep_minutes + distance_km * minutes_per_km)


def _digest(payload: object) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def cart_hash(
    restaurant_id: str, lines: Iterable[tuple[str, int, int]], exclusions: Iterable[str]
) -> str:
    """Bind a preview to exact dishes, quantities, prices, and request-level exclusions."""
    return _digest([restaurant_id, sorted(lines), sorted(exclusions)])


def address_hash(city: str, address: str | None, lat: float | None, lng: float | None) -> str:
    """Hash what the user saved, not the city centroid used when they saved no location: averages
    of floats can differ in the last digit between two identical queries."""
    return _digest([city, address, lat, lng])
