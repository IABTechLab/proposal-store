"""A stand-in FreeWheel Streaming Hub for development and tests (`SandboxFreeWheelTransport`)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

from ...errors import AdapterError
from ..base import NoOrder


class SandboxFreeWheelTransport:
    """A stand-in Streaming Hub. A booked deal is ACTIVE and delivers across its flight with the clock.

    Given the store's storage, it keeps its deals there, so a booking made before a restart is still
    in "FreeWheel" after it. Its inventory carries the same ids as the other sandboxes' video and CTV
    units, so the demo seed books on it.
    """

    COLLECTION = "sandbox_freewheel"

    def __init__(
        self,
        inventory: list[dict[str, Any]] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        storage: Any = None,
        state_key: str = "state",
    ) -> None:
        self.inventory = inventory if inventory is not None else DEFAULT_INVENTORY
        self.clock = clock
        self.storage = storage
        self.state_ref = (self.COLLECTION, state_key)  # one sandbox per connection
        saved = (storage.get(*self.state_ref) if storage is not None else None) or {}
        self.deals: dict[str, dict[str, Any]] = saved.get("deals", {})
        self._next = saved.get("next", 8000)

    def _save(self) -> None:
        if self.storage is not None:
            self.storage.put(*self.state_ref, {"deals": self.deals, "next": self._next})

    async def list_inventory(self) -> list[dict[str, Any]]:
        return [dict(p) for p in self.inventory]

    async def buyers(self, seat_ids: list[str]) -> list[int]:
        return [int.from_bytes(s.encode()[:4], "big") for s in seat_ids]

    async def get_deal(self, deal_id: str) -> dict[str, Any] | None:
        deal = self.deals.get(deal_id)
        return self._live(deal) if deal else None

    async def book_deal(self, deal: dict[str, Any]) -> dict[str, Any]:
        if deal["deal_id"] in self.deals:
            raise AdapterError(f"FreeWheel: deal {deal['deal_id']} already exists")
        known = {p["id"] for p in self.inventory}
        unknown = [i for i in deal.get("inventory_ids", []) if i not in known]
        if unknown:
            raise AdapterError(f"FreeWheel: no inventory {', '.join(unknown)}")
        self._next += 1
        saved = {**deal, "id": self._next, "status": "ACTIVE"}
        self.deals[deal["deal_id"]] = saved
        self._save()
        return self._live(saved)

    async def update_deal(self, deal_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        if deal_id not in self.deals:
            raise NoOrder(f"FreeWheel: no deal {deal_id}")
        self.deals[deal_id] = {**self.deals[deal_id], **updates}
        self._save()
        return self._live(self.deals[deal_id])

    def _live(self, deal: dict[str, Any]) -> dict[str, Any]:
        """Delivery so far, and ARCHIVED once the flight has ended."""
        start = date.fromisoformat(deal["start_time"][:10])
        end = date.fromisoformat(deal["end_time"][:10])
        today = self.clock().date()
        if deal["status"] != "ACTIVE" or today < start:
            return {**deal, "delivered_impressions": 0}
        done = 1.0 if today > end else ((today - start).days + 1) / ((end - start).days + 1)
        delivered = int(deal.get("impressions_goal", 0) * done)
        return {**deal, "status": "ARCHIVED" if today > end else "ACTIVE", "delivered_impressions": delivered}


DEFAULT_INVENTORY: list[dict[str, Any]] = [
    {
        "id": "au-markets-video",
        "name": "Markets · In-stream video",
        "type": "template_deal",
        "channel": "video",
        "capacity": 12_000_000,
        "ad_formats": ["16:9"],
        "floor_price": 38.0,
        "currency": "USD",
    },
    {
        "id": "au-ctv-news",
        "name": "CTV app · News pods",
        "type": "template_deal",
        "channel": "ctv",
        "capacity": 6_000_000,
        "ad_formats": ["15s", "30s"],
        "floor_price": 52.0,
        "currency": "USD",
    },
]
