"""Salesforce adapter: every order the store takes, as an opportunity in the publisher's CRM.

It books no inventory. `record` finds or creates the advertiser's account and one opportunity for
the order; `close` marks it won when the order is booked, or lost when it is rejected.

An account is matched by the client's domain (its Website), then by its legal name. How the order came in
is the opportunity's Lead Source, "Direct" or the marketplace's name, so the publisher can report on
channel conflict next to its salespeople's deals.

The opportunity's name ends in a short hash of the order's idempotency key (`[op:...]`), so a retry
finds the first one and the org needs no custom fields.
"""

from __future__ import annotations

import hashlib
from typing import Any, Protocol

from ...errors import AdapterError
from ..base import BookedRef, BookRequest, DeliveryStatus, ExecutionAdapter, InventoryUnit, NotSupported

OPEN, WON, LOST = "Negotiation/Review", "Closed Won", "Closed Lost"  # Salesforce's own stage names


class SalesforceTransport(Protocol):
    async def ping(self) -> None: ...
    async def find_account(self, name: str, domain: str | None) -> dict[str, Any] | None: ...
    async def find_tagged(self, tag: str) -> dict[str, Any] | None: ...
    async def create(self, kind: str, fields: dict[str, Any]) -> str: ...
    async def update(self, kind: str, record_id: str, fields: dict[str, Any]) -> None: ...


def tag(idempotency_key: str) -> str:
    return f"[op:{hashlib.sha256(idempotency_key.encode()).hexdigest()[:12]}]"


class SalesforceAdapter(ExecutionAdapter):
    name = "salesforce"

    def __init__(self, transport: SalesforceTransport) -> None:
        self.transport = transport

    @property
    def label(self) -> str:
        return "Salesforce"

    async def source(self) -> list[InventoryUnit]:
        """No inventory; signing in is what this checks."""
        await self.transport.ping()
        return []

    async def book(self, request: BookRequest) -> list[BookedRef]:
        raise NotSupported("Salesforce keeps a record of orders; it does not book inventory")

    async def status(self, booking: Any) -> list[DeliveryStatus]:
        return []

    async def record(self, request: BookRequest) -> list[dict[str, str]]:
        mark = tag(request.idempotency_key)
        found = await self.transport.find_tagged(mark)
        if found is None:
            name, domain = _account(request)
            account = await self.transport.find_account(name, domain)
            if account is None:
                website = {"Website": f"https://{domain}"} if domain else {}
                account_id = await self.transport.create("Account", {"Name": name, **website})
            else:
                account_id = account["Id"]
            seen_as = request.route_name or request.buyer_name
            title = f"{request.template_name or request.proposal_id} · {seen_as}"
            opportunity_id = await self._open(
                {
                    "Name": f"{title[: 119 - len(mark)]} {mark}",  # 120 is Salesforce's limit
                    "AccountId": account_id,
                    "StageName": OPEN,
                    "CloseDate": request.flight_start.isoformat(),
                    "LeadSource": _channel(request),
                    **_terms(request),
                },
            )
        else:
            account_id, opportunity_id = found["AccountId"], found["Id"]
        return [
            {"system": "salesforce", "id": opportunity_id, "role": "opportunity"},
            {"system": "salesforce", "id": account_id, "role": "account"},
        ]

    async def _open(self, fields: dict[str, Any]) -> str:
        """An org can limit Lead Source to its own list. The order is still recorded there without it:
        the description says how it came in too."""
        try:
            return await self.transport.create("Opportunity", fields)
        except AdapterError as exc:
            if not any(word in exc.message.lower() for word in ("restricted picklist", "leadsource")):
                raise
        rest = {k: v for k, v in fields.items() if k != "LeadSource"}
        return await self.transport.create("Opportunity", rest)

    async def close(self, idempotency_key: str, booked: bool) -> None:
        found = await self.transport.find_tagged(tag(idempotency_key))
        if found is None:
            raise AdapterError("Salesforce has no opportunity for this order")
        await self.transport.update("Opportunity", found["Id"], {"StageName": WON if booked else LOST})

    async def change(self, request: BookRequest) -> None:
        found = await self.transport.find_tagged(tag(request.idempotency_key))
        if found is None:
            raise AdapterError("Salesforce has no opportunity for this order")
        await self.transport.update("Opportunity", found["Id"], _terms(request))

    async def cancel(self, request: BookRequest) -> None:
        """Closed as lost, with what was still owed as its amount."""
        await self.change(request)
        await self.close(request.idempotency_key, booked=False)


def _channel(request: BookRequest) -> str:
    return (request.route_name or "Direct")[:255]


def _account(request: BookRequest) -> tuple[str, str | None]:
    """The company the order is for: the client, else the buyer. A marketplace that names neither is
    the account itself."""
    if request.client_name or request.advertiser:
        return (request.client_name or request.advertiser or "")[:255], request.client_domain
    return (request.route_name or request.buyer_name)[:255], request.buyer_domain


def _buyer(request: BookRequest) -> str:
    """A marketplace names no buyer, unless the buyer opened the listing in the store itself."""
    named = not request.route_name or request.buyer_domain
    return request.buyer_name if named else "not named by the marketplace"


def _terms(request: BookRequest) -> dict[str, Any]:
    total = request.total if request.total is not None else sum(line.amount for line in request.lines)
    return {"Amount": total, "Description": _description(request)}


def _description(request: BookRequest) -> str:
    client = request.client_name or request.advertiser
    if client and request.client_domain:
        client = f"{client} ({request.client_domain})"
    lines = [
        f"{line.name}: {line.units:,} units, {line.amount:,.2f} {line.currency}, deal {line.deal_id}"
        for line in request.lines
    ]
    return "\n".join(
        [
            f"OpenProposal {request.proposal_id}",
            f"Sold through: {_channel(request)}",
            f"Buyer: {_buyer(request)}",
            *([f"Client: {client}"] if client else []),
            f"Flight: {request.flight_start} to {request.flight_end}",
            *lines,
        ]
    )[:32_000]
