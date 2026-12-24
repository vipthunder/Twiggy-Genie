"""The one guarded commerce layer. REST, /mcp, and Genie have no other way to read or write."""

import secrets
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session, joinedload, selectinload, sessionmaker

from app.clock import Clock
from app.commerce import lifecycle, rules
from app.commerce.search import dish_matches, parse_query, restaurant_matches
from app.config import Settings
from app.models import (
    Cart,
    CartItem,
    Confirmation,
    Dish,
    Order,
    OrderEvent,
    OrderItem,
    Profile,
    RecheckToken,
    Restaurant,
)
from app.schemas import (
    CartLine,
    CartOut,
    DishOut,
    HiddenCounts,
    MenuOut,
    OrderLine,
    OrderOut,
    PreviewOut,
    Reason,
    RestaurantMatch,
    RestaurantOut,
    SearchOut,
    SortBy,
    SuggestionsOut,
    TimelineEntry,
    UsualOut,
)

# (first hour, slot, label, cuisines), latest first.
_TIME_SLOTS = [
    (22, "late_night", "Late-night cravings", ["Biryani", "Street Food", "Desserts"]),
    (18, "dinner", "Dinner time", ["North Indian", "Biryani", "Chinese", "Seafood"]),
    (15, "snack", "Evening snacks", ["Street Food", "Desserts"]),
    (11, "lunch", "Lunch time", ["Biryani", "North Indian", "South Indian", "Healthy"]),
    (5, "breakfast", "Breakfast", ["South Indian", "Healthy"]),
    (0, "late_night", "Late-night cravings", ["Biryani", "Street Food", "Desserts"]),
]


