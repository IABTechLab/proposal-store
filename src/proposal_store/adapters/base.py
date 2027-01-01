"""The three adapter interfaces the core talks to.

* ExecutionAdapter: the systems that book and serve (ad servers, OMSs, OOH and
  linear booking). Verbs: source, hold, book, traffic, status.
* DemandAdapter: the routes proposals go out on (SSPs, DSPs, curators, agents).
  Verbs: publish, withdraw, deal_booked.
* AccountAdapter: the publisher's own CRM, OMS or finance record per buyer.

`hold` and `traffic` are optional; the defaults raise NotSupported.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field

from ..errors import AdapterError, Invalid
from ..models import Booking, Buyer, Proposal, Route


class NotSupported(AdapterError):
    status = 501
    code = "not_supported"


# --- execution -------------------------------------------------------------


class InventoryUnit(BaseModel):
    id: str
    name: str
    channel: str
    capacity_units: int | None = None
    formats: list[str] = Field(default_factory=list)
    attributes: dict[str, Any] = Field(default_factory=dict)


class BookLine(BaseModel):
    line_item_id: str
    name: str
    channel: str
    deal_id: str
    mechanism: str
    cost_method: str
    agreed_rate: float
    currency: str
    units: int
    amount: float
    fees: float = 0.0
    selections: dict[str, list[str]] = Field(default_factory=dict)
    targeting: dict[str, Any] = Field(default_factory=dict, description="Resolved geo, device, daypart, cap.")
    inventory_refs: list[str] = Field(default_factory=list)
    connection_id: str | None = Field(default=None, description="The connection the template pins it to.")


class BookRequest(BaseModel):
    """Everything an execution adapter needs. `idempotency_key` must make retries safe."""

    idempotency_key: str
    correlation_id: str
    proposal_id: str
    template_name: str | None = Field(default=None, description="To name the order where people see it.")
    buyer_id: str
    buyer_name: str
    buyer_seats: list[str] = Field(default_factory=list, description="The buyer's DSP seat ids.")
    advertiser: str | None = None
    client_name: str | None = Field(
        default=None, description="The advertiser's legal name; `advertiser` is the store's own id for it."
    )
    client_domain: str | None = Field(
        default=None, description="The advertiser's domain, to find it in the publisher's own systems."
    )
    buyer_domain: str | None = None
    route_name: str | None = Field(
        default=None, description="The marketplace the order came through. None when the buyer came direct."
    )
    flight_start: date
    flight_end: date
    lines: list[BookLine]
    total: float | None = Field(default=None, description="The whole order, service lines included.")


class BookedRef(BaseModel):
    line_item_id: str
    deal_id: str
    external_references: list[dict[str, str]] = Field(default_factory=list)
    connection_id: str | None = None
    booked_in: str | None = None
    waiting_for: str = Field(
        default="", description="Booked, but the system has a last step it is not ready for."
    )


class DeliveryStatus(BaseModel):
    line_item_id: str
    state: Literal["pending", "ready", "delivering", "paused", "completed", "failed"]
    delivered_units: int = 0


class DailyDelivery(BaseModel):
    """One line's delivery on one day, as the ad server reports it."""

    line_item_id: str
    date: date
    impressions: int = 0
    clicks: int = 0
    revenue: float | None = Field(
        default=None, description="What the ad server booked as revenue, if it reports it."
    )


class NotYet(AdapterError):
    """The system cannot do this yet but will later, with nothing for a person to do. The store waits and
    calls `finish`."""


class DealCheck(BaseModel):
    """How a deal stands in the system that has it, and what is wrong with it, in words."""

    line_item_id: str
    deal_id: str
    state: Literal["active", "paused", "waiting", "ended", "missing", "unknown"]
    problems: list[str] = Field(default_factory=list)


class AudienceSegment(BaseModel):
    """An audience the publisher has in the system. `ref`: what a line's targeting names it by there."""

    ref: str
    name: str
    size: int | None = None


class NoOrder(AdapterError):
    """The system has no such order. Raised by `change` and `cancel`."""


