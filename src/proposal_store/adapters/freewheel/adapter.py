"""FreeWheel execution adapter: programmatic deals in Streaming Hub.

FreeWheel's Streaming Hub books programmatic deals directly: no insertion order, campaign or
placement (those are direct-sold concepts there). A booking becomes one FreeWheel deal per proposal
line, keyed by the deal id the store minted, priced at the agreed rate and limited to the line's
inventory packages. The buyer's DSP then bids on that deal id, so creative reaches FreeWheel through
the DSP, not from the store: `traffic` is not offered.

The deal id is the idempotency key here: a retried book finds each deal by its id instead of
creating a second.

Calls go through a `FreeWheelTransport`, whose verbs are those of the IAB Tech Lab seller agent's
`freewheel_adapter.py` (Apache-2.0, by Green Mountain Systems AI Inc.). `LiveFreeWheelTransport` calls
FreeWheel's Programmatic Deal API; `SandboxFreeWheelTransport` keeps a Streaming Hub in the store's
database.
"""

from __future__ import annotations

from contextlib import suppress
from typing import Any, Protocol

from ...errors import AdapterError
from ...models import Booking
from ..base import (
    BookedRef,
    BookLine,
    BookRequest,
    DeliveryStatus,
    ExecutionAdapter,
    InventoryUnit,
    NoOrder,
    Supports,
)
from . import mapping
from .sandbox import SandboxFreeWheelTransport


class FreeWheelTransport(Protocol):
    async def list_inventory(self) -> list[dict[str, Any]]: ...
    async def buyers(self, seat_ids: list[str]) -> list[int]: ...
    async def get_deal(self, deal_id: str) -> dict[str, Any] | None: ...
    async def book_deal(self, deal: dict[str, Any]) -> dict[str, Any]: ...
    async def update_deal(self, deal_id: str, updates: dict[str, Any]) -> dict[str, Any]: ...


class FreeWheelAdapter(ExecutionAdapter):
    name = "freewheel"
    supports = Supports(
        cost_methods=frozenset({"CPM"}),
        mechanisms=frozenset(mapping.DEAL_TYPE),
        # it targets by ids of its own, so the rest belongs in the inventory package
        targeting=frozenset({"frequency_cap", "deal_segments"}),
        needs_inventory=True,
        needs_seat=True,
    )

    @property
    def label(self) -> str:
        sandbox = isinstance(self.transport, SandboxFreeWheelTransport)
        return "FreeWheel" + (" (sandbox)" if sandbox else "")

    def __init__(self, transport: FreeWheelTransport, network_id: str = "sandbox") -> None:
        self.transport = transport
        self.network_id = network_id

    async def source(self) -> list[InventoryUnit]:
        return [
            InventoryUnit(
                id=str(p["id"]),
                name=p["name"],
                channel=p.get("channel", "video"),
                capacity_units=p.get("capacity"),
                formats=p.get("ad_formats", []),
                attributes={k: p[k] for k in ("type", "network_id", "floor_price", "currency") if k in p},
            )
            for p in await self.transport.list_inventory()
        ]

    async def check(self, request: BookRequest, record: bool = False) -> list[str]:
        packages = {str(p["id"]) for p in await self.transport.list_inventory()}
        problems = self.supports.problems(request) + [
            f"{line.line_item_id}: no FreeWheel inventory for {', '.join(missing)}"
            for line in request.lines
            if (missing := [ref for ref in line.inventory_refs if ref not in packages])
        ]
        if request.buyer_seats:
            try:
                await self.transport.buyers(request.buyer_seats)
            except AdapterError as exc:
                problems.append(exc.message)
        for line in request.lines:
            cap = line.targeting.get("frequency_cap")
            if cap and cap.get("period", "day") not in mapping.CAP_PERIODS:
                problems.append(f"{line.line_item_id}: it has no frequency cap per {cap['period']}")
        return problems

    async def book(self, request: BookRequest) -> list[BookedRef]:
        problems = await self.check(request)
        if problems:
            raise AdapterError("; ".join(problems))
        refs = []
        buyers: list[int] | None = None
        for line in request.lines:
            deal = await self.transport.get_deal(line.deal_id)
            if deal is None:
                if buyers is None:
                    buyers = await self.transport.buyers(request.buyer_seats)
                deal = await self.transport.book_deal(
                    {
                        "deal_id": line.deal_id,
                        "name": f"{line.name} · {request.buyer_name}"[: 252 - len(line.deal_id)]
                        + f" · {line.deal_id}",
                        "advertiser_name": request.advertiser or request.buyer_name,
                        "buyer_ids": buyers,
                        **self._terms(request, line),
                        "inventory_ids": list(line.inventory_refs),
                        "targeting": mapping.targeting(line.targeting),
                        "external_id": line.line_item_id,
                    }
                )
            refs.append(self._ref(line.line_item_id, deal))
        return refs

    @staticmethod
    def _terms(request: BookRequest, line: BookLine) -> dict[str, Any]:
        """What an order change may alter: price, impressions and dates."""
        deal_type = mapping.DEAL_TYPE[line.mechanism]
        return {
            "deal_type": deal_type,
            "floor_price" if deal_type == "private_auction" else "fixed_price": line.agreed_rate,
            "currency": line.currency,
            "impressions_goal": line.units,
            "start_time": mapping.at(request.flight_start),
            "end_time": mapping.at(request.flight_end, end=True),
        }

    async def change(self, request: BookRequest) -> None:
        for line in request.lines:
            await self.transport.update_deal(line.deal_id, self._terms(request, line))

    async def cancel(self, request: BookRequest) -> None:
        found = 0
        for line in request.lines:
            with suppress(NoOrder):  # an order that failed part way has only some of its deals
                await self.transport.update_deal(line.deal_id, {"status": "INACTIVE"})
                found += 1
        if not found:
            raise NoOrder("FreeWheel has none of this order's deals")

    def _ref(self, line_item_id: str, deal: dict[str, Any]) -> BookedRef:
        return BookedRef(
            line_item_id=line_item_id,
            deal_id=deal["deal_id"],
            external_references=[
                {"system": "freewheel", "namespace": self.network_id, "id": str(deal["id"]), "role": "deal"}
            ],
        )

    async def update_targeting(self, booking: Booking, targeting: dict[str, dict[str, Any]]) -> None:
        deals = {bl.line_item_id: bl.deal_id for bl in booking.lines}
        for line_item_id, t in targeting.items():
            if await self.transport.get_deal(deals[line_item_id]) is None:
                raise AdapterError(f"no FreeWheel deal {deals[line_item_id]} for {line_item_id}")
            await self.transport.update_deal(deals[line_item_id], {"targeting": mapping.targeting(t)})

    async def status(self, booking: Booking) -> list[DeliveryStatus]:
        out = []
        for bl in booking.lines:
            deal = await self.transport.get_deal(bl.deal_id)
            delivered = int(deal.get("delivered_impressions", 0)) if deal else 0
            out.append(
                DeliveryStatus(
                    line_item_id=bl.line_item_id,
                    state=mapping.state(deal, delivered),
                    delivered_units=delivered,
                )
            )
        return out
