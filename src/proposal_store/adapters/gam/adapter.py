"""Google Ad Manager execution adapter, deal-ID path.

Booking creates one order per commitment, one line item per proposal line and
a programmatic deal carrying the store-minted deal id. The order's external id
is the commitment's idempotency key, so a retried book finds the first order
instead of creating a second, and adds only the line items it is missing.

Network calls go through a `GamTransport`. `SandboxGamTransport` keeps
everything in the store's database for development and tests; `LiveGamTransport`
(live.py) makes the same calls against a real GAM network.
"""

from __future__ import annotations

from datetime import date
from typing import Any, Protocol

from ...errors import AdapterError
from ...models import Booking
from ..base import (
    AudienceSegment,
    BookedRef,
    BookRequest,
    DailyDelivery,
    DeliveryStatus,
    ExecutionAdapter,
    InventoryUnit,
    NoOrder,
    NotYet,
    Supports,
)
from . import mapping
from .sandbox import SandboxGamTransport


class GamTransport(Protocol):
    async def list_ad_units(self) -> list[dict[str, Any]]: ...
    async def list_audience_segments(self) -> list[dict[str, Any]]: ...
    async def find_order(self, external_id: str) -> dict[str, Any] | None: ...
    async def create_order(self, order: dict[str, Any]) -> dict[str, Any]: ...
    async def approve_order(self, order_id: str) -> None: ...
    async def cancel_order(self, order_id: str) -> None: ...
    async def create_line_item(self, line_item: dict[str, Any]) -> dict[str, Any]: ...
    async def create_deal(self, deal: dict[str, Any]) -> dict[str, Any]: ...
    async def line_items_for_order(self, order_id: str) -> list[dict[str, Any]]: ...
    async def create_creative(self, creative: dict[str, Any]) -> dict[str, Any]: ...
    async def associate(self, line_item_id: str, creative_id: str) -> None: ...
    async def update_line_item(self, line_item_id: str, patch: dict[str, Any]) -> dict[str, Any]: ...
    async def report(self, order_ids: list[str], start: date, end: date) -> list[dict[str, Any]]: ...


LIMITS = Supports(
    cost_methods=frozenset({"CPM", "CPC"}),
    targeting=frozenset(
        {"geo", "excluded_geo", "device", "audiences", "excluded_audiences", "frequency_cap"}
    ),
    regions=False,
    needs_inventory=True,
)


