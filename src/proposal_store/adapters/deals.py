"""What the systems that take deals share: an order's programmatic lines, each sent as one deal.

An adapter for such a system writes a `DealTransport` and lets `DealAdapter` do the rest. It runs after
the order is approved and booked, sends each line once, and keeps what the system called it, so a retry
sends only what is missing.

Some systems make up their own deal id. The buyer has to bid on that one, so it is kept beside the
store's. Some cannot take every term of a line. Those are never dropped in silence: the transport names
them, and the order shows what is left to set there by hand.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol

from ..errors import AdapterError
from .base import (
    BookedRef,
    BookLine,
    BookRequest,
    DealCheck,
    DeliveryStatus,
    ExecutionAdapter,
    InventoryUnit,
    NotSupported,
)
from .http_api import Kept, Unanswered

PROGRAMMATIC = ("programmatic_guaranteed", "preferred_deal", "private_auction")


@dataclass(frozen=True)
class Deal:
    """One proposal line, as a deal."""

    deal_id: str  # the store's, which the proposal carries
    name: str  # ends with the deal id, so it can be found by name
    line_item_id: str
    channel: str
    mechanism: str
    cost_method: str
    price: float
    currency: str
    units: int
    amount: float
    start: date
    end: date
    buyer: str
    advertiser: str
    seats: list[str]
    inventory: list[str] = field(default_factory=list)
    targeting: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Sent:
    id: str  # the system's own id for the deal
    deal_id: str  # the id the buyer bids on there
    by_hand: tuple[str, ...] = ()  # what a person still has to set there


class DealTransport(Protocol):
    async def ping(self) -> None: ...
    def check(self, deal: Deal) -> None:
        """Refuse a deal this system cannot run, before any is sent."""

    async def find(self, deal: Deal) -> Sent | None:
        """The deal, if an earlier try made it and the answer was lost."""

    async def create(self, deal: Deal) -> Sent: ...
    async def finish(self, sent: Sent, deal: Deal) -> None:
        """What comes after creating it, such as sending it on. A retry starts here again."""

    # Optional: `async def look(self, deal_ref) -> tuple[state, problems]`, how the deal stands now.
    async def change(self, deal_ref: str, deal: Deal) -> None: ...
    async def stop(self, deal_ref: str) -> None: ...


class DealAdapter(ExecutionAdapter):
    def __init__(
        self,
        name: str,
        label: str,
        transport: DealTransport,
        kept: Kept,
        mechanisms: tuple[str, ...] = PROGRAMMATIC,
        can_find: bool = True,
    ) -> None:
        self.name = name
        self._label = label
        self.transport = transport
        self.kept = kept
        self.mechanisms = mechanisms
        self.can_find = can_find  # False: a lost answer needs a person to look

    @property
    def label(self) -> str:
        return self._label

    async def source(self) -> list[InventoryUnit]:
        """No inventory; signing in is what this checks."""
        await self.transport.ping()
        return []

    async def book(self, request: BookRequest) -> list[BookedRef]:
        raise NotSupported(f"{self._label} takes deals after the order is booked; it does not book inventory")

    async def status(self, booking: Any) -> list[DeliveryStatus]:
        return []

    async def close(self, idempotency_key: str, booked: bool) -> None:
        """Nothing to finish: a deal is sent only once the order is approved and booked."""

    def _deals(self, request: BookRequest) -> list[Deal]:
        return [to_deal(request, line) for line in request.lines if line.mechanism in self.mechanisms]

    def _check(self, deal: Deal) -> None:
        if deal.cost_method != "CPM":
            raise AdapterError(f"{deal.line_item_id}: a deal is priced CPM, not {deal.cost_method}")
        self.transport.check(deal)

    def takes(self, line: BookLine) -> bool:
        return line.mechanism in self.mechanisms

    async def check(self, request: BookRequest, record: bool = False) -> list[str]:
        problems = []
        for deal in self._deals(request):
            if self.kept.get(deal.deal_id) is None:
                try:
                    self._check(deal)
                except AdapterError as exc:
                    problems.append(exc.message)
        return list(dict.fromkeys(problems))

    async def record(self, request: BookRequest) -> list[dict[str, str]]:
        deals = self._deals(request)
        for deal in deals:  # check every line before sending any
            if self.kept.get(deal.deal_id) is None:
                self._check(deal)
        refs = []
        for deal in deals:
            link = self.kept.get(deal.deal_id)
            if link is None:
                sent = await self.transport.find(deal) or await self._create(deal)
                link = self._keep(deal, sent, done=False)
            if not link["done"]:
                sent = Sent(link["id"], link["deal_id"], tuple(link["by_hand"]))
                await self.transport.finish(sent, deal)
                link = self._keep(deal, sent, done=True)
            refs.append(self._ref(deal, link))
        return refs

    def _keep(self, deal: Deal, sent: Sent, done: bool) -> dict[str, Any]:
        body = {"id": sent.id, "deal_id": sent.deal_id, "by_hand": list(sent.by_hand), "done": done}
        return self.kept.put(deal.deal_id, body)

    async def _create(self, deal: Deal) -> Sent:
        try:
            return await self.transport.create(deal)
        except Unanswered as exc:
            if self.can_find:
                raise
            raise AdapterError(
                f"{exc.message}. The deal may have been made: look in {self._label} for “{deal.name}” and "
                "remove it there before you retry"
            ) from exc

    def _ref(self, deal: Deal, link: dict[str, Any]) -> dict[str, str]:
        ref = {
            "system": self.name,
            "id": link["id"],
            "role": "deal",
            "line_item_id": deal.line_item_id,
            "deal_id": link["deal_id"],
        }
        if link["by_hand"]:
            ref["by_hand"] = ", ".join(link["by_hand"])
        return ref

    async def check_deals(self, request: BookRequest) -> list[DealCheck]:
        look = getattr(self.transport, "look", None)
        if look is None:
            raise NotSupported(f"{self._label} cannot say how a deal stands")
        out = []
        for deal in self._deals(request):
            link = self.kept.get(deal.deal_id)
            state, problems = await look(link["id"]) if link else ("missing", ["it was never sent"])
            ref = link["deal_id"] if link else deal.deal_id
            out.append(DealCheck(line_item_id=deal.line_item_id, deal_id=ref, state=state, problems=problems))
        return out

    async def change(self, request: BookRequest) -> None:
        deals = self._deals(request)
        for deal in deals:
            self._check(deal)
        for deal in deals:
            link = self.kept.get(deal.deal_id)
            if link:
                await self.transport.change(link["id"], deal)

    async def cancel(self, request: BookRequest) -> None:
        for deal in self._deals(request):
            link = self.kept.get(deal.deal_id)
            if link:
                await self.transport.stop(link["id"])


def to_deal(request: BookRequest, line: BookLine) -> Deal:
    tail = f" · {line.deal_id}"
    return Deal(
        deal_id=line.deal_id,
        name=f"{line.name} · {request.buyer_name}"[: 200 - len(tail)] + tail,
        line_item_id=line.line_item_id,
        channel=line.channel,
        mechanism=line.mechanism,
        cost_method=line.cost_method,
        price=line.agreed_rate,
        currency=line.currency,
        units=line.units,
        amount=line.amount,
        start=request.flight_start,
        end=request.flight_end,
        buyer=request.buyer_name,
        advertiser=request.advertiser or request.buyer_name,
        seats=request.buyer_seats,
        inventory=line.inventory_refs,
        targeting=line.targeting,
    )


def targeting_by_hand(deal: Deal, taken: tuple[str, ...] = ()) -> tuple[str, ...]:
    """The line's targeting this system is not given, in words."""
    names = {
        "geo": "places",
        "excluded_geo": "excluded places",
        "device": "devices",
        "daypart": "dayparts",
        "audiences": "audiences",
        "excluded_audiences": "excluded audiences",
        "frequency_cap": "frequency cap",
        "deal_segments": "audience segments",
    }
    left = []
    for key, value in deal.targeting.items():
        if value in (None, [], {}, "") or key in taken:
            continue
        plain = isinstance(value, list) and all(isinstance(v, str) for v in value)
        left.append(names.get(key, key.replace("_", " ")) + (f" ({', '.join(value)})" if plain else ""))
    return tuple(left)


