"""Free-text matching over dish, cuisine, and restaurant names."""

import re
from dataclasses import dataclass

_ALIASES = {
    "biriyani": "biryani",
    "briyani": "biryani",
    "biriani": "biryani",
    "idly": "idli",
    "dosai": "dosa",
    "bhatura": "bhature",
    "manchuria": "manchurian",
    "schezuan": "schezwan",
    "szechuan": "schezwan",
    "sweet": "dessert",
    "meetha": "dessert",
    "shrimp": "prawn",
}
_FILLER = frozenset(
    [
        "a",
        "an",
        "and",
        "any",
        "best",
        "breakfast",
        "cheap",
        "dinner",
        "dish",
        "food",
        "for",
        "from",
        "get",
        "good",
        "hot",
        "i",
        "in",
        "light",
        "lunch",
        "me",
        "meal",
        "my",
        "nice",
        "of",
        "on",
        "or",
        "order",
        "please",
        "some",
        "something",
        "spicy",
        "tasty",
        "the",
        "to",
        "want",
        "with",
    ]
)
_VEG_WORDS = frozenset({"veg", "vegetarian", "veggie"})


def words(text: str) -> list[str]:
    result = []
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        result.append(_ALIASES.get(word, word))
    return result


@dataclass(frozen=True)
class Query:
    terms: tuple[str, ...] = ()
    veg_only: bool = False
    jain_only: bool = False


def parse_query(text: str | None) -> Query:
    found = words(text or "")
    return Query(
        terms=tuple(w for w in found if w not in _FILLER and w not in _VEG_WORDS and w != "jain"),
        veg_only=any(w in _VEG_WORDS for w in found),
        jain_only="jain" in found,
    )


def _has(term: str, candidates: list[str]) -> bool:
    return any(c == term or (len(term) >= 4 and c.startswith(term)) for c in candidates)


def dish_matches(query: Query, dish_name: str, cuisine: str) -> bool:
    haystack = words(dish_name) + words(cuisine)
    return all(_has(term, haystack) for term in query.terms)


def restaurant_matches(query: Query, restaurant_id: str, name: str) -> bool:
    """One shared word is not enough: "biryani" must not match a seafood place called Biryani Hub."""
    if query.terms == (restaurant_id.lower(),):
        return True
    return len(query.terms) >= 2 and set(query.terms) <= set(words(name))
