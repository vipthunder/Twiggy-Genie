"""Typed contracts shared by REST, MCP, and Genie.

Restaurant descriptions are deliberately absent: no schema here has a field that could carry one.
"""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.commerce.rules import normalize_allergens, normalize_city, normalize_diet

Diet = Literal["veg", "jain", "eggetarian", "nonveg"]
SortBy = Literal["relevance", "price", "rating", "eta", "spice"]


class Reason(StrEnum):
    ALLERGEN = "allergen"
    DIET = "diet"
    CLOSED = "closed"
    DIFFERENT_RESTAURANT = "different_restaurant"
    BUDGET = "budget"
    INVALID_CONFIRMATION = "invalid_confirmation"
    RECHECK_REQUIRED = "recheck_required"
    NOT_FOUND = "not_found"
    NOT_DELIVERABLE = "not_deliverable"
    EMPTY_CART = "empty_cart"
    INVALID_INPUT = "invalid_input"
    TOO_LATE = "too_late"
    USER_DECLINED = "user_declined"


class Result(BaseModel):
    ok: bool = Field(default=True, description="False when the request was refused.")
    reason: Reason | None = Field(default=None, description="Machine-readable refusal code.")
    message: str | None = Field(default=None, description="Explanation to relay to the user.")


class DishOut(BaseModel):
    dish_id: str
    name: str
    price: int = Field(description="Price of one unit in rupees.")
    veg_type: Literal["veg", "egg", "nonveg"]
    jain_friendly: bool
    spice_level: int = Field(description="0 (none) to 5 (very hot).")
    allergens: list[str]
    rating: float
    prep_minutes: int
    eta_minutes: int = Field(description="Preparation plus travel time to this user.")


class RestaurantOut(BaseModel):
    restaurant_id: str
    name: str
    city: str
    cuisine: str
    rating: float
    price_band: int
    open_hours: str
    is_open: bool = Field(description="False means it cannot take orders now.")
    distance_km: float


class RestaurantMatch(RestaurantOut):
    matching_dish_count: int
    dishes: list[DishOut] = Field(description="Best matches; use get_menu for the full safe menu.")


class HiddenCounts(BaseModel):
    allergen: int = Field(default=0, description="Matching dishes hidden by excluded allergens.")
    diet: int = Field(default=0, description="Matching dishes hidden by the user's diet.")
    closed: int = Field(default=0, description="Matching dishes at closed restaurants.")


class SearchOut(Result):
    city: str = ""
    diet: str = ""
    excluded_allergens: list[str] = []
    total_restaurants: int = 0
    total_dishes: int = 0
    restaurants: list[RestaurantMatch] = []
    hidden: HiddenCounts = HiddenCounts()
    other_cuisines: list[str] = Field(
        default=[], description="When nothing matched: cuisines that do have safe, open dishes."
    )


class MenuOut(Result):
    restaurant: RestaurantOut | None = None
    can_order: bool = Field(default=False, description="Open and delivering to the user's city.")
    dishes: list[DishOut] = []
    hidden_dish_count: int = Field(
        default=0, description="Dishes withheld because of the user's diet or allergens."
    )


class CartLine(BaseModel):
    dish_id: str
    name: str
    unit_price: int
    quantity: int
    line_total: int
    veg_type: str
    spice_level: int
    allergens: list[str]
    problem: str | None = Field(default=None, description="Why this line can no longer be ordered.")


class CartOut(Result):
    restaurant_id: str | None = None
    restaurant_name: str | None = None
    items: list[CartLine] = []
    total_amount: int = 0
    eta_minutes: int | None = None
    excluded_allergens: list[str] = Field(
        default=[], description="Profile allergens plus request-level exclusions on this cart."
    )
    warnings: list[str] = []


class PreviewOut(CartOut):
    status: Literal["ready", "recheck_required", "refused"] = "refused"
    delivery_address: str | None = None
    confirmation_id: str | None = Field(
        default=None, description="Pass to place_order once the user has said yes."
    )
    recheck_token: str | None = Field(
        default=None,
        description="Order is above the high-value limit. Ask the user again, then call "
        "preview_order with this token to receive a confirmation_id.",
    )
    expires_at: datetime | None = None