class SandboxDeals:
    """A stand-in for any system that takes deals, kept in the store's database. `prefix`: the start of
    the deal ids it makes up; without one it takes the store's."""

    def __init__(self, storage: Any, name: str, state_key: str, prefix: str = "") -> None:
        self.storage = storage
        self.state_ref = (f"sandbox_{name}", state_key)
        self.prefix = prefix

    @property
    def deals(self) -> dict[str, dict[str, Any]]:
        return self.storage.get(*self.state_ref) or {}

    def _put(self, ref: str, body: dict[str, Any]) -> None:
        self.storage.put(*self.state_ref, {**self.deals, ref: body})

    async def ping(self) -> None:
        return None

    def check(self, deal: Deal) -> None:
        return None

    async def find(self, deal: Deal) -> Sent | None:
        return None

    async def create(self, deal: Deal) -> Sent:
        ref = str(700_001 + len(self.deals))
        sent = Sent(ref, f"{self.prefix}{ref}" if self.prefix else deal.deal_id)
        self._put(ref, {**self._terms(deal), "deal_id": sent.deal_id, "status": "active"})
        return sent

    async def finish(self, sent: Sent, deal: Deal) -> None:
        return None

    async def change(self, deal_ref: str, deal: Deal) -> None:
        self._put(deal_ref, {**self.deals[deal_ref], **self._terms(deal)})

    async def stop(self, deal_ref: str) -> None:
        self._put(deal_ref, {**self.deals[deal_ref], "status": "stopped"})

    @staticmethod
    def _terms(deal: Deal) -> dict[str, Any]:
        return {
            "name": deal.name,
            "price": deal.price,
            "units": deal.units,
            "start": deal.start.isoformat(),
            "end": deal.end.isoformat(),
        }
