"""OpenDirect order management (OMS) execution adapter:
proposals follow the publisher's existing order workflow.

It speaks IAB Tech Lab OpenDirect 2.1. A booking becomes:

* an Account for the buyer and advertiser (found or created),
* an Order for the commitment: dates, budget and currency,
* one Line per proposal line, on the OMS Product named by the line's inventory ref, with the
  store-minted deal id as the line's PMP deal, then booked (`book`), or reserved for a hold;
* for creative, a Creative per asset and an Assignment to its line.

OpenDirect has no external order id, so the adapter keeps the commitment's idempotency key, the
proposal id and the deal ids in each object's `ext.openproposal`. A retried book finds the first
order there instead of creating a second, and adds any line the first try did not reach.

Calls go through an `OpenDirectTransport`. `LiveOpenDirectTransport` calls the publisher's OpenDirect
API; `SandboxOpenDirectTransport` keeps an OMS in the store's database for development and tests.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Protocol

from ...errors import AdapterError
from ...models import Booking, money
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
from .sandbox import SandboxOpenDirectTransport


class OpenDirectTransport(Protocol):
    async def list_products(self) -> list[dict[str, Any]]: ...
    async def find_account(self, buyerid: str, advertiserid: str) -> dict[str, Any] | None: ...
    async def create_account(self, account: dict[str, Any]) -> dict[str, Any]: ...
    async def find_order(self, idempotency_key: str) -> dict[str, Any] | None: ...
    async def create_order(self, order: dict[str, Any]) -> dict[str, Any]: ...
    async def create_line(self, order_id: str, line: dict[str, Any]) -> dict[str, Any]: ...
    async def lines(self, order_id: str) -> list[dict[str, Any]]: ...
    async def line_action(self, order_id: str, line_id: str, action: str) -> dict[str, Any]: ...
    async def update_line(self, order_id: str, line_id: str, patch: dict[str, Any]) -> dict[str, Any]: ...
    async def find_creative(self, account_id: str, asset_id: str) -> dict[str, Any] | None: ...
    async def create_creative(self, creative: dict[str, Any]) -> dict[str, Any]: ...
    async def assign(self, account_id: str, creative_id: str, line_id: str) -> dict[str, Any]: ...
    async def line_stats(self, order_id: str, line_id: str) -> dict[str, Any]: ...


class OpenDirectAdapter(ExecutionAdapter):
    name = "opendirect"
    supports = Supports(
        cost_methods=frozenset(mapping.RATE_TYPE),
        targeting=frozenset(
            {"geo", "device", "daypart", "audiences", "excluded_audiences", "frequency_cap", "deal_segments"}
        ),
        needs_inventory=True,
    )

    @property
    def label(self) -> str:
        sandbox = isinstance(self.transport, SandboxOpenDirectTransport)
        return "OpenDirect OMS" + (" (sandbox)" if sandbox else "")

    def __init__(self, transport: OpenDirectTransport, publisher_id: str = "sandbox") -> None:
        self.transport = transport
        self.publisher_id = publisher_id

    async def source(self) -> list[InventoryUnit]:
        return [
            InventoryUnit(
                id=p["id"],
                name=p["name"],
                channel=p.get("ext", {}).get("channel", "display"),
                capacity_units=p.get("ext", {}).get("capacity"),
                formats=p.get("ext", {}).get("formats", []),
                attributes={
                    k: p[k]
                    for k in ("deliverytype", "ratetype", "basecpm", "baseprice", "currency", "url")
                    if k in p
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
            f"{line.line_item_id}: no OMS product for inventory {line.inventory_refs[0]}"
            for line in request.lines
            if line.inventory_refs and line.inventory_refs[0] not in products
        ]

    async def hold(self, request: BookRequest, until: date) -> list[BookedRef]:
        """Reserve the lines in the OMS until `until` (OpenDirect's own reservation)."""
        return await self._place(request, "reserve", until)

    async def book(self, request: BookRequest) -> list[BookedRef]:
        return await self._place(request, "book")

    async def record(self, request: BookRequest) -> list[dict[str, str]]:
        """The whole order with its lines reserved, whichever ad server each line books in."""
        refs = await self._place(request, "reserve", record=True)
        order = await self.transport.find_order(request.idempotency_key)
        assert order is not None
        return [r for ref in refs for r in ref.external_references] or [
            {"system": "opendirect", "namespace": self.publisher_id, "id": order["id"], "role": "order"}
        ]

    async def close(self, idempotency_key: str, booked: bool) -> None:
        order = await self.transport.find_order(idempotency_key)
        if order is None:
            raise NoOrder("the OMS has no order for this booking")
        for line in await self.transport.lines(order["id"]):
            await self.transport.line_action(order["id"], line["id"], "book" if booked else "cancel")

    async def _place(
        self, request: BookRequest, action: str, until: date | None = None, record: bool = False
    ) -> list[BookedRef]:
        order = await self.transport.find_order(request.idempotency_key)
        lines = await self.transport.lines(order["id"]) if order else []
        there = {li["ext"]["openproposal"]["line_item_id"] for li in lines}
        missing = [line for line in request.lines if line.line_item_id not in there]
        problems = await self.check(request.model_copy(update={"lines": missing}), record) if missing else []
        if problems:
            raise AdapterError("; ".join(problems))
        products = {p["id"] for p in await self.transport.list_products()} if missing else set()

        if order is None:
            order = await self._create_order(request)
        lines += [await self._create_line(request, order["id"], line, products, until) for line in missing]
        waiting = {"Draft", "Reserved"} if action == "book" else {"Draft"}
        placed = [
            await self.transport.line_action(order["id"], li["id"], action)
            if li["bookingstatus"] in waiting
            else li
            for li in lines
        ]
        return self._refs(order, placed)

    async def _create_order(self, request: BookRequest) -> dict[str, Any]:
        account = await self._account(request)
        currencies = {line.currency for line in request.lines}
        return await self.transport.create_order(
            {
                "name": f"OpenProposal {request.proposal_id} · {request.buyer_name}"[:100],
                "accountid": account["id"],
                "publisherid": self.publisher_id,
                "brand": (request.advertiser or request.buyer_name)[:25],
                "currency": currencies.pop() if len(currencies) == 1 else "USD",
                "budget": money(sum(line.amount for line in request.lines)),
                "startdate": mapping.at(request.flight_start),
                "enddate": mapping.at(request.flight_end),
                "ext": {
                    "openproposal": {
                        "idempotency_key": request.idempotency_key,
                        "proposal_id": request.proposal_id,
                        "correlation_id": request.correlation_id,
                    }
                },
            }
        )

    async def _create_line(
        self, request: BookRequest, order_id: str, line: BookLine, products: set[str], until: date | None
    ) -> dict[str, Any]:
        reserved = {"reservedexpirydate": f"{until.isoformat()}T23:59:59Z"} if until else {}
        return await self.transport.create_line(
            order_id,
            {
                "name": line.name[:200],
                "productid": next((r for r in line.inventory_refs[:1] if r in products), None),
                "ratetype": mapping.RATE_TYPE[line.cost_method],
                **self._terms(request, line),
                **reserved,
                "pmp": {
                    "private_auction": 0,
                    "deals": [{"id": line.deal_id, "bidfloor": line.agreed_rate}],
                },
                "targeting": mapping.targeting(line.targeting),
                "ext": {
                    "openproposal": {
                        "line_item_id": line.line_item_id,
                        "deal_id": line.deal_id,
                        "currency": line.currency,
                        "mechanism": line.mechanism,
                    }
                },
            },
        )

    @staticmethod
    def _terms(request: BookRequest, line: BookLine) -> dict[str, Any]:
        """What an order change may alter: dates, quantity, rate and cost."""
        return {
            "startdate": mapping.at(request.flight_start),
            "enddate": mapping.at(request.flight_end),
            "rate": line.agreed_rate,
            "qty": line.units,
            "cost": money(line.amount - line.fees),
        }

    async def change(self, request: BookRequest) -> None:
        order, lines = await self._found(request.idempotency_key)
        for line in request.lines:
            await self.transport.update_line(
                order["id"], lines[line.line_item_id]["id"], self._terms(request, line)
            )

    async def cancel(self, request: BookRequest) -> None:
        order, lines = await self._found(request.idempotency_key)
        for li in lines.values():
            await self.transport.line_action(order["id"], li["id"], "cancel")

    async def _account(self, request: BookRequest) -> dict[str, Any]:
        advertiser = request.advertiser or request.buyer_id
        found = await self.transport.find_account(request.buyer_id, advertiser)
        if found:
            return found
        return await self.transport.create_account(
            {"buyerid": request.buyer_id, "advertiserid": advertiser, "name": f"{request.buyer_name}"[:36]}
        )

    def _refs(self, order: dict[str, Any], lines: list[dict[str, Any]]) -> list[BookedRef]:
        return [
            BookedRef(
                line_item_id=li["ext"]["openproposal"]["line_item_id"],
                deal_id=li["ext"]["openproposal"]["deal_id"],
                external_references=[
                    {
                        "system": "opendirect",
                        "namespace": self.publisher_id,
                        "id": order["id"],
                        "role": "order",
                    },
                    {"system": "opendirect", "namespace": self.publisher_id, "id": li["id"], "role": "line"},
                ],
            )
            for li in lines
        ]

    async def _order_lines(self, booking: Booking) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        return await self._found(booking.idempotency_key)

    async def _found(self, idempotency_key: str) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
        order = await self.transport.find_order(idempotency_key)
        if not order:
            raise NoOrder("the OMS has no order for this booking")
        lines = await self.transport.lines(order["id"])
        return order, {li["ext"]["openproposal"]["line_item_id"]: li for li in lines}

    async def traffic(self, booking: Booking, creatives: list[dict[str, Any]]) -> dict[str, str]:
        """One OpenDirect Creative per asset, assigned to its line. Retries reuse it."""
        order, lines = await self._order_lines(booking)
        refs: dict[str, str] = {}
        for c in creatives:
            creative = await self.transport.find_creative(order["accountid"], c["asset_id"])
            if creative is None:
                creative = await self.transport.create_creative(
                    {
                        "accountid": order["accountid"],
                        "name": f"{booking.proposal_id} · {c['asset_id']}"[:255],
                        "creativeasset": {"adm": c["url_or_tag"], "format": c["format_ref"]},
                        "ext": {"openproposal": {"asset_id": c["asset_id"]}},
                    }
                )
            await self.transport.assign(order["accountid"], creative["id"], lines[c["line_item_id"]]["id"])
            refs[c["asset_id"]] = creative["id"]
        return refs

    async def update_targeting(self, booking: Booking, targeting: dict[str, dict[str, Any]]) -> None:
        order, lines = await self._order_lines(booking)
        for line_item_id, t in targeting.items():
            await self.transport.update_line(
                order["id"], lines[line_item_id]["id"], {"targeting": mapping.targeting(t)}
            )

    async def status(self, booking: Booking) -> list[DeliveryStatus]:
        order = await self.transport.find_order(booking.idempotency_key)
        if not order:
            return [DeliveryStatus(line_item_id=bl.line_item_id, state="pending") for bl in booking.lines]
        out = []
        for li in await self.transport.lines(order["id"]):
            stats = await self.transport.line_stats(order["id"], li["id"])
            out.append(
                DeliveryStatus(
                    line_item_id=li["ext"]["openproposal"]["line_item_id"],
                    state=mapping.STATE.get(li.get("bookingstatus", ""), "pending"),  # type: ignore[arg-type]
                    delivered_units=int(stats.get("delivered", 0)),
                )
            )
        return out
