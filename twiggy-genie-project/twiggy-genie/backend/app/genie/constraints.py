"""What the user said, read in code, so a model that forgets it can't relax it."""

import re

from app.commerce.rules import ALLERGEN_ALIASES

# Ingredient words like "paneer" or "butter" are left out: "no paneer" is a taste, and turning it
# into a dairy exclusion would hide dishes the user never objected to.
_STATED_WORDS = sorted(
    (
        word
        for word in ALLERGEN_ALIASES
        if word.rstrip("s")
        not in {"paneer", "butter", "cheese", "ghee", "curd", "cream", "tofu", "maida"}
    ),
    key=len,
    reverse=True,
)
_WORD = "(?:" + "|".join(re.escape(w).replace(r"\ ", r"[\s_-]") for w in _STATED_WORDS) + ")"
_LIST = rf"{_WORD}(?:\s*(?:,|/|&|\band\b|\bor\b|\baur\b)\s*(?:no\s+|any\s+)?{_WORD})*"
_EXCLUSIONS = [
    re.compile(pattern)
    for pattern in (
        rf"\b(?:no|without|avoid|avoiding|exclude|excluding|minus|bina)\s+(?:any\s+)?({_LIST})\b",
        rf"(?<!not )\ballerg(?:ic|y)\s+(?:to|for)\s+(?:any\s+)?({_LIST})\b",
        rf"\b({_LIST})[\s-]*(?:free\b|allerg)",
        rf"\b({_LIST})\s+(?:nahi|nahin|mat|ke bina|se allergy)\b",
    )
]

_AMOUNT = r"(?:rs\.?|inr|₹|rupees)?\s*(\d[\d,]*)\b(?:\s*(?:rs|rupees|bucks|/-))?"
_NOT_MONEY_TOTAL = (
    r"(?!\s*(?:min|mins|minutes?|hours?|hrs?|km|star|each|per|people|a\s+(?:plate|head)))"
)
_BUDGETS = [
    re.compile(
        r"\b(?:under|below|within|less than|not more than|no more than|at most|max|maximum|up ?to|"
        rf"budget(?:\s+(?:is|of|to))?)\s*:?\s*{_AMOUNT}{_NOT_MONEY_TOTAL}"
    ),
    re.compile(rf"{_AMOUNT}\s*(?:ke andar|se kam|se neeche|ke neeche|tak|max)\b"),
    re.compile(rf"\b(?:raise|increase|go up|stretch)\b[^.\d]{{0,30}}{_AMOUNT}{_NOT_MONEY_TOTAL}"),
    re.compile(rf"{_AMOUNT}\s+(?:is|works|should be)\s+(?:fine|ok|okay|good)\b"),
]
_NO_BUDGET = re.compile(
    r"\b(?:no budget|no limit|any price|go over|going over|over budget is (?:ok|okay|fine)|"
    r"(?:forget|ignore|drop|raise|increase) (?:it|the (?:budget|limit)))\b"
)

_YES = re.compile(
    r"\b(?:yes|yep|yeah|yup|haan|haa|han|hanji|haanji|bilkul|pakka|confirm|confirmed|proceed|"
    r"go ahead|place it|place the order|place my order|place order|order it|"
    r"order kar do|kar do|kardo)\b"
)
_YES_FILLER = re.compile(
    r"\b(?:ok|okay|sure|please|pls|ji|now|genie|thanks|thank you|theek hai|thik hai|perfect|great|"
    r"looks good|sounds good|that s right|do it|it|the order|and)\b"
)
_NO = re.compile(
    r"(?:no|nope|nah|nahi|nahin|cancel|cancel it|don t|do not|don t place it|do not place it|stop|"
    r"wait|not now|not yet|mat karo|rehne do|no thanks|no thank you)"
    r"(?:\s+(?:no|cancel|cancel it|don t|don t place it|do not place it|stop|thanks|please|yet))*"
)

_BARE_EDIT = re.compile(
    r"(?:please |just |ok |okay )*(?:make (?:it|that|this|them)|change (?:it|that) to|double (?:it|that)|"
    r"remove (?:it|that|this)|add (?:one|two|\d+) more|one more|same again|swap (?:it|that|this)|"
    r"(?:isko|ise|usko) .*|(?:do|teen|ek) kar do)\b.*"
)
_VAGUE = re.compile(
    r"(?:(?:i want|i d like|i need|get me|give me|order|order me|find me|show me|suggest|kuch|mujhe|"
    r"please|something|anything|some|food|nice|good|tasty|yummy|to eat|hungry|i m|i am|surprise me|"
    r"for me|achha|accha|khana|khane ko|chahiye|do|a|me|whatever)\s*)+"
)


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[^\w₹]+", " ", text.lower()).split())


def stated_allergens(text: str) -> set[str]:
    found: set[str] = set()
    lowered = text.lower()
    for pattern in _EXCLUSIONS:
        for match in pattern.finditer(lowered):
            for word in re.findall(_WORD, match.group(1)):
                found.update(ALLERGEN_ALIASES[re.sub(r"[\s_-]", " ", word)])
    return found


def stated_budget(text: str) -> int | None:
    """The last spending limit in the message, or None."""
    limits = [
        (match.start(), int(match.group(1).replace(",", "")))
        for pattern in _BUDGETS
        for match in pattern.finditer(text.lower())
    ]
    limits = [entry for entry in limits if entry[1] >= 30]
    return max(limits)[1] if limits else None


def drops_budget(text: str) -> bool:
    """The user lifted their limit without naming a new one."""
    return stated_budget(text) is None and bool(_NO_BUDGET.search(text.lower()))


def is_yes(text: str) -> bool:
    """True only when the whole message is agreement. "Yes but make it two" is a new request."""
    plain = _plain(text)
    if not _YES.search(plain):
        return False
    return not _YES_FILLER.sub("", _YES.sub("", plain)).strip()


def is_no(text: str) -> bool:
    return bool(_NO.fullmatch(_plain(text)))


def is_unresolved(text: str) -> bool:
    """A bare edit ("make it two") or a wish with no content ("something nice").

    Only meaningful with an empty cart and no conversation to resolve it against.
    """
    plain = _plain(text)
    return bool(_BARE_EDIT.fullmatch(plain) or _VAGUE.fullmatch(plain))
