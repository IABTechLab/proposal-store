"""Operative execution adapter: sales orders in Operative.One.

Operative is the publisher's order management system: the sales order is the record of the deal,
and Operative passes it on to the ad servers it manages. A booking becomes:

* an advertiser account for the buyer's advertiser (found or created),
* a sales order for the commitment, its external id the commitment's idempotency key, so a retried
  book finds the first order instead of creating a second,
* one line item per proposal line, on the Operative product named by the line's inventory ref,
  carrying the store-minted deal id,
* then the order moves to Booked (or Reserved, for a hold).

Creative is trafficked in the ad servers Operative feeds, not in Operative, so `traffic` is not
offered.

Calls go through an `OperativeTransport`. Operative's API is available to its customers and partners,
not publicly, so the transport's calls follow Operative.One's sales order and line item workflow and
the live transport maps them onto the publisher's API. `SandboxOperativeTransport` keeps an Operative
in the store's database for development and tests.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Protocol

from ...errors import AdapterError
from ...models import Booking, money
from ..base import (
    BookedRef,
    BookRequest,
    DeliveryStatus,
    ExecutionAdapter,
    InventoryUnit,
    NoOrder,
    Supports,
)
from . import mapping
from .sandbox import SandboxOperativeTransport


class OperativeTransport(Protocol):
    async def list_products(self) -> list[dict[str, Any]]: ...
    async def find_account(self, external_id: str) -> dict[str, Any] | None: ...
    async def create_account(self, account: dict[str, Any]) -> dict[str, Any]: ...
    async def find_order(self, external_id: str) -> dict[str, Any] | None: ...
    async def create_order(self, order: dict[str, Any]) -> dict[str, Any]: ...
    async def create_line_item(self, order_id: str, line: dict[str, Any]) -> dict[str, Any]: ...
    async def line_items(self, order_id: str) -> list[dict[str, Any]]: ...
    async def set_order_status(self, order_id: str, status: str) -> dict[str, Any]: ...
    async def update_order(self, order_id: str, patch: dict[str, Any]) -> dict[str, Any]: ...
    async def update_line_item(
        self, order_id: str, line_id: str, patch: dict[str, Any]
    ) -> dict[str, Any]: ...


class OperativeAdapter(ExecutionAdapter):
    name = "operative"
    supports = Supports(
        cost_methods=frozenset(mapping.COST_TYPE),
        targeting=frozenset(
            {"geo", "device", "daypart", "audiences", "excluded_audiences", "frequency_cap", "deal_segments"}
        ),
        needs_inventory=True,
    )

    @property
    def label(self) -> str:
        sandbox = isinstance(self.transport, SandboxOperativeTransport)
        return "Operative" + (" (sandbox)" if sandbox else "")

    def __init__(self, transport: OperativeTransport, tenant: str = "sandbox") -> None:
        self.transport = transport
        self.tenant = tenant

    async def source(self) -> list[InventoryUnit]:
        return [
            InventoryUnit(
                id=p["id"],
                name=p["name"],
                channel=p.get("media_type", "display"),
                capacity_units=p.get("capacity"),
                formats=p.get("ad_sizes", []),
                attributes={
                    k: p[k] for k in ("product_type", "list_rate", "cost_type", "currency") if k in p
                },
            )
            for p in await self.transport.list_products()
        ]

    async def check(self, request: BookRequest, record: bool = False) -> list[str]:
        problems = self.supports.problems(request, record)
        if record:
            return problems
        products = {p["id"] for p in await self.transport.list_products()}
        return problems + [
            f"{line.line_item_id}: no Operative product for inventory {line.inventory_refs[0]}"
            for line in request.lines
            if line.inventory_refs and line.inventory_refs[0] not in products
        ]

    async def hold(self, request: BookRequest, until: date) -> list[BookedRef]:
        """Reserve the inventory in Operative until `until`."""
        return await self._place(request, "Reserved", until)

    async def book(self, request: BookRequest) -> list[BookedRef]:
        return await self._place(request, "Booked")

    async def record(self, request: BookRequest) -> list[dict[str, str]]:
        """The whole order as a reserved sales order, whichever ad server each line books in."""
        refs = await self._place(request, "Reserved", record=True)
        order = await self.transport.find_order(request.idempotency_key)
        assert order is not None
        return [r for ref in refs for r in ref.external_references] or [
            {"system": "operative", "id": order["id"], "role": "sales_order"}
        ]

    async def close(self, idempotency_key: str, booked: bool) -> None:
        order = await self.transport.find_order(idempotency_key)
        if order is None:
            raise NoOrder("Operative has no sales order for this order")
        await self.transport.set_order_status(order["id"], "Booked" if booked else "Cancelled")

    async def change(self, request: BookRequest) -> None:
        order = await self.transport.find_order(request.idempotency_key)
        if order is None:
            raise NoOrder("Operative has no sales order for this order")
        dates = {"start_date": request.flight_start.isoformat(), "end_date": request.flight_end.isoformat()}
        budget = money(sum(line.amount for line in request.lines))
        await self.transport.update_order(order["id"], {**dates, "total_budget": budget})
        placed = {li["external_id"]: li["id"] for li in await self.transport.line_items(order["id"])}
        for line in request.lines:
            patch = {"unit_cost": line.agreed_rate, "quantity": line.units, "net_cost": line.amount}
            await self.transport.update_line_item(order["id"], placed[line.line_item_id], {**dates, **patch})

    async def cancel(self, request: BookRequest) -> None:
        await self.close(request.idempotency_key, booked=False)

    async def _place(
        self, request: BookRequest, status: str, until: date | None = None, record: bool = False
    ) -> list[BookedRef]:
        existing = await self.transport.find_order(request.idempotency_key)
        if existing:
            return self._refs(existing, await self.transport.line_items(existing["id"]))
        problems = await self.check(request, record)
        if problems:
            raise AdapterError("; ".join(problems))
        products = {p["id"] for p in await self.transport.list_products()}
        advertiser = request.advertiser or request.buyer_name
        account = await self.transport.find_account(f"{request.buyer_id}/{advertiser}")
        if account is None:
            account = await self.transport.create_account(
                {"external_id": f"{request.buyer_id}/{advertiser}", "name": advertiser, "type": "Advertiser"}
            )
        currencies = {line.currency for line in request.lines}
        order = await self.transport.create_order(
            {
                "name": f"OpenProposal {request.proposal_id} · {request.buyer_name}"[:255],
                "external_id": request.idempotency_key,
                "advertiser_id": account["id"],
                "agency": request.buyer_name,
                "start_date": request.flight_start.isoformat(),
                "end_date": request.flight_end.isoformat(),
                "currency": currencies.pop() if len(currencies) == 1 else "USD",
                "total_budget": money(sum(line.amount for line in request.lines)),
                "notes": f"proposal_id={request.proposal_id} correlation_id={request.correlation_id}",
                **({"reservation_expires": until.isoformat()} if until else {}),
            }
        )
        lines = []
        for line in request.lines:
            lines.append(
                await self.transport.create_line_item(
                    order["id"],
                    {
                        "name": line.name[:255],
                        "external_id": line.line_item_id,
                        "product_id": next((r for r in line.inventory_refs[:1] if r in products), None),
                        "start_date": request.flight_start.isoformat(),
                        "end_date": request.flight_end.isoformat(),
                        "cost_type": mapping.COST_TYPE[line.cost_method],
                        "unit_cost": line.agreed_rate,
                        "quantity": line.units,
                        "net_cost": line.amount,
                        "deal_id": line.deal_id,
                        "transaction_type": line.mechanism,
                        "targeting": mapping.targeting(line.targeting),
                    },
                )
            )
        order = await self.transport.set_order_status(order["id"], status)
        return self._refs(order, lines)

    def _refs(self, order: dict[str, Any], lines: list[dict[str, Any]]) -> list[BookedRef]:
        return [
            BookedRef(
                line_item_id=li["external_id"],
                deal_id=li["deal_id"],
                external_references=[
                    {
                        "system": "operative",
                        "namespace": self.tenant,
                        "id": order["id"],
                        "role": "sales_order",
                    },
                    {"system": "operative", "namespace": self.tenant, "id": li["id"], "role": "line_item"},
                ],
            )
            for li in lines
        ]

    async def update_targeting(self, booking: Booking, targeting: dict[str, dict[str, Any]]) -> None:
        order = await self.transport.find_order(booking.idempotency_key)
        if not order:
            raise AdapterError(f"no Operative sales order for booking {booking.booking_id}")
        lines = {li["external_id"]: li for li in await self.transport.line_items(order["id"])}
        for line_item_id, t in targeting.items():
            await self.transport.update_line_item(
                order["id"], lines[line_item_id]["id"], {"targeting": mapping.targeting(t)}
            )

    async def status(self, booking: Booking) -> list[DeliveryStatus]:
        order = await self.transport.find_order(booking.idempotency_key)
        if not order:
            return [DeliveryStatus(line_item_id=bl.line_item_id, state="pending") for bl in booking.lines]
        return [
            DeliveryStatus(
                line_item_id=li["external_id"],
                state=mapping.STATE.get(li.get("status", ""), "pending"),  # type: ignore[arg-type]
                delivered_units=int(li.get("delivered", 0)),
            )
            for li in await self.transport.line_items(order["id"])
        ]