@dataclass(frozen=True)
class Supports:
    """What a system can take, so an order it would refuse is stopped before anything is sent. None means
    anything. `targeting` names keys of `BookLine.targeting`."""

    cost_methods: frozenset[str] | None = None
    currencies: frozenset[str] | None = None
    mechanisms: frozenset[str] | None = None
    targeting: frozenset[str] | None = None
    regions: bool = True  # False: it targets whole countries only
    needs_inventory: bool = False  # each line must name inventory in the system
    needs_seat: bool = False  # the buyer must have a DSP seat on its account

    def problems(self, request: BookRequest, record: bool = False) -> list[str]:
        out = []
        if self.needs_seat and request.lines and not request.buyer_seats:
            out.append("the buyer has no DSP seat on its account")
        for line in request.lines:
            where = line.line_item_id
            for what, value, taken in (
                ("priced", line.cost_method.replace("_", " "), self._words(self.cost_methods)),
                ("in", line.currency, self.currencies),
                ("bought as", line.mechanism.replace("_", " "), self._words(self.mechanisms)),
            ):
                if taken is not None and value not in taken:
                    out.append(f"{where}: it is {what} {value}; it takes only {', '.join(sorted(taken))}")
            asked = {k for k, v in line.targeting.items() if v not in (None, [], {}, "")}
            if self.targeting is not None and asked - self.targeting:
                names = ", ".join(sorted(TARGETING.get(k, k) for k in asked - self.targeting))
                out.append(f"{where}: {names} cannot be targeted")
            places = [*(line.targeting.get("geo") or []), *(line.targeting.get("excluded_geo") or [])]
            regions = [p for p in places if len(str(p)) != 2]
            if not self.regions and regions:
                out.append(
                    f"{where}: only whole countries can be targeted, not {', '.join(map(str, regions))}"
                )
            if self.needs_inventory and not record and not line.inventory_refs:
                out.append(f"{where}: not linked to any inventory there")
        return out

    @staticmethod
    def _words(values: frozenset[str] | None) -> frozenset[str] | None:
        return None if values is None else frozenset(v.replace("_", " ") for v in values)


TARGETING = {
    "geo": "places",
    "excluded_geo": "excluded places",
    "device": "devices",
    "daypart": "dayparts",
    "audiences": "audiences",
    "excluded_audiences": "excluded audiences",
    "frequency_cap": "a frequency cap",
    "deal_segments": "audience segments",
}


