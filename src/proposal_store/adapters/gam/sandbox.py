"""A stand-in GAM network for development and tests (`SandboxGamTransport`)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

from ...models import money


class SandboxGamTransport:
    """A stand-in GAM network. Delivery advances with the clock across the flight.

    Given the store's storage, it keeps its orders, line items and creatives there, so a
    booking made before a restart (or by `proposal-store seed`) is still in "GAM" after it.
    """

    COLLECTION = "sandbox_gam"

    def __init__(
        self,
        ad_units: list[dict[str, Any]] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        storage: Any = None,
        state_key: str = "state",
    ) -> None:
        self.ad_units = ad_units if ad_units is not None else DEFAULT_AD_UNITS
        self.clock = clock
        self.storage = storage
        self.state_ref = (self.COLLECTION, state_key)  # one sandbox per connection
        saved = storage.get(*self.state_ref) if storage is not None else None
        saved = saved or {}
        self.orders: dict[str, dict[str, Any]] = saved.get("orders", {})
        self.line_items: dict[str, dict[str, Any]] = saved.get("line_items", {})
        self.deals: dict[str, dict[str, Any]] = saved.get("deals", {})
        self.creatives: dict[str, dict[str, Any]] = saved.get("creatives", {})
        self.lica: list[tuple[str, str]] = [tuple(x) for x in saved.get("lica", [])]
        self._next = saved.get("next", 1000)

    def _id(self) -> str:
        self._next += 1
        return str(self._next)

    def _save(self) -> None:
        if self.storage is not None:
            state = {
                "orders": self.orders,
                "line_items": self.line_items,
                "deals": self.deals,
                "creatives": self.creatives,
                "lica": self.lica,
                "next": self._next,
            }
            self.storage.put(*self.state_ref, state)

    async def list_ad_units(self) -> list[dict[str, Any]]:
        return [dict(u) for u in self.ad_units]

    async def list_audience_segments(self) -> list[dict[str, Any]]:
        return [dict(s) for s in AUDIENCES]

    async def find_order(self, external_id: str) -> dict[str, Any] | None:
        return next((o for o in self.orders.values() if o["externalOrderId"] == external_id), None)

    async def create_order(self, order: dict[str, Any]) -> dict[str, Any]:
        order = {**order, "id": self._id(), "status": "DRAFT"}
        self.orders[order["id"]] = order
        self._save()
        return order

    async def approve_order(self, order_id: str) -> None:
        self.orders[order_id] = {**self.orders[order_id], "status": "APPROVED"}
        self._save()

    async def cancel_order(self, order_id: str) -> None:
        self.orders[order_id] = {**self.orders[order_id], "status": "ARCHIVED"}
        self._save()

    async def create_line_item(self, line_item: dict[str, Any]) -> dict[str, Any]:
        li = {**line_item, "id": self._id()}
        self.line_items[li["id"]] = li
        self._save()
        return li

    async def create_deal(self, deal: dict[str, Any]) -> dict[str, Any]:
        self.deals[deal["externalDealId"]] = deal
        self.line_items[deal["lineItemId"]]["dealId"] = deal["externalDealId"]
        self._save()
        return deal

    async def create_creative(self, creative: dict[str, Any]) -> dict[str, Any]:
        existing = next(
            (c for c in self.creatives.values() if c["externalId"] == creative["externalId"]), None
        )
        if existing:
            return existing
        c = {**creative, "id": self._id()}
        self.creatives[c["id"]] = c
        self._save()
        return c

    async def associate(self, line_item_id: str, creative_id: str) -> None:
        if (line_item_id, creative_id) not in self.lica:
            self.lica.append((line_item_id, creative_id))
            self._save()

    async def update_line_item(self, line_item_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        self.line_items[line_item_id] = {**self.line_items[line_item_id], **patch}
        self._save()
        return self.line_items[line_item_id]

    async def report(self, order_ids: list[str], start: date, end: date) -> list[dict[str, Any]]:
        """Daily rows like GAM's delivery report: the line item's units spread evenly over its flight,
        up to today; 0.1% of impressions are clicks."""
        today = self.clock().date()
        rows = []
        for li in self.line_items.values():
            if li["orderId"] not in order_ids:
                continue
            first, last = date.fromisoformat(li["startDate"]), date.fromisoformat(li["endDate"])
            per_day = li["unitsBought"] // ((last - first).days + 1)
            rate = li["costPerUnit"]["amount"]
            day = max(first, start)
            while day <= min(last, end, today):
                clicks = per_day // 1000
                revenue = clicks * rate if li["costType"] == "CPC" else per_day * rate / 1000
                rows.append(
                    {
                        "order_id": li["orderId"],
                        "line_item_id": li["id"],
                        "date": day,
                        "impressions": per_day,
                        "clicks": clicks,
                        "revenue": money(revenue),
                    }
                )
                day += timedelta(days=1)
        return rows

    async def line_items_for_order(self, order_id: str) -> list[dict[str, Any]]:
        today = self.clock().date()
        out = []
        for li in self.line_items.values():
            if li["orderId"] != order_id:
                continue
            start, end = date.fromisoformat(li["startDate"]), date.fromisoformat(li["endDate"])
            if today < start:
                state, done = "ready", 0.0
            elif today > end:
                state, done = "completed", 1.0
            else:
                state = "delivering"
                done = ((today - start).days + 1) / ((end - start).days + 1)
            out.append({**li, "status": state, "delivered": int(li["unitsBought"] * done)})
        return out


AUDIENCES: list[dict[str, Any]] = [
    {"ref": "7100001", "name": "Auto intenders", "size": 4_200_000},
    {"ref": "7100002", "name": "Business decision makers", "size": 1_900_000},
    {"ref": "7100003", "name": "Frequent travelers", "size": 2_600_000},
    {"ref": "7100004", "name": "Sports fans", "size": 5_100_000},
]


DEFAULT_AD_UNITS: list[dict[str, Any]] = [
    {
        "id": "au-home-top",
        "name": "Homepage · Top banner",
        "channel": "display",
        "capacity": 40_000_000,
        "sizes": ["970x250", "728x90"],
    },
    {
        "id": "au-article-mrec",
        "name": "Article · Medium rectangle",
        "channel": "display",
        "capacity": 90_000_000,
        "sizes": ["300x250"],
    },
    {
        "id": "au-markets-video",
        "name": "Markets · In-stream video",
        "channel": "video",
        "capacity": 12_000_000,
        "sizes": ["16:9"],
    },
    {
        "id": "au-ctv-news",
        "name": "CTV app · News pods",
        "channel": "ctv",
        "capacity": 6_000_000,
        "sizes": ["15s", "30s"],
    },
    {
        "id": "au-podcast-midroll",
        "name": "Podcast · Mid-roll",
        "channel": "audio",
        "capacity": 4_000_000,
        "sizes": ["30s"],
    },
    {
        "id": "au-city-screens",
        "name": "City screens · Transit loop",
        "channel": "ooh",
        "capacity": 2_500_000,
        "sizes": ["1080x1920"],
    },
]
