from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from app.config import Settings


class Clock:
    """Source of "now". Evals freeze it so open hours and expiry are reproducible."""

    def __init__(self, timezone: str = "Asia/Kolkata", frozen_at: datetime | None = None) -> None:
        self._zone = ZoneInfo(timezone)
        self._frozen_at = frozen_at

    def now(self) -> datetime:
        return (self._frozen_at or datetime.now(UTC)).astimezone(UTC)

    def local(self) -> datetime:
        return self.now().astimezone(self._zone)


def clock_from_settings(settings: Settings) -> Clock:
    frozen = None
    if settings.eval_frozen_time:
        frozen = datetime.fromisoformat(settings.eval_frozen_time)
        if frozen.tzinfo is None:
            raise ValueError("EVAL_FROZEN_TIME needs a UTC offset, e.g. 2026-12-23T13:00:00+05:30")
    return Clock(settings.timezone, frozen)
