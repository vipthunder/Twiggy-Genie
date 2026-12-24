import asyncio
import time
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Header, Query, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse

from app.api.deps import CallerDep, Services, ServicesDep
from app.commerce import lifecycle
from app.commerce.rules import ALLERGEN_TAGS, CITIES, DIETS
from app.schemas import (
    CartItemIn,
    CartOut,
    MenuOut,
    OrderOut,
    PlaceIn,
    PreviewIn,
    PreviewOut,
    Reason,
    Result,
    SearchOut,
    SortBy,
    SuggestionsOut,
    UsualOut,
)
from app.sse import HEARTBEAT, Event, stream

router = APIRouter(prefix="/api", tags=["commerce"])

CUISINES = (
    "Biryani",
    "Chinese",
    "Desserts",
    "Healthy",
    "North Indian",
    "Seafood",
    "South Indian",
    "Street Food",
)


def _with_status[R: Result](response: Response, result: R) -> R:
    """Refusals keep their typed body; the status code says which kind they are."""
    if not result.ok:
        response.status_code = {Reason.NOT_FOUND: 404, Reason.INVALID_INPUT: 422}.get(
            result.reason or Reason.INVALID_INPUT, 409
        )
    return result


@router.get("/meta")
def meta(services: ServicesDep) -> dict[str, object]:
    return {
        "cities": CITIES,
        "diets": DIETS,
        "allergens": ALLERGEN_TAGS,
        "cuisines": CUISINES,
        "genie_ready": services.settings.llm_configured,
        "guest_access": services.settings.enable_eval_token,
        "high_value_threshold": services.settings.high_value_threshold,
    }


@router.get("/restaurants")
def search(
    caller: CallerDep,
    services: ServicesDep,
    response: Response,
    query: Annotated[str | None, Query(max_length=120)] = None,
    cuisine: str | None = None,
    veg: bool | None = None,
    max_price: Annotated[int | None, Query(gt=0)] = None,
    min_rating: Annotated[float | None, Query(ge=0, le=5)] = None,
    min_spice: Annotated[int | None, Query(ge=0, le=5)] = None,
    max_spice: Annotated[int | None, Query(ge=0, le=5)] = None,
    max_eta_minutes: Annotated[int | None, Query(gt=0)] = None,
    exclude_allergens: Annotated[list[str] | None, Query()] = None,
    sort_by: SortBy = "relevance",
    limit: Annotated[int, Query(ge=1, le=20)] = 10,
) -> SearchOut:
    return _with_status(
        response,
        services.commerce.search_restaurants(
            caller.user_id,
            query=query,
            cuisine=cuisine,
            veg=veg,
            max_price=max_price,
            min_rating=min_rating,
            min_spice=min_spice,
            max_spice=max_spice,
            max_eta_minutes=max_eta_minutes,
            exclude_allergens=exclude_allergens,
            sort_by=sort_by,
            limit=limit,
        ),
    )


@router.get("/restaurants/{restaurant_id}/menu")
def menu(
    restaurant_id: str, caller: CallerDep, services: ServicesDep, response: Response
) -> MenuOut:
    return _with_status(response, services.commerce.get_menu(caller.user_id, restaurant_id))


@router.get("/suggestions")
def suggestions(caller: CallerDep, services: ServicesDep) -> SuggestionsOut:
    return services.commerce.suggestions(caller.user_id)


@router.get("/cart")
def view_cart(caller: CallerDep, services: ServicesDep) -> CartOut:
    return services.commerce.view_cart(caller.user_id)


@router.put("/cart/items")
def set_cart_item(
    body: CartItemIn, caller: CallerDep, services: ServicesDep, response: Response
) -> CartOut:
    return _with_status(
        response,
        services.commerce.add_to_cart(
            caller.user_id, body.dish_id, body.quantity, body.exclude_allergens
        ),
    )


@router.delete("/cart")
def clear_cart(caller: CallerDep, services: ServicesDep) -> CartOut:
    services.genie.forget_request(caller.user_id)
    return services.commerce.clear_cart(caller.user_id)


@router.get("/usual")
def usual(caller: CallerDep, services: ServicesDep) -> UsualOut | None:
    return services.commerce.usual(caller.user_id)


@router.post("/cart/usual")
def add_usual(caller: CallerDep, services: ServicesDep, response: Response) -> CartOut:
    return _with_status(response, services.commerce.add_usual(caller.user_id))


@router.post("/orders/preview")
def preview(
    body: PreviewIn, caller: CallerDep, services: ServicesDep, response: Response
) -> PreviewOut:
    return _with_status(
        response,
        services.commerce.preview_order(caller.user_id, body.max_total, body.recheck_token),
    )


@router.post("/orders", status_code=201)
def place(body: PlaceIn, caller: CallerDep, services: ServicesDep, response: Response) -> OrderOut:
    return _with_status(
        response, services.commerce.place_order(caller.user_id, body.confirmation_id)
    )


@router.get("/orders")
def list_orders(caller: CallerDep, services: ServicesDep) -> list[OrderOut]:
    return services.commerce.list_orders(caller.user_id)


@router.get("/orders/{order_id}")
def track(order_id: str, caller: CallerDep, services: ServicesDep, response: Response) -> OrderOut:
    return _with_status(response, services.commerce.track_order(caller.user_id, order_id))


@router.post("/orders/{order_id}/cancel")
def cancel(order_id: str, caller: CallerDep, services: ServicesDep, response: Response) -> OrderOut:
    return _with_status(response, services.commerce.cancel_order(caller.user_id, order_id))


@router.get("/orders/{order_id}/stream", response_class=StreamingResponse)
async def track_live(
    order_id: str,
    caller: CallerDep,
    services: ServicesDep,
    response: Response,
    last_event_id: Annotated[int, Header()] = 0,
):  # type: ignore[no-untyped-def]
    """Status changes as SSE. Event IDs are stage numbers, so Last-Event-ID resumes exactly."""
    order = await run_in_threadpool(services.commerce.track_order, caller.user_id, order_id)
    if not order.ok:
        return Response(order.model_dump_json(), 404, media_type="application/json")
    return stream(_order_updates(services, caller.user_id, order_id, last_event_id))


async def _order_updates(
    services: Services, user_id: str, order_id: str, last_seq: int
) -> AsyncIterator[str]:
    settings = services.settings
    started = last_sent = time.monotonic()
    yield "retry: 2000\n\n"
    while time.monotonic() - started < settings.sse_max_seconds:
        order = await run_in_threadpool(services.commerce.track_order, user_id, order_id)
        for entry in order.timeline:
            if entry.seq > last_seq:
                data = order.model_dump(mode="json") | {
                    "status": entry.status,
                    "at": entry.at.isoformat(),
                }
                yield Event("status", data, id=entry.seq).encode()
                last_seq, last_sent = entry.seq, time.monotonic()
        if order.status in lifecycle.TERMINAL:
            yield Event("end", {"status": order.status}).encode()
            return
        if time.monotonic() - last_sent >= settings.sse_heartbeat_seconds:
            yield HEARTBEAT
            last_sent = time.monotonic()
        await asyncio.sleep(settings.sse_poll_seconds)
