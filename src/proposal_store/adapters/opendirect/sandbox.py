"""A stand-in OpenDirect OMS for development and tests (`SandboxOpenDirectTransport`)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import Any

from ...errors import AdapterError
from ..base import NotSupported


class SandboxOpenDirectTransport:
    """A stand-in OpenDirect OMS. Booked lines go in flight on their start date and deliver across
    the flight with the clock.

    Given the store's storage, it keeps its accounts, orders, lines and creatives there, so a
    booking made before a restart is still in the "OMS" after it. Its product catalog carries the
    same inventory ids as the sandbox GAM, so the demo seed books on either.
    """

    COLLECTION = "sandbox_opendirect"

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
        self.lines_by_id: dict[str, dict[str, Any]] = saved.get("lines", {})
        self.creatives: dict[str, dict[str, Any]] = saved.get("creatives", {})
        self.assignments: list[dict[str, Any]] = saved.get("assignments", [])
        self._next = saved.get("next", 5000)

    def _id(self, prefix: str) -> str:
        self._next += 1
        return f"{prefix}-{self._next}"

    def _save(self) -> None:
        if self.storage is not None:
            self.storage.put(
                *self.state_ref,
                {
                    "accounts": self.accounts,
                    "orders": self.orders,
                    "lines": self.lines_by_id,
                    "creatives": self.creatives,
                    "assignments": self.assignments,
                    "next": self._next,
                },
            )

    async def list_products(self) -> list[dict[str, Any]]:
        return [dict(p) for p in self.products]

    async def find_account(self, buyerid: str, advertiserid: str) -> dict[str, Any] | None:
        return next(
            (
                a
                for a in self.accounts.values()
                if (a["buyerid"], a["advertiserid"]) == (buyerid, advertiserid)
            ),
            None,
        )

    async def create_account(self, account: dict[str, Any]) -> dict[str, Any]:
        a = {**account, "id": self._id("acct")}
        self.accounts[a["id"]] = a
        self._save()
        return a

    async def find_order(self, idempotency_key: str) -> dict[str, Any] | None:
        return next(
            (
                o
                for o in self.orders.values()
                if o.get("ext", {}).get("openproposal", {}).get("idempotency_key") == idempotency_key
            ),
            None,
        )

    async def create_order(self, order: dict[str, Any]) -> dict[str, Any]:
        if order["accountid"] not in self.accounts:
            raise AdapterError(f"OpenDirect: no account {order['accountid']}")
        o = {**order, "id": self._id("ord"), "orderstatus": "APPROVED"}
        self.orders[o["id"]] = o
        self._save()
        return o

    async def create_line(self, order_id: str, line: dict[str, Any]) -> dict[str, Any]:
        if order_id not in self.orders:
            raise AdapterError(f"OpenDirect: no order {order_id}")
        product = next((p for p in self.products if p["id"] == line["productid"]), None)
        if product is None and line["productid"] is not None:
            raise AdapterError(f"OpenDirect: no product {line['productid']}")
        li = {**line, "id": self._id("line"), "orderid": order_id, "bookingstatus": "Draft"}
        self.lines_by_id[li["id"]] = li
        self._save()
        return li

    async def lines(self, order_id: str) -> list[dict[str, Any]]:
        return [self._live(li) for li in self.lines_by_id.values() if li["orderid"] == order_id]

    async def line_action(self, order_id: str, line_id: str, action: str) -> dict[str, Any]:
        li = self.lines_by_id.get(line_id)
        if li is None or li["orderid"] != order_id:
            raise AdapterError(f"OpenDirect: no line {line_id} on order {order_id}")
        allowed = {
            "reserve": ({"Draft"}, "Reserved"),
            "book": ({"Draft", "Reserved"}, "Booked"),
            "cancel": ({"Draft", "Reserved", "Booked", "InFlight"}, "Canceled"),
        }
        if action not in allowed:
            raise AdapterError(f"OpenDirect: unknown line action {action}")
        sources, target = allowed[action]
        if li["bookingstatus"] == target:
            return self._live(li)
        if li["bookingstatus"] not in sources:
            raise AdapterError(f"OpenDirect: cannot {action} a line that is {li['bookingstatus']}")
        li["bookingstatus"] = target
        self._save()
        return self._live(li)

    async def update_line(self, order_id: str, line_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        """Takes targeting. New dates, units or a rate are refused, as the live OMS refuses them."""
        li = self.lines_by_id.get(line_id)
        if li is None or li["orderid"] != order_id:
            raise AdapterError(f"OpenDirect: no line {line_id} on order {order_id}")
        if set(patch) != {"targeting"}:
            raise NotSupported("the OMS changes a booked line by a change request; make this change there")
        li.update(patch)
        self._save()
        return self._live(li)

    async def find_creative(self, account_id: str, asset_id: str) -> dict[str, Any] | None:
        return next(
            (
                c
                for c in self.creatives.values()
                if c["accountid"] == account_id
                and c.get("ext", {}).get("openproposal", {}).get("asset_id") == asset_id
            ),
            None,
        )

    async def create_creative(self, creative: dict[str, Any]) -> dict[str, Any]:
        c = {
            **creative,
            "id": self._id("cr"),
            "creativeapprovals": [{"publisherid": "sandbox", "approvalstatus": "Approved"}],
        }
        self.creatives[c["id"]] = c
        self._save()
        return c

    async def assign(self, account_id: str, creative_id: str, line_id: str) -> dict[str, Any]:
        for a in self.assignments:
            if (a["creativeid"], a["placementid"]) == (creative_id, line_id):
                return a
        a = {"id": self._id("asg"), "creativeid": creative_id, "placementid": line_id, "status": "Active"}
        self.assignments.append(a)
        self._save()
        return a

    async def line_stats(self, order_id: str, line_id: str) -> dict[str, Any]:
        li = self._live(self.lines_by_id[line_id])
        start, end = date.fromisoformat(li["startdate"][:10]), date.fromisoformat(li["enddate"][:10])
        today = self.clock().date()
        if li["bookingstatus"] not in ("InFlight", "Finished") or today < start:
            return {"delivered": 0}
        done = 1.0 if today > end else ((today - start).days + 1) / ((end - start).days + 1)
        return {"delivered": int(li["qty"] * done)}

    def _live(self, li: dict[str, Any]) -> dict[str, Any]:
        """A booked line goes in flight on its start date and finishes after its end date."""
        if li["bookingstatus"] not in ("Booked", "InFlight"):
            return dict(li)
        today = self.clock().date()
        start, end = date.fromisoformat(li["startdate"][:10]), date.fromisoformat(li["enddate"][:10])
        state = "Booked" if today < start else "Finished" if today > end else "InFlight"
        return {**li, "bookingstatus": state}


DEFAULT_PRODUCTS: list[dict[str, Any]] = [
    {
        "id": "au-home-top",
        "name": "Homepage · Top banner",
        "deliverytype": "Guaranteed",
        "ratetype": "CPM",
        "basecpm": 24.0,
        "currency": "USD",
        "ext": {"channel": "display", "capacity": 40_000_000, "formats": ["970x250", "728x90"]},
    },
    {
        "id": "au-article-mrec",
        "name": "Article · Medium rectangle",
        "deliverytype": "Guaranteed",
        "ratetype": "CPM",
        "basecpm": 18.0,
        "currency": "USD",
        "ext": {"channel": "display", "capacity": 90_000_000, "formats": ["300x250"]},
    },
    {
        "id": "au-markets-video",
        "name": "Markets · In-stream video",
        "deliverytype": "Guaranteed",
        "ratetype": "CPM",
        "basecpm": 38.0,
        "currency": "USD",
        "ext": {"channel": "video", "capacity": 12_000_000, "formats": ["16:9"]},
    },
    {
        "id": "au-ctv-news",
        "name": "CTV app · News pods",
        "deliverytype": "Guaranteed",
        "ratetype": "CPM",
        "basecpm": 52.0,
        "currency": "USD",
        "ext": {"channel": "ctv", "capacity": 6_000_000, "formats": ["15s", "30s"]},
    },
    {
        "id": "au-podcast-midroll",
        "name": "Podcast · Mid-roll",
        "deliverytype": "Guaranteed",
        "ratetype": "CPM",
        "basecpm": 28.0,
        "currency": "USD",
        "ext": {"channel": "audio", "capacity": 4_000_000, "formats": ["30s"]},
    },
    {
        "id": "au-city-screens",
        "name": "City screens · Transit loop",
        "deliverytype": "Guaranteed",
        "ratetype": "CPM",
        "basecpm": 18.0,
        "currency": "USD",
        "ext": {"channel": "ooh", "capacity": 2_500_000, "formats": ["9x16-15s"]},
    },
]
