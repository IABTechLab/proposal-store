"""How many requests each buyer or marketplace may send in a minute. After that it gets a 429 until the
minute is up. Counted per company, so a buyer with several agents or a fresh passport shares one count.
It is kept in memory, per process, and the seller's own team isn't limited."""

from __future__ import annotations

import math
import time
from collections.abc import Callable

from ..errors import RateLimited

WINDOW = 60.0


class RateLimiter:
    def __init__(self, per_minute: int, timer: Callable[[], float] = time.monotonic) -> None:
        if per_minute < 0:
            raise ValueError(f"rate_limit is requests a minute, or 0 for no limit, not {per_minute}")
        self.per_minute = per_minute
        self.timer = timer
        self._windows: dict[str, tuple[float, int]] = {}

    def take(self, who: str) -> None:
        if not self.per_minute:
            return
        at = self.timer()
        start, count = self._windows.get(who, (at, 0))
        if at - start >= WINDOW:
            start, count = at, 0
        if count >= self.per_minute:
            wait = max(1, math.ceil(WINDOW - (at - start)))
            raise RateLimited(
                f"more than {self.per_minute} requests in a minute; try again in {wait} seconds",
                retry_after=wait,
            )
        self._windows[who] = (start, count + 1)