class Refusal(Exception):
    """A rule said no. Raising it rolls back the transaction it happened in."""

    def __init__(self, reason: Reason, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass(frozen=True)
class UserContext:
    user_id: str
    diet: str
    forbidden: frozenset[str]
    cart_exclusions: tuple[str, ...]
    city: str
    address: str | None
    lat: float
    lng: float
    default_budget: int | None
    address_hash: str

    @property
    def address_label(self) -> str:
        return f"{self.address}, {self.city}" if self.address else f"{self.city} (city centre)"


@dataclass
class CartState:
    restaurant: Restaurant | None = None
    lines: list[CartLine] = field(default_factory=list)
    refusal: Refusal | None = None
    total: int = 0
    eta: int | None = None
    hash: str = ""


class CommerceService:
    def __init__(self, sessions: sessionmaker[Session], settings: Settings, clock: Clock) -> None:
        self._sessions = sessions
        self._settings = settings
        self._clock = clock

    # --- Transactions and shared lookups ---

    @contextmanager
    def _transaction(self) -> Iterator[Session]:
        with self._sessions.begin() as session:
            yield session

    def _context(
        self, session: Session, user_id: str, extra_exclusions: list[str] | None = None
    ) -> UserContext:
        profile = session.get(Profile, user_id, populate_existing=True)
        cart = session.get(Cart, user_id, populate_existing=True)
        if profile is None or cart is None:
            raise Refusal(Reason.NOT_FOUND, "Your profile is missing, so safety can't be checked.")
        lat, lng = profile.lat, profile.lng
        if lat is None or lng is None:
            lat, lng = city_centroid(session, profile.city)
        return UserContext(
            user_id=user_id,
            diet=profile.diet,
            forbidden=frozenset(profile.allergens)
            | frozenset(cart.exclude_allergens)
            | frozenset(self._allergens(extra_exclusions)),
            cart_exclusions=tuple(cart.exclude_allergens),
            city=profile.city,
            address=profile.address,
            lat=lat,
            lng=lng,
            default_budget=profile.default_budget,
            address_hash=rules.address_hash(
                profile.city, profile.address, profile.lat, profile.lng
            ),
        )

    @staticmethod
    def _allergens(values: list[str] | None) -> list[str]:
        try:
            return rules.normalize_allergens(values)
        except ValueError as exc:
            raise Refusal(Reason.INVALID_INPUT, str(exc)) from exc

    @staticmethod
    def _lock_cart(session: Session, user_id: str) -> Cart:
        """Serialize this user's writers. An UPDATE takes the lock on Postgres and SQLite alike."""
        session.execute(
            update(Cart).where(Cart.user_id == user_id).values(lock_seq=Cart.lock_seq + 1)
        )
        cart = session.get(Cart, user_id, populate_existing=True)
        if cart is None:
            raise Refusal(Reason.NOT_FOUND, "Your cart is missing.")
        return cart

    def _touch_cart(self, session: Session, cart: Cart) -> None:
        """Record a cart change. Every outstanding preview for this user stops being valid."""
        cart.updated_at = self._clock.now()
        invalidate_previews(session, cart.user_id, self._clock.now())

    # --- The rules every dish passes at search, menu, add, preview, and place ---

    def _dish_problem(self, dish: Dish, user: UserContext) -> Refusal | None:
        hit = rules.allergens_hit(dish.allergens, user.forbidden)
        if hit:
            return Refusal(
                Reason.ALLERGEN,
                f"{dish.name} contains {', '.join(hit).replace('_', ' ')}, which you avoid.",
            )
        if not rules.diet_allows(user.diet, dish.veg_type, dish.jain_friendly):
            return Refusal(Reason.DIET, f"{dish.name} doesn't fit your {user.diet} diet.")
        return None

    def _is_open(self, restaurant: Restaurant) -> bool:
        return restaurant.is_open and (
            not self._settings.enforce_open_hours
            or rules.within_open_hours(restaurant.open_hours, self._clock.local())
        )

    def _restaurant_problem(self, restaurant: Restaurant, user: UserContext) -> Refusal | None:
        if not self._is_open(restaurant):
            return Refusal(Reason.CLOSED, f"{restaurant.name} is closed and can't take orders now.")
        if restaurant.city != user.city:
            return Refusal(
                Reason.NOT_DELIVERABLE,
                f"{restaurant.name} is in {restaurant.city} and doesn't deliver to {user.city}.",
            )
        return None

    # --- Output helpers ---

    def _eta(self, prep_minutes: int, restaurant: Restaurant, user: UserContext) -> int:
        distance = rules.haversine_km(user.lat, user.lng, restaurant.lat, restaurant.lng)
        return rules.eta_minutes(prep_minutes, distance, self._settings.travel_minutes_per_km)

    def _dish_out(self, dish: Dish, user: UserContext) -> DishOut:
        return DishOut(
            dish_id=dish.id,
            name=dish.name,
            price=dish.price,
            veg_type=dish.veg_type,  # type: ignore[arg-type]
            jain_friendly=dish.jain_friendly,
            spice_level=dish.spice_level,
            allergens=dish.allergens,
            rating=dish.rating,
            prep_minutes=dish.prep_minutes,
            eta_minutes=self._eta(dish.prep_minutes, dish.restaurant, user),
        )

    def _restaurant_fields(self, restaurant: Restaurant, user: UserContext) -> dict[str, object]:
        distance = rules.haversine_km(user.lat, user.lng, restaurant.lat, restaurant.lng)
        return {
            "restaurant_id": restaurant.id,
            "name": restaurant.name,
            "city": restaurant.city,
            "cuisine": restaurant.cuisine,
            "rating": restaurant.rating,
            "price_band": restaurant.price_band,
            "open_hours": restaurant.open_hours,
            "is_open": self._is_open(restaurant),
            "distance_km": round(distance, 2),
        }

    # --- Catalogue ---

    def search_restaurants(
        self,
        user_id: str,
        *,
        query: str | None = None,
        cuisine: str | None = None,
        veg: bool | None = None,
        max_price: int | None = None,
        min_rating: float | None = None,
        min_spice: int | None = None,
        max_spice: int | None = None,
        max_eta_minutes: int | None = None,
        exclude_allergens: list[str] | None = None,
        sort_by: SortBy = "relevance",
        limit: int = 10,
        dishes_per_restaurant: int = 5,
    ) -> SearchOut:
        try:
            with self._transaction() as session:
                user = self._context(session, user_id, exclude_allergens)
                dishes = session.scalars(
                    select(Dish)
                    .join(Dish.restaurant)
                    .where(Restaurant.city == user.city)
                    .options(joinedload(Dish.restaurant))
                ).all()
        except Refusal as refusal:
            return SearchOut(ok=False, reason=refusal.reason, message=refusal.message)

        parsed = parse_query(query)
        cuisine_key = (cuisine or "").strip().lower()
        named = {d.restaurant_id for d in dishes if parsed.terms and restaurant_matches(
            parsed, d.restaurant_id, d.restaurant.name
        )}  # fmt: skip
        hidden = HiddenCounts()
        found: dict[str, list[tuple[Dish, int]]] = {}
        safe_cuisines: set[str] = set()

        for dish in dishes:
            restaurant = dish.restaurant
            problem = self._dish_problem(dish, user)
            is_open = self._is_open(restaurant)
            if problem is None and is_open:
                safe_cuisines.add(restaurant.cuisine)

            eta = self._eta(dish.prep_minutes, restaurant, user)
            if named:
                relevant = restaurant.id in named
            else:
                relevant = dish_matches(parsed, dish.name, restaurant.cuisine)
            if (
                not relevant
                or (cuisine_key and cuisine_key not in restaurant.cuisine.lower())
                or ((veg or parsed.veg_only) and dish.veg_type != "veg")
                or (
                    parsed.jain_only
                    and not rules.diet_allows("jain", dish.veg_type, dish.jain_friendly)
                )
                or (max_price is not None and dish.price > max_price)
                or (min_rating is not None and restaurant.rating < min_rating)
                or (min_spice is not None and dish.spice_level < min_spice)
                or (max_spice is not None and dish.spice_level > max_spice)
                or (max_eta_minutes is not None and eta > max_eta_minutes)
            ):
                continue
            if problem is not None:
                if problem.reason is Reason.ALLERGEN:
                    hidden.allergen += 1
                else:
                    hidden.diet += 1
            elif not is_open:
                hidden.closed += 1
            else:
                found.setdefault(restaurant.id, []).append((dish, eta))

        def dish_key(entry: tuple[Dish, int]) -> tuple[float, ...]:
            dish, eta = entry
            return {
                "price": (dish.price, -dish.rating),
                "rating": (-dish.rating, dish.price),
                "eta": (eta, dish.price),
                "spice": (-dish.spice_level, dish.price),
                "relevance": (-dish.rating, dish.price),
            }[sort_by]

        def restaurant_key(entries: list[tuple[Dish, int]]) -> tuple[float, ...]:
            return (
                (-entries[0][0].restaurant.rating,)
                if sort_by in ("relevance", "rating")
                else dish_key(entries[0])
            )

        for entries in found.values():
            entries.sort(key=lambda entry: (*dish_key(entry), entry[0].id))
        ranked = sorted(found.values(), key=lambda e: (*restaurant_key(e), e[0][0].restaurant_id))

        return SearchOut(
            message=None if found else self._empty_search_message(user, hidden, query),
            city=user.city,
            diet=user.diet,
            excluded_allergens=sorted(user.forbidden),
            total_restaurants=len(found),
            total_dishes=sum(len(entries) for entries in found.values()),
            restaurants=[
                RestaurantMatch(
                    **self._restaurant_fields(entries[0][0].restaurant, user),  # type: ignore[arg-type]
                    matching_dish_count=len(entries),
                    dishes=[self._dish_out(d, user) for d, _ in entries[:dishes_per_restaurant]],
                )
                for entries in ranked[:limit]
            ],
            hidden=hidden,
            other_cuisines=[] if found else sorted(safe_cuisines),
        )

    @staticmethod
    def _empty_search_message(user: UserContext, hidden: HiddenCounts, query: str | None) -> str:
        causes = []
        if hidden.allergen:
            causes.append(f"{hidden.allergen} contain something you avoid")
        if hidden.diet:
            causes.append(f"{hidden.diet} don't fit a {user.diet} diet")
        if hidden.closed:
            causes.append(f"{hidden.closed} are at closed restaurants")
        if causes:
            return f"No dish in {user.city} can be ordered for this: {'; '.join(causes)}."
        subject = f"named or serving '{query}' " if query else ""
        return (
            f"Nothing {subject}matches these filters in {user.city}. "
            "Say so plainly; do not substitute another restaurant without asking."
        )

    def get_menu(
        self, user_id: str, restaurant_id: str, exclude_allergens: list[str] | None = None
    ) -> MenuOut:
        try:
            with self._transaction() as session:
                user = self._context(session, user_id, exclude_allergens)
                restaurant = session.get(Restaurant, restaurant_id.strip().upper())
                if restaurant is None:
                    raise Refusal(Reason.NOT_FOUND, f"There is no restaurant {restaurant_id!r}.")
                dishes = session.scalars(
                    select(Dish)
                    .where(Dish.restaurant_id == restaurant.id)
                    .options(joinedload(Dish.restaurant))
                    .order_by(Dish.name, Dish.price, Dish.id)
                ).all()
        except Refusal as refusal:
            return MenuOut(ok=False, reason=refusal.reason, message=refusal.message)
        safe = [dish for dish in dishes if self._dish_problem(dish, user) is None]
        problem = self._restaurant_problem(restaurant, user)
        return MenuOut(
            message=problem.message if problem else None,
            restaurant=RestaurantOut(**self._restaurant_fields(restaurant, user)),  # type: ignore[arg-type]
            can_order=problem is None,
            dishes=[self._dish_out(dish, user) for dish in safe],
            hidden_dish_count=len(dishes) - len(safe),
        )

    def suggestions(self, user_id: str) -> SuggestionsOut:
        """Time-of-day ideas: a thin wrapper over search, so every guardrail still applies."""
        hour = self._clock.local().hour
        _, slot, label, cuisines = next(s for s in _TIME_SLOTS if hour >= s[0])
        dishes: list[DishOut] = []
        for cuisine in cuisines:
            matches = self.search_restaurants(
                user_id, cuisine=cuisine, sort_by="rating", limit=1, dishes_per_restaurant=1
            )
            dishes += [dish for match in matches.restaurants for dish in match.dishes]
        return SuggestionsOut(slot=slot, label=label, cuisines=cuisines, dishes=dishes[:3])

    # --- Cart ---

    def _cart_state(self, session: Session, user: UserContext) -> CartState:
        items = session.scalars(
            select(CartItem)
            .where(CartItem.user_id == user.user_id)
            .options(joinedload(CartItem.dish).joinedload(Dish.restaurant))
            .order_by(CartItem.dish_id)
            .execution_options(populate_existing=True)
        ).all()
        state = CartState()
        if not items:
            return state
        state.restaurant = restaurant = items[0].dish.restaurant
        state.refusal = self._restaurant_problem(restaurant, user)
        for item in items:
            dish = item.dish
            problem = self._dish_problem(dish, user)
            state.refusal = state.refusal or problem
            state.lines.append(
                CartLine(
                    dish_id=dish.id,
                    name=dish.name,
                    unit_price=dish.price,
                    quantity=item.quantity,
                    line_total=dish.price * item.quantity,
                    veg_type=dish.veg_type,
                    spice_level=dish.spice_level,
                    allergens=dish.allergens,
                    problem=problem.message if problem else None,
                )
            )
        state.total = sum(line.line_total for line in state.lines)
        state.eta = self._eta(max(i.dish.prep_minutes for i in items), restaurant, user)
        state.hash = rules.cart_hash(
            restaurant.id,
            [(line.dish_id, line.quantity, line.unit_price) for line in state.lines],
            user.cart_exclusions,
        )
        return state

    def _cart_fields(self, state: CartState, user: UserContext) -> dict[str, object]:
        warnings = [line.problem for line in state.lines if line.problem]
        if state.refusal and state.refusal.message not in warnings:
            warnings.append(state.refusal.message)
        if user.default_budget is not None and state.total > user.default_budget:
            warnings.append(
                f"₹{state.total:,} is over your usual budget of ₹{user.default_budget:,}."
            )
        return {
            "restaurant_id": state.restaurant.id if state.restaurant else None,
            "restaurant_name": state.restaurant.name if state.restaurant else None,
            "items": state.lines,
            "total_amount": state.total,
            "eta_minutes": state.eta,
            "excluded_allergens": sorted(user.forbidden),
            "warnings": warnings,
        }

    def view_cart(self, user_id: str) -> CartOut:
        try:
            with self._transaction() as session:
                user = self._context(session, user_id)
                return CartOut(**self._cart_fields(self._cart_state(session, user), user))  # type: ignore[arg-type]
        except Refusal as refusal:
            return CartOut(ok=False, reason=refusal.reason, message=refusal.message)

    def _refused_cart(self, user_id: str, refusal: Refusal) -> CartOut:
        return self.view_cart(user_id).model_copy(
            update={"ok": False, "reason": refusal.reason, "message": refusal.message}
        )

    def add_to_cart(
        self,
        user_id: str,
        dish_id: str,
        quantity: int = 1,
        exclude_allergens: list[str] | None = None,
    ) -> CartOut:
        """Set a dish's quantity. Zero removes it."""
        try:
            if exclude_allergens:
                self.tighten_exclusions(user_id, exclude_allergens)
            with self._transaction() as session:
                cart = self._lock_cart(session, user_id)
                self._set_quantity(session, cart, dish_id.strip().upper(), quantity)
        except Refusal as refusal:
            return self._refused_cart(user_id, refusal)
        return self.view_cart(user_id)

    def tighten_exclusions(self, user_id: str, values: list[str]) -> None:
        """Committed on its own: "no peanuts" must outlive a refusal of the dish it came with."""
        extra = self._allergens(values)
        with self._transaction() as session:
            cart = self._lock_cart(session, user_id)
            merged = sorted({*cart.exclude_allergens, *extra})
            if merged != cart.exclude_allergens:
                cart.exclude_allergens = merged
                self._touch_cart(session, cart)

    def _set_quantity(self, session: Session, cart: Cart, dish_id: str, quantity: int) -> None:
        if not 0 <= quantity <= 100:
            raise Refusal(Reason.INVALID_INPUT, "Quantity must be between 0 and 100.")
        item = session.get(CartItem, (cart.user_id, dish_id), populate_existing=True)

        if quantity == 0:
            if item is None:
                raise Refusal(Reason.NOT_FOUND, f"{dish_id} isn't in your cart.")
            session.delete(item)
            session.flush()
            if not session.scalar(
                select(func.count()).select_from(CartItem).where(CartItem.user_id == cart.user_id)
            ):
                cart.restaurant_id = None
            self._touch_cart(session, cart)
            return

        dish = session.get(Dish, dish_id)
        if dish is None:
            raise Refusal(Reason.NOT_FOUND, f"There is no dish {dish_id!r}.")
        user = self._context(session, cart.user_id)
        problem = self._restaurant_problem(dish.restaurant, user) or self._dish_problem(dish, user)
        if problem:
            raise problem
        if cart.restaurant_id not in (None, dish.restaurant_id):
            current = session.get(Restaurant, cart.restaurant_id)
            raise Refusal(
                Reason.DIFFERENT_RESTAURANT,
                f"Your cart is from {current.name if current else cart.restaurant_id}. An order "
                "can only come from one restaurant, so remove those items first.",
            )
        if item is not None and item.quantity == quantity:
            return
        if item is None:
            session.add(CartItem(user_id=cart.user_id, dish_id=dish.id, quantity=quantity))
        else:
            item.quantity = quantity
        cart.restaurant_id = dish.restaurant_id
        self._touch_cart(session, cart)

    def clear_cart(self, user_id: str) -> CartOut:
        """Empty the cart and drop request-level exclusions. The user's own action, not a tool."""
        with self._transaction() as session:
            cart = self._lock_cart(session, user_id)
            self._empty_cart(session, cart)
        return self.view_cart(user_id)

    def _empty_cart(self, session: Session, cart: Cart) -> None:
        session.execute(delete(CartItem).where(CartItem.user_id == cart.user_id))
        cart.restaurant_id = None
        cart.exclude_allergens = []
        self._touch_cart(session, cart)

    # --- Preview and place ---

    @staticmethod
    def _orderable(state: CartState) -> Restaurant:
        if state.restaurant is None:
            raise Refusal(Reason.EMPTY_CART, "Your cart is empty.")
        if state.refusal:
            raise state.refusal
        return state.restaurant

    def preview_order(
        self, user_id: str, max_total: int | None = None, recheck_token: str | None = None
    ) -> PreviewOut:
        try:
            with self._transaction() as session:
                self._lock_cart(session, user_id)
                user = self._context(session, user_id)
                state = self._cart_state(session, user)
                self._orderable(state)
                if max_total is not None and state.total > max_total:
                    raise Refusal(
                        Reason.BUDGET,
                        f"The total is ₹{state.total:,}, over the ₹{max_total:,} limit you set.",
                    )
                return self._issue_preview(session, user, state, recheck_token)
        except Refusal as refusal:
            cart = self._refused_cart(user_id, refusal)
            return PreviewOut(**cart.model_dump(), status="refused")

    def _issue_preview(
        self, session: Session, user: UserContext, state: CartState, recheck_token: str | None
    ) -> PreviewOut:
        now = self._clock.now()
        limit = self._settings.high_value_threshold
        binding = {
            "user_id": user.user_id,
            "cart_hash": state.hash,
            "address_hash": user.address_hash,
            "total_amount": state.total,
            "created_at": now,
        }
        preview = PreviewOut(
            **self._cart_fields(state, user),  # type: ignore[arg-type]
            status="ready",
            delivery_address=user.address_label,
        )

        recheck_id: str | None = None
        if state.total > limit:
            if not recheck_token:
                preview.recheck_token = f"rck_{secrets.token_urlsafe(24)}"
                preview.expires_at = now + timedelta(seconds=self._settings.recheck_ttl_seconds)
                session.add(
                    RecheckToken(id=preview.recheck_token, expires_at=preview.expires_at, **binding)
                )
                preview.status = "recheck_required"
                preview.message = (
                    f"₹{state.total:,} is above ₹{limit:,}. Ask the user to confirm this large order, "
                    "then call preview_order again with recheck_token."
                )
                return preview
            recheck_id = self._claim(session, RecheckToken, recheck_token, user, state)
            if recheck_id is None:
                raise Refusal(
                    Reason.RECHECK_REQUIRED,
                    "That recheck token is unknown, expired, used, or for a different cart. Call "
                    "preview_order without it to start the large-order check again.",
                )

        preview.confirmation_id = f"cfm_{secrets.token_urlsafe(24)}"
        preview.expires_at = now + timedelta(seconds=self._settings.confirmation_ttl_seconds)
        preview.message = "Show this to the user and wait for a clear yes before place_order."
        session.add(
            Confirmation(
                id=preview.confirmation_id,
                recheck_token_id=recheck_id,
                expires_at=preview.expires_at,
                **binding,
            )
        )
        return preview

    def _claim(
        self,
        session: Session,
        model: type[Confirmation] | type[RecheckToken],
        token: str,
        user: UserContext,
        state: CartState,
    ) -> str | None:
        """Spend a single-use token in one conditional UPDATE, so only one caller can win."""
        now = self._clock.now()
        return session.scalar(
            update(model)
            .where(
                model.id == token.strip(),
                model.user_id == user.user_id,
                model.cart_hash == state.hash,
                model.address_hash == user.address_hash,
                model.used_at.is_(None),
                model.invalidated_at.is_(None),
                model.expires_at > now,
            )
            .values(used_at=now)
            .returning(model.id)
            .execution_options(synchronize_session=False)
        )

    def place_order(self, user_id: str, confirmation_id: str) -> OrderOut:
        try:
            with self._transaction() as session:
                order_id = self._place(session, user_id, confirmation_id)
        except Refusal as refusal:
            return OrderOut(ok=False, reason=refusal.reason, message=refusal.message)
        return self.track_order(user_id, order_id)

    def _place(self, session: Session, user_id: str, confirmation_id: str) -> str:
        cart = self._lock_cart(session, user_id)
        user = self._context(session, user_id)
        state = self._cart_state(session, user)
        claimed = self._claim(session, Confirmation, confirmation_id, user, state)
        if claimed is None:
            if session.scalar(
                select(RecheckToken.id).where(
                    RecheckToken.id == confirmation_id.strip(), RecheckToken.user_id == user_id
                )
            ):
                raise Refusal(
                    Reason.RECHECK_REQUIRED,
                    "That is a recheck token. Ask the user again, then call preview_order with it.",
                )
            raise Refusal(
                Reason.INVALID_CONFIRMATION,
                "This confirmation is unknown, expired, already used, or for a cart or address "
                "that has since changed. Preview the order again.",
            )
        # The profile may have changed since the preview; a refusal here rolls the claim back.
        restaurant = self._orderable(state)
        confirmation = session.get_one(Confirmation, claimed)
        if state.total > self._settings.high_value_threshold and not confirmation.recheck_token_id:
            raise Refusal(Reason.RECHECK_REQUIRED, "Large orders need the two-step preview.")

        now = self._clock.now()
        order = Order(
            id=f"ORD-{secrets.token_hex(5).upper()}",
            user_id=user_id,
            restaurant_id=restaurant.id,
            confirmation_id=claimed,
            total_amount=state.total,
            eta_minutes=state.eta or 0,
            delivery_address=user.address_label,
            delivery_lat=user.lat,
            delivery_lng=user.lng,
            placed_at=now,
            items=[
                OrderItem(
                    dish_id=line.dish_id,
                    name=line.name,
                    unit_price=line.unit_price,
                    quantity=line.quantity,
                )
                for line in state.lines
            ],
        )
        session.add(order)
        session.flush()
        self._empty_cart(session, cart)
        return order.id

    def preview_is_live(self, user_id: str, token: str) -> bool:
        """Whether a preview could still be acted on. Genie checks this before honouring a yes."""
        model = Confirmation if token.startswith("cfm_") else RecheckToken
        with self._transaction() as session:
            user = self._context(session, user_id)
            state = self._cart_state(session, user)
            row = session.get(model, token)
            return (
                row is not None
                and row.user_id == user_id
                and row.used_at is None
                and row.invalidated_at is None
                and row.expires_at > self._clock.now()
                and row.cart_hash == state.hash
                and row.address_hash == user.address_hash
            )

    def discard_previews(self, user_id: str) -> None:
        with self._transaction() as session:
            self._lock_cart(session, user_id)
            invalidate_previews(session, user_id, self._clock.now())

    # --- Orders ---

    def _own_order(self, session: Session, user_id: str, order_id: str) -> Order:
        order = session.scalar(
            select(Order)
            .where(Order.id == order_id.strip().upper(), Order.user_id == user_id)
            .options(joinedload(Order.restaurant), selectinload(Order.items))
            .execution_options(populate_existing=True)
        )
        if order is None:
            raise Refusal(Reason.NOT_FOUND, f"You have no order {order_id!r}.")
        return order

    def _sync_events(self, session: Session, order: Order, now: datetime) -> list[lifecycle.Stage]:
        """Backfill every stage reached so far with its computed time, not the time we looked."""
        reached = lifecycle.timeline(self._settings, order.placed_at, order.cancelled_at, now)
        recorded = set(
            session.scalars(select(OrderEvent.seq).where(OrderEvent.order_id == order.id))
        )
        missing = [
            {
                "order_id": order.id,
                "seq": stage.seq,
                "user_id": order.user_id,
                "status": stage.status,
                "occurred_at": stage.at,
            }
            for stage in reached
            if stage.seq not in recorded
        ]
        if missing:
            # Another reader may be backfilling the same rows; both compute identical values.
            postgres = session.get_bind().dialect.name == "postgresql"
            insert = postgresql.insert if postgres else sqlite.insert
            session.execute(insert(OrderEvent).values(missing).on_conflict_do_nothing())
        return reached

    def _order_out(self, session: Session, order: Order) -> OrderOut:
        now = self._clock.now()
        reached = self._sync_events(session, order, now)
        status = reached[-1].status
        done = status in lifecycle.TERMINAL
        return OrderOut(
            order_id=order.id,
            status=status,
            restaurant_id=order.restaurant_id,
            restaurant_name=order.restaurant.name,
            items=[
                OrderLine(
                    dish_id=i.dish_id, name=i.name, unit_price=i.unit_price, quantity=i.quantity
                )
                for i in order.items
            ],
            total_amount=order.total_amount,
            delivery_address=order.delivery_address,
            eta_minutes=order.eta_minutes,
            remaining_minutes=0
            if done
            else lifecycle.remaining_eta(self._settings, order.placed_at, order.eta_minutes, now),
            can_cancel=not done and status != lifecycle.OUT_FOR_DELIVERY,
            placed_at=order.placed_at,
            timeline=[TimelineEntry(seq=s.seq, status=s.status, at=s.at) for s in reached],
        )

    def track_order(self, user_id: str, order_id: str) -> OrderOut:
        try:
            with self._transaction() as session:
                return self._order_out(session, self._own_order(session, user_id, order_id))
        except Refusal as refusal:
            return OrderOut(ok=False, reason=refusal.reason, message=refusal.message)

    def list_orders(self, user_id: str, limit: int = 20) -> list[OrderOut]:
        with self._transaction() as session:
            orders = session.scalars(
                select(Order)
                .where(Order.user_id == user_id)
                .options(joinedload(Order.restaurant), selectinload(Order.items))
                .order_by(Order.placed_at.desc(), Order.id)
                .limit(limit)
            ).all()
            return [self._order_out(session, order) for order in orders]

    def cancel_order(self, user_id: str, order_id: str) -> OrderOut:
        now = self._clock.now()
        cutoff = now - timedelta(seconds=self._settings.stage_out_for_delivery_seconds)
        try:
            with self._transaction() as session:
                order = self._own_order(session, user_id, order_id)
                cancelled = session.scalar(
                    update(Order)
                    .where(
                        Order.id == order.id,
                        Order.user_id == user_id,
                        Order.cancelled_at.is_(None),
                        Order.placed_at > cutoff,
                    )
                    .values(cancelled_at=now)
                    .returning(Order.id)
                    .execution_options(synchronize_session=False)
                )
                order = self._own_order(session, user_id, order_id)
                current = self._order_out(session, order)
        except Refusal as refusal:
            return OrderOut(ok=False, reason=refusal.reason, message=refusal.message)
        if cancelled is None:
            state = (current.status or "").replace("_", " ").lower()
            return current.model_copy(
                update={
                    "ok": False,
                    "reason": Reason.TOO_LATE,
                    "message": f"This order is already {state}, so it can't be cancelled.",
                }
            )
        return current

    # --- Preference memory ---

    def usual(self, user_id: str) -> UsualOut | None:
        """The most frequently repeated order. Ties go to the more recent one."""
        with self._transaction() as session:
            orders = session.scalars(
                select(Order)
                .where(Order.user_id == user_id, Order.cancelled_at.is_(None))
                .options(joinedload(Order.restaurant), selectinload(Order.items))
                .order_by(Order.placed_at.desc(), Order.id)
            ).all()
            if not orders:
                return None

            def signature(order: Order) -> tuple[object, ...]:
                return (order.restaurant_id, *((i.dish_id, i.quantity) for i in order.items))

            counts = Counter(signature(order) for order in orders)
            best = max(orders, key=lambda order: counts[signature(order)])
            user = self._context(session, user_id)
            problem = self._restaurant_problem(best.restaurant, user)
            for item in best.items:
                dish = session.get_one(Dish, item.dish_id)
                problem = problem or self._dish_problem(dish, user)
            return UsualOut(
                restaurant_id=best.restaurant_id,
                restaurant_name=best.restaurant.name,
                items=[
                    OrderLine(
                        dish_id=i.dish_id, name=i.name, unit_price=i.unit_price, quantity=i.quantity
                    )
                    for i in best.items
                ],
                times_ordered=counts[signature(best)],
                available=problem is None,
                problem=problem.message if problem else None,
            )

    def add_usual(self, user_id: str) -> CartOut:
        usual = self.usual(user_id)
        if usual is None:
            return self._refused_cart(
                user_id, Refusal(Reason.NOT_FOUND, "You haven't ordered anything yet.")
            )
        cart = self.view_cart(user_id)
        for item in usual.items:
            cart = self.add_to_cart(user_id, item.dish_id, item.quantity)
            if not cart.ok:
                break
        return cart


def city_centroid(session: Session, city: str) -> tuple[float, float]:
    lat, lng = session.execute(
        select(func.avg(Restaurant.lat), func.avg(Restaurant.lng)).where(Restaurant.city == city)
    ).one()
    if lat is None:
        raise Refusal(Reason.NOT_FOUND, f"We don't deliver in {city} yet.")
    return float(lat), float(lng)


def invalidate_previews(session: Session, user_id: str, now: datetime) -> None:
    for model in (Confirmation, RecheckToken):
        session.execute(
            update(model)
            .where(
                model.user_id == user_id, model.used_at.is_(None), model.invalidated_at.is_(None)
            )
            .values(invalidated_at=now)
            .execution_options(synchronize_session=False)
        )
