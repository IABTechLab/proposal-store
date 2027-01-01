"""IAB Deals API demand adapter (demand route for SSPs).

`publish` sends the proposal's wire form to the SSP; `deal_booked` syncs each
booked deal id as a Deals API deal so the buyer's DSP can target it.

Route config: `base_url` and `token`. With no `base_url` the adapter runs in
sandbox mode and keeps what it would have sent in `outbox`.
"""

from __future__ import annotations

from typing import Any

import httpx

from ..core.supply import schain
from ..core.wire import DEALS
from ..errors import AdapterError
from ..models import Booking, Proposal, Route, new_id
from .base import DemandAdapter, Marketplace

AUCTION_TYPE = {"programmatic_guaranteed": 3, "preferred_deal": 3, "private_auction": 1}


class DealsApiAdapter(DemandAdapter):
    name = "deals_api"
    # None of these takes an OpenProposal yet, so each connects to the sandbox until it has an address.
    marketplaces = (
        Marketplace("pubmatic", "PubMatic", domain="pubmatic.com"),
        Marketplace("magnite", "Magnite", domain="rubiconproject.com"),
        Marketplace("index_exchange", "Index Exchange", domain="indexexchange.com"),
    )

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None, timeout: float = 10.0) -> None:
        self._transport = transport
        self._timeout = timeout
        self.outbox: list[dict[str, Any]] = []

    async def publish(self, route: Route, proposal: dict[str, Any]) -> str:
        body = await self._send(route, "POST", "/openproposal/v1/proposals", proposal)
        return str(body.get("id") or body.get("proposal_id") or proposal["proposal_id"])

    async def withdraw(self, route: Route, route_ref: str) -> None:
        await self._send(route, "DELETE", f"/openproposal/v1/proposals/{route_ref}", None)

    async def deal_booked(self, route: Route, proposal: Proposal, booking: Booking) -> None:
        for line in booking.lines:
            item = proposal.line(line.line_item_id)
            if item.channel == "service":  # not a deal
                continue
            mechanism = (line.selections.get("transaction_mechanism") or ["programmatic_guaranteed"])[0]
            chain = schain(route.nodes, item, line.selections.get("properties"))
            await self._send(
                route,
                "POST",
                "/deals",
                {
                    "id": line.deal_id,
                    "name": f"{proposal.name} · {item.name}",
                    "origin": proposal.seller.domain or proposal.seller.registry_id,
                    "seller": proposal.seller.legal_name,
                    "currency": item.price(line.pricing_id or line.cost_method).currency,
                    "price": line.agreed_rate,
                    "at": AUCTION_TYPE.get(mechanism, 3),
                    "guar": 1 if mechanism == "programmatic_guaranteed" else 0,
                    "units": line.units,
                    "start": booking.commitment.flight_start.isoformat(),
                    "end": booking.commitment.flight_end.isoformat(),
                    "ext": {
                        # OpenRTB source.schain: what bid requests for this deal have to agree with (§4.1.4)
                        **({"schain": chain} if chain and mechanism in DEALS else {}),
                        "segments": [a["ref"] for a in line.activations if a.get("route") == "bidstream"],
                        "openproposal": {
                            "proposal_id": proposal.proposal_id,
                            "correlation_id": booking.correlation_id,
                        },
                    },
                },
            )

    async def _send(
        self, route: Route, method: str, path: str, body: dict[str, Any] | None
    ) -> dict[str, Any]:
        base_url = route.config.get("base_url")
        if not base_url:
            self.outbox.append({"route_id": route.route_id, "method": method, "path": path, "body": body})
            return {"id": new_id("sbx")} if method == "POST" else {}
        headers = {"content-type": "application/json"}
        if route.config.get("token"):
            headers["authorization"] = f"Bearer {route.config['token']}"
        async with httpx.AsyncClient(
            base_url=base_url, transport=self._transport, timeout=self._timeout
        ) as client:
            try:
                resp = await client.request(method, path, json=body, headers=headers)
            except httpx.HTTPError as exc:
                raise AdapterError(f"{route.route_id}: {exc}") from exc
        if resp.status_code >= 400:
            raise AdapterError(f"{route.route_id} answered {resp.status_code}", body=resp.text[:500])
        return resp.json() if resp.content else {}
