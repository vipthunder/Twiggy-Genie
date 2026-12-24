"""Order status simulator. Every timestamp is placed_at plus a fixed offset, never "now"."""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from app.config import Settings

PLACED = "PLACED"
ACCEPTED = "ACCEPTED"
PREPARING = "PREPARING"
OUT_FOR_DELIVERY = "OUT_FOR_DELIVERY"
DELIVERED = "DELIVERED"
CANCELLED = "CANCELLED"
TERMINAL = frozenset({DELIVERED, CANCELLED})
CANCELLED_SEQ = 6


@dataclass(frozen=True)
class Stage:
    seq: int
    status: str
    at: datetime


def stages(settings: Settings, placed_at: datetime) -> list[Stage]:
    offsets = [
        (PLACED, 0),
        (ACCEPTED, settings.stage_accepted_seconds),
        (PREPARING, settings.stage_preparing_seconds),
        (OUT_FOR_DELIVERY, settings.stage_out_for_delivery_seconds),
        (DELIVERED, settings.stage_delivered_seconds),
    ]
    return [
        Stage(seq, status, placed_at + timedelta(seconds=offset))
        for seq, (status, offset) in enumerate(offsets, start=1)
    ]


def timeline(
    settings: Settings, placed_at: datetime, cancelled_at: datetime | None, now: datetime
) -> list[Stage]:
    """Stages reached by `now`, oldest first. Cancellation ends the timeline."""
    until = min(now, cancelled_at) if cancelled_at else now
    # PLACED is always present, even if this replica's clock trails the one that placed the order.
    reached = [s for s in stages(settings, placed_at) if s.at <= until or s.status == PLACED]
    if cancelled_at:
        reached.append(Stage(CANCELLED_SEQ, CANCELLED, cancelled_at))
    return reached


def remaining_eta(settings: Settings, placed_at: datetime, eta: int, now: datetime) -> int:
    """Quoted ETA scaled onto the accelerated simulator clock."""
    elapsed = (now - placed_at).total_seconds() / settings.stage_delivered_seconds
    return max(0, math.ceil(eta * (1 - elapsed)))
