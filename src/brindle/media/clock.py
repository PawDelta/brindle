"""Where Media gets the time. Every part takes a ``Clock`` so tests drive time
with a fake one and the hosted runner can supply its own."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Protocol


class Clock(Protocol):
    def now(self) -> datetime:
        """The current time, timezone-aware."""


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)
