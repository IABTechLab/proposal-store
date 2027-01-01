"""A stand-in Operative.One for development and tests (`SandboxOperativeTransport`)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

from ...errors import AdapterError


class SandboxOperativeTransport:
    """A stand-in Operative.One. Booked lines go live on their start date and deliver across the
    flight with the clock.

    Given the store's storage, it keeps its accounts, sales orders and line items there, so a booking
    made before a restart is still in "Operative" after it. Its product catalog carries the same
    inventory ids as the other sandboxes, so the demo seed books on it.
    """

    COLLECTION = "sandbox_operative"

    def __init__(
        self,
        products: list[dict[str, Any]] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        storage: Any = None,
        state_key: str = "state",
    ) -> None:
        self.products = products if products is not None else DEFAULT_PRODUCTS
        self.clock = clock
        self.storage = storage
        self.state_ref = (self.COLLECTION, state_key)  # one sandbox per connection
        saved = (storage.get(*self.state_ref) if storage is not None else None) or {}
        self.accounts: dict[str, dict[str, Any]] = saved.get("accounts", {})
        self.orders: dict[str, dict[str, Any]] = saved.get("orders", {})
        self.lines: dict[str, dict[str, Any]] = saved.get("lines", {})
        self._next = saved.get("next", 7000)

    def _id(self, prefix: str) -> str:
        self._next += 1
        return f"{prefix}-{self._next}"

    def _save(self) -> None:
        if self.storage is not None:
            self.storage.put(
                *self.state_ref,
                {"accounts": self.accounts, "orders": self.orders, "lines": self.lines, "next": self._next},
            )

    async def list_products(self) -> list[dict[str, Any]]:
        return [dict(p) for p in self.products]

    async def find_account(self, external_id: str) -> dict[str, Any] | None:
        return next((a for a in self.accounts.values() if a["external_id"] == external_id), None)

    async def create_account(self, account: dict[str, Any]) -> dict[str, Any]:
        a = {**account, "id": self._id("ACC")}
        self.accounts[a["id"]] = a
        self._save()
        return a

    async def find_order(self, external_id: str) -> dict[str, Any] | None:
        return next((o for o in self.orders.values() if o["external_id"] == external_id), None)

    async def create_order(self, order: dict[str, Any]) -> dict[str, Any]:
        if order["advertiser_id"] not in self.accounts:
            raise AdapterError(f"Operative: no account {order['advertiser_id']}")
        o = {**order, "id": self._id("SO"), "status": "Proposal"}
        self.orders[o["id"]] = o
        self._save()
        return o

    async def create_line_item(self, order_id: str, line: dict[str, Any]) -> dict[str, Any]:
        if order_id not in self.orders:
            raise AdapterError(f"Operative: no sales order {order_id}")
        if line["product_id"] is not None and not any(p["id"] == line["product_id"] for p in self.products):
            raise AdapterError(f"Operative: no product {line['product_id']}")
        li = {**line, "id": self._id("LI"), "order_id": order_id, "status": "Proposal"}
        self.lines[li["id"]] = li
        self._save()
        return self._live(li)

    async def line_items(self, order_id: str) -> list[dict[str, Any]]:
        return [self._live(li) for li in self.lines.values() if li["order_id"] == order_id]

    async def set_order_status(self, order_id: str, status: str) -> dict[str, Any]:
        order = self.orders.get(order_id)
        if order is None:
            raise AdapterError(f"Operative: no sales order {order_id}")
        if status not in ("Reserved", "Booked", "Cancelled"):
            raise AdapterError(f"Operative: cannot move a sales order to {status}")
        if order["status"] == "Booked" and status == "Reserved":
            raise AdapterError("Operative: a booked sales order cannot go back to Reserved")
        order["status"] = status
        for li in self.lines.values():
            if li["order_id"] == order_id:
                li["status"] = status
        self._save()
        return dict(order)

    async def update_order(self, order_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        if order_id not in self.orders:
            raise AdapterError(f"Operative: no sales order {order_id}")
        self.orders[order_id].update(patch)
        self._save()
        return dict(self.orders[order_id])

    async def update_line_item(self, order_id: str, line_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        li = self.lines.get(line_id)
        if li is None or li["order_id"] != order_id:
            raise AdapterError(f"Operative: no line item {line_id} on sales order {order_id}")
        li.update(patch)
        self._save()
        return self._live(li)

    def _live(self, li: dict[str, Any]) -> dict[str, Any]:
        """A booked line goes live on its start date and completes after its end date."""
        if li["status"] != "Booked":
            return {**li, "delivered": 0}
        today = self.clock().date()
        start, end = date.fromisoformat(li["start_date"]), date.fromisoformat(li["end_date"])
        if today < start:
            return {**li, "delivered": 0}
        if today > end:
            return {**li, "status": "Completed", "delivered": li["quantity"]}
        done = ((today - start).days + 1) / ((end - start).days + 1)
        return {**li, "status": "Live", "delivered": int(li["quantity"] * done)}


def _product(pid: str, name: str, media: str, capacity: int, sizes: list[str], rate: float) -> dict[str, Any]:
    return {
        "id": pid,
        "name": name,
        "media_type": media,
        "product_type": "Guaranteed",
        "capacity": capacity,
        "ad_sizes": sizes,
        "list_rate": rate,
        "cost_type": "CPM",
        "currency": "USD",
    }


DEFAULT_PRODUCTS: list[dict[str, Any]] = [
    _product("au-home-top", "Homepage · Top banner", "display", 40_000_000, ["970x250", "728x90"], 24.0),
    _product("au-article-mrec", "Article · Medium rectangle", "display", 90_000_000, ["300x250"], 18.0),
    _product("au-markets-video", "Markets · In-stream video", "video", 12_000_000, ["16:9"], 38.0),
    _product("au-ctv-news", "CTV app · News pods", "ctv", 6_000_000, ["15s", "30s"], 52.0),
    _product("au-podcast-midroll", "Podcast · Mid-roll", "audio", 4_000_000, ["30s"], 28.0),
    _product("au-city-screens", "City screens · Transit loop", "ooh", 2_500_000, ["9x16-15s"], 18.0),
]
