"""Server-sent events with heartbeats, so proxies don't drop a quiet stream."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from fastapi.responses import StreamingResponse

logger = logging.getLogger(__name__)

HEARTBEAT = ": heartbeat\n\n"
_running: set[asyncio.Task[None]] = set()


@dataclass(frozen=True)
class Event:
    name: str
    data: dict[str, Any]
    id: int | None = None

    def encode(self) -> str:
        prefix = f"id: {self.id}\n" if self.id is not None else ""
        return f"{prefix}event: {self.name}\ndata: {json.dumps(self.data, ensure_ascii=False)}\n\n"


async def _drain(events: AsyncIterator[Event], queue: asyncio.Queue[Event | None]) -> None:
    try:
        async for event in events:
            queue.put_nowait(event)
    except Exception:
        logger.exception("Event stream failed")
        queue.put_nowait(
            Event(
                "error", {"code": "internal", "message": "Something went wrong. Please try again."}
            )
        )
    finally:
        queue.put_nowait(None)


async def _encode(events: AsyncIterator[Event], heartbeat: float) -> AsyncIterator[str]:
    """Run the producer in its own task: a closed tab must not abandon an order half-recorded."""
    queue: asyncio.Queue[Event | None] = asyncio.Queue()
    task = asyncio.create_task(_drain(events, queue))
    _running.add(task)
    task.add_done_callback(_running.discard)
    while True:
        try:
            event = await asyncio.wait_for(queue.get(), heartbeat)
        except TimeoutError:
            yield HEARTBEAT
            continue
        if event is None:
            return
        yield event.encode()


def stream(body: AsyncIterator[str]) -> StreamingResponse:
    return StreamingResponse(
        body,
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )


def event_stream(events: AsyncIterator[Event], heartbeat: float) -> StreamingResponse:
    return stream(_encode(events, heartbeat))
