from typing import Any

from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from app.api.deps import Caller, CallerDep, Services, ServicesDep
from app.schemas import ChatIn, ConfirmIn
from app.sse import event_stream

router = APIRouter(prefix="/api/chat", tags=["genie"])


def _stream(services: Services, events: Any) -> StreamingResponse:
    return event_stream(events, services.settings.sse_heartbeat_seconds)


def _limit(services: Services, caller: Caller) -> None:
    services.chat_limiter.check(caller.user_id)


@router.post("", response_class=StreamingResponse)
async def chat(body: ChatIn, caller: CallerDep, services: ServicesDep):  # type: ignore[no-untyped-def]
    """One Genie turn as SSE: text, text_reset, tool_start, tool_end, cart, preview, order, done."""
    _limit(services, caller)
    return _stream(services, services.genie.chat(caller.user_id, caller.token, body.message))


@router.post("/preview", response_class=StreamingResponse)
async def preview(caller: CallerDep, services: ServicesDep):  # type: ignore[no-untyped-def]
    return _stream(services, services.genie.preview(caller.user_id, caller.token))


@router.post("/confirm", response_class=StreamingResponse)
async def confirm(body: ConfirmIn, caller: CallerDep, services: ServicesDep):  # type: ignore[no-untyped-def]
    return _stream(services, services.genie.confirm(caller.user_id, caller.token, body.pending_id))


@router.get("/history")
def history(caller: CallerDep, services: ServicesDep) -> list[dict[str, Any]]:
    return services.genie.history(caller.user_id)


@router.delete("/history", status_code=204)
def clear_history(caller: CallerDep, services: ServicesDep) -> None:
    services.genie.clear(caller.user_id)