class ExecutionAdapter(ABC):
    name: str = "execution"

    @property
    def supports(self) -> Supports:
        """What this system can take. The store checks a whole order against every system in the workflow
        before it sends any of it."""
        return Supports()

    def takes(self, line: BookLine) -> bool:
        """Whether a system given orders after booking (an SSP, a file) would send this line."""
        return True

    async def check(self, request: BookRequest, record: bool = False) -> list[str]:
        """Why this system would refuse `request`, in words; empty when it would not. Must change nothing
        there. `record`: it is given the order, and books none of its lines. The default compares the
        request with `supports`."""
        return self.supports.problems(request, record)

    @property
    def label(self) -> str:
        """What the system is called where people read it, e.g. "Google Ad Manager". The console and
        buyers see it; `PROPOSAL_STORE_EXECUTION_LABEL` overrides it."""
        return self.name

    @abstractmethod
    async def source(self) -> list[InventoryUnit]:
        """Inventory a template can be built from."""

    async def hold(self, request: BookRequest, until: date) -> list[BookedRef]:
        raise NotSupported(f"{self.name} does not support holds")

    @abstractmethod
    async def book(self, request: BookRequest) -> list[BookedRef]:
        """Place the booking. Same idempotency_key must return the same refs, not a second order."""

    async def record(self, request: BookRequest) -> list[dict[str, str]]:
        """Keep a copy of the whole order, as a CRM or OMS does, without booking inventory. Returns its
        references there. Same idempotency_key must return the same record."""
        raise NotSupported(f"{self.name} does not keep a record of orders")

    async def close(self, idempotency_key: str, booked: bool) -> None:
        """Finish a recorded order: it was booked, or it was rejected."""
        raise NotSupported(f"{self.name} does not keep a record of orders")

    async def change(self, request: BookRequest) -> None:
        """Make the order placed under this idempotency_key match `request`: its dates, units, rates and
        amounts. It carries every line, changed or not, so repeating it does no harm."""
        raise NotSupported(f"{self.name} cannot change an order")

    async def cancel(self, request: BookRequest) -> None:
        """Stop the order placed under this idempotency_key and release what has not delivered.
        Cancelling it again does no harm."""
        raise NotSupported(f"{self.name} cannot cancel an order")

    async def finish(self, idempotency_key: str) -> None:
        """Do what `book` or `change` left waiting (`BookedRef.waiting_for`, `NotYet`). Raises NotYet while
        the system is still not ready."""
        raise NotSupported(f"{self.name} leaves nothing to finish")

    async def check_deals(self, request: BookRequest) -> list[DealCheck]:
        """How each of these lines' deals stands in this system now."""
        raise NotSupported(f"{self.name} cannot say how a deal stands")

    async def audiences(self) -> list[AudienceSegment]:
        """The publisher's own audiences this system can target."""
        raise NotSupported(f"{self.name} has no audiences to read")

    async def traffic(self, booking: Booking, creatives: list[dict[str, Any]]) -> dict[str, str]:
        """Attach approved creative to the booked lines. Returns the ad server's id per asset_id."""
        raise NotSupported(f"{self.name} does not traffic creative")

    async def update_targeting(self, booking: Booking, targeting: dict[str, dict[str, Any]]) -> None:
        """Replace the targeting on booked lines ({line_item_id: targeting}), e.g. new audiences."""
        raise NotSupported(f"{self.name} cannot update targeting")

    @abstractmethod
    async def status(self, booking: Booking) -> list[DeliveryStatus]:
        """Delivery per booked line."""

    async def report(self, bookings: list[Booking], start: date, end: date) -> dict[str, list[DailyDelivery]]:
        """Daily delivery per booked line from `start` to `end`, per booking_id. Optional: without it,
        reports show the delivered units `status` gives."""
        raise NotSupported(f"{self.name} has no delivery report")


# --- demand ----------------------------------------------------------------


@dataclass(frozen=True)
class Marketplace:
    """A marketplace an adapter reaches, as Distribute lists it for a seller to connect."""

    key: str
    label: str
    base_url: str = ""  # its address, when it has one the adapter can use; empty = test version
    domain: str = ""  # its domain in ads.txt


class DemandAdapter(ABC):
    name: str = "demand"
    marketplaces: tuple[Marketplace, ...] = ()  # the ones a seller can pick by name

    @abstractmethod
    async def publish(self, route: Route, proposal: dict[str, Any]) -> str:
        """Send a proposal (wire form) out on the route. Returns the route's reference for it."""

    @abstractmethod
    async def withdraw(self, route: Route, route_ref: str) -> None: ...

    @abstractmethod
    async def deal_booked(self, route: Route, proposal: Proposal, booking: Booking) -> None:
        """Make the booked deal ids reachable to the buyer, e.g. sync them to the SSP."""

    async def receive(self, route: Route, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """Turn what the route sends back into store reports: decisions, creative and win/loss.

        Each report is {"type": "decision" | "creative" | "win_loss", ...} (see `RouteReport`).
        Default: the route already sends them as {"reports": [...]}. Override this for a route
        that calls back in its own format.
        """
        reports = payload.get("reports")
        if not isinstance(reports, list):
            raise Invalid('expected {"reports": [...]}')
        return reports


# --- accounts --------------------------------------------------------------


class Account(BaseModel):
    msa_signed: bool
    credit_limit: float | None = None
    credit_used: float = 0
    payment_terms: str | None = None

    @property
    def credit_available(self) -> float | None:
        return None if self.credit_limit is None else self.credit_limit - self.credit_used


class AccountAdapter(ABC):
    @abstractmethod
    async def account(self, buyer: Buyer) -> Account | None:
        """The buyer's commercial record, or None when there is none."""

    async def charge(self, buyer: Buyer, amount: float) -> None:
        """Called after a booking commits. Default: nothing to update."""