class GamAdapter(ExecutionAdapter):
    name = "gam"

    @property
    def label(self) -> str:
        sandbox = isinstance(self.transport, SandboxGamTransport)
        return "Google Ad Manager" + (" (sandbox)" if sandbox else "")

    def __init__(
        self,
        transport: GamTransport,
        network_code: str = "sandbox",
        approve: bool = False,
        limits: bool | None = None,
    ) -> None:
        self.transport = transport
        # The bare sandbox stands in for whatever a store has when nothing is connected, so it takes
        # anything. A connected network, sandbox or live, refuses what Google would.
        self.limits = not isinstance(transport, SandboxGamTransport) if limits is None else limits
        self.approve = approve  # approve each order once its lines are in, so it can deliver
        self.network_code = network_code

    async def source(self) -> list[InventoryUnit]:
        return [
            InventoryUnit(
                id=u["id"],
                name=u["name"],
                channel=u.get("channel", "display"),
                capacity_units=u.get("capacity"),
                formats=u.get("sizes", []),
                attributes={
                    k: v for k, v in u.items() if k not in {"id", "name", "channel", "capacity", "sizes"}
                },
            )
            for u in await self.transport.list_ad_units()
        ]

    @property
    def supports(self) -> Supports:
        return LIMITS if self.limits else Supports()

    async def check(self, request: BookRequest, record: bool = False) -> list[str]:
        if not self.limits:
            return []
        units = {str(u["id"]) for u in await self.transport.list_ad_units()}
        named = [
            (line.line_item_id, str(ref))
            for line in request.lines
            for key in ("audiences", "excluded_audiences")
            for ref in line.targeting.get(key) or []
        ]
        wrong = [f"{at}: {ref} is not a Google audience" for at, ref in named if not ref.isdecimal()]
        return (
            self.supports.problems(request)
            + wrong
            + [
                f"{line.line_item_id}: no active ad unit {', '.join(missing)}"
                for line in request.lines
                if (missing := [ref for ref in line.inventory_refs if ref not in units])
            ]
        )

    async def book(self, request: BookRequest) -> list[BookedRef]:
        order = await self.transport.find_order(request.idempotency_key)
        done: dict[str, dict[str, Any]] = {}
        if order:  # a retry: keep what the first try created, add what it did not get to
            done = {li["externalId"]: li for li in await self.transport.line_items_for_order(order["id"])}
        else:
            order = await self.transport.create_order(
                {
                    "name": mapping.order_name(request),
                    "externalOrderId": request.idempotency_key,
                    "advertiser": request.advertiser or request.buyer_name,
                    "notes": f"correlation_id={request.correlation_id}",
                }
            )
        created = []
        for line in request.lines:
            if line.line_item_id in done:
                created.append(
                    {
                        **done[line.line_item_id],
                        "dealId": done[line.line_item_id].get("dealId") or line.deal_id,
                    }
                )
                continue
            li = await self.transport.create_line_item(
                {
                    "orderId": order["id"],
                    "name": line.name,
                    "externalId": line.line_item_id,
                    "lineItemType": mapping.LINE_ITEM_TYPE.get(line.mechanism, "STANDARD"),
                    "costType": line.cost_method,
                    "costPerUnit": {"currencyCode": line.currency, "amount": line.agreed_rate},
                    "unitsBought": line.units,
                    "startDate": request.flight_start.isoformat(),
                    "endDate": request.flight_end.isoformat(),
                    "dealId": line.deal_id,
                    "targeting": {"adUnitIds": line.inventory_refs, **mapping.targeting(line.targeting)},
                }
            )
            await self.transport.create_deal(
                {"externalDealId": line.deal_id, "lineItemId": li["id"], "orderId": order["id"]}
            )
            created.append({**li, "dealId": line.deal_id})
        waiting = ""
        try:
            await self._approve(order)
        except NotYet as exc:  # the order is in, so it is booked; the store approves it later
            waiting = exc.message
        return self._refs(order, created, waiting)

    async def _approve(self, order: dict[str, Any]) -> None:
        if self.approve and order.get("status") != "APPROVED":
            await self.transport.approve_order(order["id"])

    async def finish(self, idempotency_key: str) -> None:
        order = await self.transport.find_order(idempotency_key)
        if not order:
            raise NoOrder("no GAM order for this order")
        await self._approve(order)

    async def audiences(self) -> list[AudienceSegment]:
        return [AudienceSegment(**s) for s in await self.transport.list_audience_segments()]

    def _refs(
        self, order: dict[str, Any], line_items: list[dict[str, Any]], waiting: str = ""
    ) -> list[BookedRef]:
        return [
            BookedRef(
                line_item_id=li["externalId"],
                deal_id=li["dealId"],
                external_references=[
                    {"system": "gam", "namespace": self.network_code, "id": order["id"], "role": "order"},
                    {"system": "gam", "namespace": self.network_code, "id": li["id"], "role": "line_item"},
                ],
                waiting_for=waiting,
            )
            for li in line_items
        ]

    async def traffic(self, booking: Booking, creatives: list[dict[str, Any]]) -> dict[str, str]:
        """One GAM creative per asset, associated with its line item (a LICA). Retries reuse it."""
        order = await self.transport.find_order(booking.idempotency_key)
        if not order:
            raise AdapterError(f"no GAM order for booking {booking.booking_id}")
        gam_lines = {
            li["externalId"]: li["id"] for li in await self.transport.line_items_for_order(order["id"])
        }
        refs: dict[str, str] = {}
        for c in creatives:
            creative = await self.transport.create_creative(
                {
                    "externalId": c["asset_id"],
                    "name": f"{booking.proposal_id} · {c['asset_id']}",
                    "advertiser": order["advertiser"],
                    "size": c["format_ref"].split("/")[-1],
                    "snippet": c["url_or_tag"],
                }
            )
            await self.transport.associate(gam_lines[c["line_item_id"]], creative["id"])
            refs[c["asset_id"]] = creative["id"]
        return refs

    async def update_targeting(self, booking: Booking, targeting: dict[str, dict[str, Any]]) -> None:
        order = await self.transport.find_order(booking.idempotency_key)
        if not order:
            raise AdapterError(f"no GAM order for booking {booking.booking_id}")
        gam_lines = {li["externalId"]: li for li in await self.transport.line_items_for_order(order["id"])}
        for line_item_id, t in targeting.items():
            li = gam_lines[line_item_id]
            await self.transport.update_line_item(
                li["id"], {"targeting": {"adUnitIds": li["targeting"]["adUnitIds"], **mapping.targeting(t)}}
            )

    async def change(self, request: BookRequest) -> None:
        """Dates, units and rate on each line item. The rest of the line item stays as GAM has it."""
        order = await self.transport.find_order(request.idempotency_key)
        if not order:
            raise NoOrder("no GAM order for this order")
        gam_lines = {li["externalId"]: li for li in await self.transport.line_items_for_order(order["id"])}
        for line in request.lines:
            li = gam_lines[line.line_item_id]
            await self.transport.update_line_item(
                li["id"],
                {
                    "costPerUnit": {"currencyCode": line.currency, "amount": line.agreed_rate},
                    "unitsBought": line.units,
                    "startDate": request.flight_start.isoformat(),
                    "endDate": request.flight_end.isoformat(),
                },
            )
        await self._approve(order)

    async def cancel(self, request: BookRequest) -> None:
        order = await self.transport.find_order(request.idempotency_key)
        if not order:
            raise NoOrder("no GAM order for this order")
        await self.transport.cancel_order(order["id"])

    async def status(self, booking: Booking) -> list[DeliveryStatus]:
        order = await self.transport.find_order(booking.idempotency_key)
        if not order:
            return [DeliveryStatus(line_item_id=bl.line_item_id, state="pending") for bl in booking.lines]
        return [
            DeliveryStatus(
                line_item_id=li["externalId"],
                state=li.get("status", "ready"),
                delivered_units=li.get("delivered", 0),
            )
            for li in await self.transport.line_items_for_order(order["id"])
        ]

    async def report(self, bookings: list[Booking], start: date, end: date) -> dict[str, list[DailyDelivery]]:
        """GAM's delivery report for these bookings' orders, in one report for all of them:
        impressions, clicks and revenue per line item per day."""
        order_ids: list[str] = []
        lines: dict[str, tuple[str, str]] = {}  # GAM line item id -> (booking_id, line_item_id)
        for b in bookings:
            order = await self.transport.find_order(b.idempotency_key)
            if order:
                order_ids.append(str(order["id"]))
                for li in await self.transport.line_items_for_order(order["id"]):
                    lines[str(li["id"])] = (b.booking_id, li["externalId"])
        out: dict[str, list[DailyDelivery]] = {b.booking_id: [] for b in bookings}
        if not order_ids:
            return out
        for row in await self.transport.report(order_ids, start, end):
            hit = lines.get(str(row["line_item_id"]))
            if hit:
                out[hit[0]].append(
                    DailyDelivery(
                        line_item_id=hit[1],
                        date=row["date"],
                        impressions=row["impressions"],
                        clicks=row["clicks"],
                        revenue=row["revenue"],
                    )
                )
        return out