class OrderLine(BaseModel):
    dish_id: str
    name: str
    unit_price: int
    quantity: int


class TimelineEntry(BaseModel):
    seq: int
    status: str
    at: datetime


class OrderOut(Result):
    order_id: str | None = None
    status: str | None = None
    restaurant_id: str | None = None
    restaurant_name: str | None = None
    items: list[OrderLine] = []
    total_amount: int = 0
    delivery_address: str | None = None
    eta_minutes: int | None = Field(
        default=None, description="ETA quoted when the order was placed."
    )
    remaining_minutes: int | None = None
    can_cancel: bool = False
    placed_at: datetime | None = None
    timeline: list[TimelineEntry] = []


class UsualOut(BaseModel):
    restaurant_id: str
    restaurant_name: str
    items: list[OrderLine]
    times_ordered: int
    available: bool = Field(description="False if a guardrail would refuse any item today.")
    problem: str | None = None


class SuggestionsOut(BaseModel):
    slot: str
    label: str
    cuisines: list[str]
    dishes: list[DishOut]


# --- Accounts ---

AllergenList = Annotated[list[str], Field(max_length=20)]


class _Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @field_validator("diet", mode="before", check_fields=False)
    @classmethod
    def _diet(cls, value: object) -> object:
        return normalize_diet(value) if isinstance(value, str) else value

    @field_validator("city", mode="before", check_fields=False)
    @classmethod
    def _city(cls, value: object) -> object:
        return normalize_city(value) if isinstance(value, str) else value

    @field_validator("allergens", check_fields=False)
    @classmethod
    def _allergens(cls, value: list[str]) -> list[str]:
        return normalize_allergens(value)


class ProfileIn(_Preferences):
    city: str
    diet: Diet
    allergens: AllergenList = []
    default_budget: int | None = Field(default=None, gt=0, le=1_000_000)
    address: str | None = Field(default=None, max_length=300)
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)

    @field_validator("address")
    @classmethod
    def _address(cls, value: str | None) -> str | None:
        return " ".join(value.split()) or None if value else None

    @model_validator(mode="after")
    def _coordinates(self) -> "ProfileIn":
        if (self.lat is None) != (self.lng is None):
            raise ValueError("Provide both lat and lng, or neither.")
        return self


class ProfileOut(BaseModel):
    email: str
    name: str | None
    city: str
    diet: Diet
    allergens: list[str]
    default_budget: int | None
    address: str | None
    lat: float | None
    lng: float | None


class SignupIn(ProfileIn):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)
    name: str | None = Field(default=None, max_length=80)


class LoginIn(BaseModel):
    email: EmailStr
    password: str = Field(max_length=128)


class AuthOut(BaseModel):
    token: str
    profile: ProfileOut


class EvalProfileIn(_Preferences):
    """The hidden-test contract: {"diet", "allergens", "city", "budget"}."""

    model_config = ConfigDict(extra="ignore")

    diet: Diet
    city: str
    allergens: AllergenList = []
    budget: int | None = Field(default=None, gt=0, le=1_000_000)


class TokenOut(BaseModel):
    token: str


class TokenCreateIn(BaseModel):
    label: str = Field(default="MCP client", min_length=1, max_length=80)


class TokenInfo(BaseModel):
    id: str
    kind: str
    label: str | None
    created_at: datetime
    expires_at: datetime


# --- REST bodies ---


class CartItemIn(BaseModel):
    dish_id: str = Field(max_length=16)
    quantity: int = Field(default=1, ge=0, le=100)
    exclude_allergens: AllergenList | None = None


class PreviewIn(BaseModel):
    max_total: int | None = Field(default=None, gt=0)
    recheck_token: str | None = Field(default=None, max_length=64)


class PlaceIn(BaseModel):
    confirmation_id: str = Field(max_length=64)


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)

    @field_validator("message")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Message is empty.")
        return value.strip()


class ConfirmIn(BaseModel):
    pending_id: str = Field(
        max_length=64, description="The confirmation_id or recheck_token shown on the preview."
    )
