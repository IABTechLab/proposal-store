"""Distribution Engine: who sees which proposal, on which route.

* `issue` turns one template into one proposal per buyer or route, each with
  its own opaque id and a price fixed at that moment by the `price` hook.
* `visible_to` / `get_for` are the only way a counterparty reads proposals,
  and they only ever return proposals issued to that counterparty.
* Custom requests come in from any route, go to the Agent module if one is
  installed, and otherwise wait for the publisher's team.
* New buyers request access and wait for the publisher to approve them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Literal

from pydantic import ValidationError

from ..adapters.base import DemandAdapter
from ..config import Settings
from ..errors import AdapterError, Conflict, Forbidden, Invalid, NotFound, StoreError
from ..models import (
    ROUTE_REPORT,
    Advertiser,
    Audience,
    AudienceKind,
    Buyer,
    BuyerKind,
    CreativeReport,
    CustomRequest,
    Decline,
    Flight,
    HistoryEntry,
    Interval,
    IssueTo,
    LineItem,
    Offer,
    Party,
    Principal,
    Proposal,
    Route,
    Stage,
    Template,
    WinLossReport,
    new_id,
    now,
)
from ..passport import Passport
from . import access, packages, wire
from . import recipient as recipients
from .asking import Asking
from .book import PROPOSALS, ProposalBook
from .gateway import ExecutionGateway, _with_rate, check_flight
from .hooks import AgentModule, HookContext, HookRunner
from .identity import ROUTES, Identity
from .library import fit
from .looks import Looks
from .rates import less
from .requests import advertiser_for
from .usage import Usage

if TYPE_CHECKING:
    from ..seller_files import SellerFiles

OUT = (Stage.OPEN, Stage.NEGOTIATING, Stage.APPROVAL, Stage.FAILED)  # a copy the buyer can still act on


class DistributionEngine(Asking):
    def __init__(
        self,
        book: ProposalBook,
        identity: Identity,
        gateway: ExecutionGateway,
        demand: dict[str, DemandAdapter],
        hooks: HookRunner,
        settings: Settings,
        agent: AgentModule | None = None,
        clock: Callable[[], datetime] = now,
    ) -> None:
        self.book = book
        self.identity = identity
        self.gateway = gateway
        self.demand = demand
        self.hooks = hooks
        self.settings = settings
        self.agent = agent
        self._pending: set[asyncio.Task[Any]] = set()
        self._answering = asyncio.Lock()  # so two answers to one request don't both go out
        self._opening = asyncio.Lock()  # so a retry doesn't make a buyer two copies
        self.clock = clock
        self.looks = Looks(book.storage, clock)
        self.files: SellerFiles | None = None  # set by the store; reads ads.txt and sellers.json

    # --- routes ------------------------------------------------------------

    def route(self, route_id: str) -> Route:
        body = self.book.storage.get(ROUTES, route_id)
        if body is None:
            raise NotFound(f"route {route_id} not found")
        return Route.model_validate(body)

    def routes(self) -> list[Route]:
        return [Route.model_validate(b) for b in self.book.storage.list(ROUTES)]

    def save_route(self, route: Route) -> Route:
        if route.adapter not in self.demand:
            raise Invalid(f"no demand adapter named {route.adapter!r}", available=sorted(self.demand))
        self.book.storage.put(ROUTES, route.route_id, route.model_dump())
        return route

    # --- issuing -----------------------------------------------------------

    async def issue(
        self,
        template_id: str,
        audiences: list[Audience],
        actor: str,
        line_item_ids: list[str] | None = None,
        valid_until: datetime | None = None,
        offer: Offer | None = None,
        request: CustomRequest | None = None,
        via: str | None = None,
    ) -> list[Proposal]:
        if not audiences:
            raise Invalid("issue to at least one buyer or route")
        template, lines = self._draft_lines(template_id, line_item_ids)
        if template.request_id and (request is None or request.request_id != template.request_id):
            raise Conflict("this proposal was made for one buyer's request, so it can't be sent to others")
        # The template's own last day is only the usual one; whoever issues can choose another.
        until = valid_until or template.valid_until
        if valid_until and valid_until <= max(self.clock(), template.valid_from):
            raise Invalid("the offer has to end after it opens, and after today")

        issued = []
        for audience in audiences:
            partner = self._audience(audience)
            buyer = partner if isinstance(partner, Buyer) else None
            advertiser = advertiser_for(buyer, audience, request)
            ctx = self._price_ctx(template, partner, advertiser, until)
            priced, problems = await self._price_and_check(template, lines, ctx, offer, request)
            if problems:
                raise Invalid("the draft does not pass the gateway's checks", problems=problems)

            if self.book.catalog is not None:
                priced = [self.book.catalog.for_reader(li, audience.id) for li in priced]
            if isinstance(partner, Route) and self.files:
                if against := await self.files.against(partner, priced):
                    raise Invalid("the public files don't support this listing", problems=against)

            proposal = Proposal(
                proposal_id=new_id("prop"),
                template_id=template.template_id,
                audience=Audience(kind=audience.kind, id=audience.id),
                issued_to=recipients.issued_to(self.book, self.identity, audience, advertiser),
                advertiser=advertiser,
                request_id=request.request_id if request else None,
                via=via,
                listed_as=_listed_as(self.route(audience.id), template)
                if audience.kind == AudienceKind.ROUTE
                else None,
                seller=Party(
                    domain=self.settings.seller_domain or None,
                    legal_name=self.settings.seller_name,
                    registry_id=self.settings.seller_id or None,
                ),
                name=template.name,
                description=template.description,
                offer_window=Interval(start=template.valid_from, end=until),
                case_studies=template.case_studies,
                line_items=priced,
                sold_as=template.sold_as,
                template_version=template.version,
                line_versions=self._line_versions(template.template_id, priced),
                left_out=[x for x in _codes(template.line_items) if x not in _codes(lines)],
                negotiation_history=[
                    HistoryEntry(version=1, actor="seller", action="published", at=self.clock())
                ],
                created_at=self.clock(),
                updated_at=self.clock(),
            )
            proposal = await self.hooks.run("issue", proposal, ctx)
            proposal = self.book.create(
                proposal, actor, {"discount": ctx.discount, "template_version": template.version}
            )
            if audience.kind == AudienceKind.ROUTE:
                proposal = await self._publish(proposal)
            issued.append(proposal)
        return issued

    def _price_ctx(
        self, template: Template, partner: Buyer | Route, advertiser: str | None, until: datetime | None
    ) -> HookContext:
        """`line_ids`: the rate card knows a line by its own id, not the code a proposal has for it."""
        buyer = partner if isinstance(partner, Buyer) else None
        reader = partner.buyer_id if isinstance(partner, Buyer) else partner.route_id
        discount = partner.discount_for(advertiser) if isinstance(partner, Buyer) else partner.discount
        ids = {c: self.book.library.key(template.template_id, c) for c in _codes(template.line_items)}
        extra = {"valid_until": until, "reader": reader, "line_ids": ids}
        return HookContext(template=template, buyer=buyer, discount=discount, extra=extra)

    async def _priced(self, line: LineItem, ctx: HookContext) -> LineItem:
        """The line as this partner pays for it. A module may change it after the discount."""
        return await self.hooks.run("price", less(line, ctx.discount, ctx.extra["valid_until"]), ctx)

    def _line_versions(self, template_id: str, lines: list[LineItem]) -> dict[str, int]:
        library = self.book.library
        return {c: library.record(library.key(template_id, c))["version"] for c in _codes(lines)}

    # --- which proposals a buyer sees ----------------------------------------

    async def set_sees(
        self,
        buyer_id: str,
        sees: Literal["picked", "all"],
        actor: str,
        send: list[str] | None = None,
        take_back: list[str] | None = None,
        advertiser: str | None = None,
    ) -> dict[str, Any]:
        """Choose what a buyer sees: send it these proposals and take those back, or send it everything on
        sale now and as it is added. A proposal that can't go doesn't stop the rest; it is in `problems`."""
        buyer = self._buyer(buyer_id)
        assert buyer is not None
        clients = _clients(buyer)
        if sees == "picked" and (send or take_back):
            if advertiser is None and len(clients) > 1:
                raise Invalid(f"say which client of {buyer.name} this is for", available=clients)
            clients = [advertiser or clients[0]]
        back = [self.book.template(t) for t in take_back or []]
        going = [self.book.template(t) for t in send or []]
        if sees == "all":
            back, going = [], [t for t in self.book.templates() if t.valid_until > self.clock()]
        if buyer.sees != sees:
            self.identity.save_buyer(buyer.model_copy(update={"sees": sees}))
            self.book.log(buyer_id, "buyer.sees", actor, {"sees": sees})
        moved: dict[str, Any] = {"sent": 0, "taken_back": 0, "problems": []}
        for client in clients:
            await self._move(
                IssueTo(kind=AudienceKind.BUYER, id=buyer_id, advertiser=client), back, going, actor, moved
            )
        return {"sees": sees, **moved}

    async def set_lists(
        self, route_id: str, actor: str, send: list[str] | None = None, take_back: list[str] | None = None
    ) -> dict[str, Any]:
        """List these proposals on a marketplace and take those off. One in both is listed again as it is
        now, since a marketplace can't take an update."""
        self.route(route_id)
        back = [self.book.template(t) for t in take_back or []]
        going = [self.book.template(t) for t in send or []]
        moved: dict[str, Any] = {"sent": 0, "taken_back": 0, "problems": []}
        await self._move(Audience(kind=AudienceKind.ROUTE, id=route_id), back, going, actor, moved)
        return moved

    async def _move(
        self, to: Audience, back: list[Template], going: list[Template], actor: str, moved: dict[str, Any]
    ) -> None:
        """Take copies back, then send new ones, and count both in `moved`."""

        def problem(t: Template, why: str) -> None:
            moved["problems"].append({"name": t.name, "why": why})

        stuck = set()  # still up on the marketplace, so sending it again would list it twice
        for t in back:
            for p in [*self._copies(to, t.template_id), *self._unnamed_copies(to, t.template_id)]:
                if p.stage != Stage.OPEN or self._held(p):
                    problem(t, "a buyer is already working on it")
                    continue
                await self.withdraw(p.proposal_id, actor)
                moved["taken_back"] += 1
                if why := self._route_error(p.proposal_id):
                    stuck.add(t.template_id)
                    problem(t, f"the marketplace may still show it: {why}")
        for t in going:
            if t.template_id in stuck or self._copies(to, t.template_id):
                continue
            try:
                [p] = await self.issue(t.template_id, [to], actor)
            except StoreError as exc:
                problem(t, _why(exc))
                continue
            if why := self._route_error(p.proposal_id):  # it never got there, so it isn't listed
                self.book.record(p, "proposal.withdrawn", actor)
                problem(t, f"the marketplace didn't take it: {why}")
                continue
            await self._replace_unnamed(to, t.template_id, actor)
            moved["sent"] += 1

    def _route_error(self, proposal_id: str) -> str | None:
        """Why the marketplace didn't take the last thing it was sent about this proposal, if it didn't."""
        said = [e for e in self.book.events(proposal_id) if e.kind.startswith("route.")]
        return str(said[-1].data.get("error")) if said and said[-1].kind == "route.failed" else None

    async def offer_new(self, template: Template, actor: str) -> None:
        """Send a proposal to each buyer that sees everything, once: one that was declined or taken back
        isn't sent again. A failure is logged, and never stops the proposal from being saved."""
        if template.request_id or template.retired or template.valid_until <= self.clock():
            return
        for buyer in self.identity.buyers():
            if buyer.sees != "all" or buyer.status != "active":
                continue
            for client in _clients(buyer):
                to = IssueTo(kind=AudienceKind.BUYER, id=buyer.buyer_id, advertiser=client)
                if self._copies(to, template.template_id, tuple(Stage)):
                    continue
                try:
                    await self.issue(template.template_id, [to], actor)
                    await self._replace_unnamed(to, template.template_id, actor)
                except StoreError as exc:
                    data = {"buyer_id": buyer.buyer_id, "error": _why(exc)}
                    self.book.log(template.template_id, "template.not_sent", actor, data)

    def _copies(self, to: Audience, template_id: str, stages: tuple[Stage, ...] = OUT) -> list[Proposal]:
        """A marketplace's copies of a proposal, or a buyer's for one client. A copy sent before the client
        was on record can't be agreed, so it doesn't count as the client's. Once taken back or declined it
        does, so that it isn't sent again by itself."""
        client = to.advertiser if isinstance(to, IssueTo) else None

        def counts(p: Proposal) -> bool:
            if p.advertiser is None and client and self.issued_to(p).get("advertiser"):
                return True  # a brand buying for itself
            if p.advertiser is None and client and p.stage not in OUT:
                return not any(e.kind == "proposal.replaced" for e in self.book.events(p.proposal_id))
            return p.advertiser == client

        audience = Audience(kind=to.kind, id=to.id)
        return [
            p
            for p in self.book.proposals(audience=audience, template_id=template_id)
            if p.stage in stages and not p.request_id and counts(p)
        ]

    def _unnamed_copies(self, to: Audience, template_id: str) -> list[Proposal]:
        """What a buyer has of a proposal that names no client, when `to` names one."""
        if not isinstance(to, IssueTo) or not to.advertiser:
            return []
        copies = self._copies(IssueTo(kind=to.kind, id=to.id), template_id)
        return [p for p in copies if not self.issued_to(p).get("advertiser")]

    async def _replace_unnamed(self, to: Audience, template_id: str, actor: str) -> None:
        """Take back the copies that name no client, once the buyer has one it can agree."""
        for p in self._unnamed_copies(to, template_id):
            if p.stage == Stage.OPEN and not self._held(p):
                self.book.log(p.proposal_id, "proposal.replaced", actor)
                await self.withdraw(p.proposal_id, actor)

    def _held(self, proposal: Proposal) -> bool:
        holds = self.book.holds(proposal_id=proposal.proposal_id)
        return any(h.active(self.clock()) for h in holds)

    # --- keeping a sent proposal up to date ----------------------------------

    async def _as_now(self, proposal: Proposal) -> tuple[Template, list[LineItem], HookContext]:
        """The lines this proposal would be sent with today, priced for the same buyer or route."""
        template = self.book.template(proposal.template_id)
        without = {*proposal.left_out, *proposal.withdrawn_lines}
        lines = [li for li in template.line_items if li.line_item_id not in without]
        partner = self._audience(proposal.audience)
        ctx = self._price_ctx(template, partner, proposal.advertiser, proposal.offer_window.end)
        return template, [await self._priced(li, ctx) for li in lines], ctx

    async def changed(self, proposal: Proposal) -> bool:
        """Whether what this was sent from has changed since: its wording, its lines or their price. Only
        for a proposal still open as it was sent; one that answers a brief is that buyer's own."""
        if proposal.stage != Stage.OPEN or proposal.request_id or proposal.template_version is None:
            return False
        try:
            template, lines, _ = await self._as_now(proposal)
        except (Conflict, Invalid, NotFound):  # the buyer or route is no longer active
            return False
        if template.retired:
            return False
        if proposal.audience.kind == AudienceKind.ROUTE:
            now_as = _listed_as(self.route(proposal.audience.id), template)
            if now_as != (proposal.listed_as or LISTED_OPEN):
                return True
        sent = {li.line_item_id: li for li in proposal.line_items}
        return (
            template.version != proposal.template_version
            or self._line_versions(template.template_id, lines)
            != {k: v for k, v in proposal.line_versions.items() if k not in proposal.withdrawn_lines}
            or any(_rates(li) != _rates(sent[li.line_item_id]) for li in lines)
        )

    async def update(self, proposal_id: str, actor: str) -> Proposal:
        """Send a buyer the proposal as it is now, as the next version of the one they have."""
        proposal = self.book.proposal(proposal_id)
        if proposal.audience.kind == AudienceKind.ROUTE:
            raise Conflict("a marketplace cannot take an update yet; withdraw this one and send it again")
        if proposal.stage != Stage.OPEN:
            raise Conflict(f"this proposal is {proposal.stage.value}; only an open one takes an update")
        if proposal.request_id:
            raise Conflict("this proposal answers a brief, so it is changed for that buyer on its own")
        if any(h.active(self.clock()) for h in self.book.holds(proposal_id=proposal_id)):
            raise Conflict("the buyer is holding inventory on this proposal; release the hold first")
        if any(li.price().agreed_rate is not None for li in proposal.line_items) or proposal.rounds:
            raise Conflict("a rate has been negotiated on this proposal, and an update would undo it")
        template, lines, _ = await self._as_now(proposal)
        if template.retired:
            raise Conflict(f"template {template.template_id} is retired")
        if not lines:
            raise Invalid("no line items are left to send")
        problems = self.gateway.check(template, lines)
        if problems:
            raise Invalid("the draft does not pass the gateway's checks", problems=problems)
        if self.book.catalog is not None:
            lines = [self.book.catalog.for_reader(li, proposal.audience.id) for li in lines]
        entry = HistoryEntry(
            version=proposal.version + 1, actor="seller", action="published", at=self.clock()
        )
        return self.book.record(
            proposal.model_copy(
                update={
                    "version": proposal.version + 1,
                    "name": template.name,
                    "description": template.description,
                    "case_studies": template.case_studies,
                    "sold_as": template.sold_as.limited_to(set(_codes(lines))),
                    "line_items": lines,
                    "template_version": template.version,
                    "line_versions": self._line_versions(template.template_id, lines),
                    "negotiation_history": [*proposal.negotiation_history, entry],
                }
            ),
            "proposal.updated",
            actor,
            {"version": proposal.version + 1, "template_version": template.version},
        )

    def _draft_lines(
        self, template_id: str, line_item_ids: list[str] | None
    ) -> tuple[Template, list[LineItem]]:
        template = self.book.template(template_id)
        if template.retired:
            raise Conflict(f"template {template_id} is retired")
        lines = [li for li in template.line_items if not line_item_ids or li.line_item_id in line_item_ids]
        if line_item_ids and len(lines) != len(set(line_item_ids)):
            raise Invalid("some line_item_ids are not on this template")
        return template, lines

    async def _price_and_check(
        self,
        template: Template,
        lines: list[LineItem],
        ctx: HookContext,
        offer: Offer | None,
        request: CustomRequest | None,
        exclude_proposal: str | None = None,
    ) -> tuple[list[LineItem], list[str]]:
        """The lines as this buyer or route would get them. `offer` sets rates of a custom proposal's own,
        and the audiences the buyer may pick from."""
        chosen = {o.line_item_id: o for o in offer.lines} if offer else {}
        priced = []
        for line in lines:
            line = await self._priced(self._on_dates(line, offer, ctx), ctx)
            own = chosen.get(line.line_item_id)
            if own and own.rate is not None:
                line = _with_rate(line, line.price().pricing_id, own.rate)
            if own and own.audiences is not None and self.book.catalog is not None:
                line = self.book.catalog.offering(line, "audiences", own.audiences, ctx.extra["reader"])
            priced.append(line)
        category = request.context.get("category") if request else None
        return priced, self.gateway.check(template, priced, category, exclude_proposal=exclude_proposal)

    def _on_dates(self, line: LineItem, offer: Offer | None, ctx: HookContext) -> LineItem:
        """A custom proposal's line on the dates it was given, at the price for the year it starts in. A line
        item with dates of its own can't run outside them."""
        if offer is None or not (offer.flight_start or offer.flight_end):
            return line
        library, line_id = self.book.library, ctx.extra["line_ids"][line.line_item_id]
        was, midnight = line.flight.allowed if line.flight else Interval(), time(tzinfo=UTC)
        start = datetime.combine(offer.flight_start, midnight) if offer.flight_start else was.start
        day_after = offer.flight_end + timedelta(days=1) if offer.flight_end else None
        end = datetime.combine(day_after, midnight) if day_after else was.end
        start = start or self.clock()
        if end and end <= start:
            raise Invalid(f"{line.line_item_id}: the last day is before the first")
        dated = library.get(line_id, starts=start)
        if dated.flight:
            last = (end - timedelta(microseconds=1)).date() if end else date.max
            check_flight(dated.model_copy(update={"line_item_id": line.line_item_id}), start.date(), last)
        flight = Flight(allowed=Interval(start=start, end=end))
        return line.model_copy(update={"flight": flight, "pricing": dated.pricing})

    def _buyer(self, buyer_id: str) -> Buyer:
        """A buyer that may be sent something."""
        buyer = self.identity.buyer(buyer_id)
        if buyer.status != "active":
            raise Conflict(f"buyer {buyer.buyer_id} is {buyer.status}")
        if not buyer.domain:
            raise Invalid(f"{buyer.name} has no domain on record; issued_to names a buyer by its domain")
        return buyer

    def _audience(self, audience: Audience) -> Buyer | Route:
        if audience.kind == AudienceKind.BUYER:
            return self._buyer(audience.id)
        route = self.route(audience.id)
        if not route.active:
            raise Conflict(f"route {route.route_id} is not active")
        return route

    async def _publish(self, proposal: Proposal) -> Proposal:
        route = self.route(proposal.audience.id)
        try:
            ref = await self.demand[route.adapter].publish(
                route, self.as_listed(proposal, self.render(proposal))
            )
        except AdapterError as exc:
            self.book.log(
                proposal.proposal_id,
                "route.failed",
                "distribution",
                {"route_id": route.route_id, "error": exc.message},
            )
            return proposal
        proposal = proposal.model_copy(update={"route_ref": ref})
        self.book.save(proposal)
        self.book.log(
            proposal.proposal_id, "route.published", "distribution", {"route_id": route.route_id, "ref": ref}
        )
        return proposal

    async def withdraw(self, proposal_id: str, actor: str) -> Proposal:
        proposal = self.book.proposal(proposal_id)
        if proposal.booking_id and self.book.booking(proposal.booking_id).placed():
            raise Conflict("part of this order is in a system already; cancel the order first")
        history = [
            *proposal.negotiation_history,
            HistoryEntry(version=proposal.version, actor="seller", action="withdrawn", at=self.clock()),
        ]
        proposal = self.book.record(
            proposal.model_copy(update={"negotiation_history": history}), "proposal.withdrawn", actor
        )
        self.gateway.release_holds(proposal.proposal_id, actor, "withdrawn")
        if proposal.audience.kind == AudienceKind.ROUTE and proposal.route_ref:
            route = self.route(proposal.audience.id)
            try:
                await self.demand[route.adapter].withdraw(route, proposal.route_ref)
                self.book.log(
                    proposal.proposal_id, "route.withdrawn", "distribution", {"route_id": route.route_id}
                )
            except AdapterError as exc:
                self.book.log(
                    proposal.proposal_id,
                    "route.failed",
                    "distribution",
                    {"route_id": route.route_id, "error": exc.message},
                )
        return proposal

    async def withdraw_line(self, proposal_id: str, line_item_id: str, actor: str) -> Proposal:
        """Take one line off an issued copy; the rest stays live (spec §5.1: line status is independent)."""
        proposal = self.book.proposal(proposal_id)
        proposal.line(line_item_id)
        if proposal.stage not in (Stage.OPEN, Stage.NEGOTIATING):
            raise Conflict(
                f"proposal is {proposal.stage.value}; lines can only be withdrawn while it is open"
            )
        if line_item_id in proposal.withdrawn_lines:
            return proposal
        if proposal.sold_as.mode == "whole" and not packages.is_add_on(proposal, line_item_id):
            raise Conflict(
                f"this proposal is sold whole; withdraw the proposal, not {line_item_id} alone",
                reason="not_committable",
            )
        withdrawn = [*proposal.withdrawn_lines, line_item_id]
        if len(withdrawn) == len(proposal.line_items):
            return await self.withdraw(proposal_id, actor)
        self.gateway.release_holds(proposal_id, actor, f"{line_item_id} withdrawn", line_item_id=line_item_id)
        proposal = proposal.model_copy(update={"withdrawn_lines": withdrawn, "updated_at": self.clock()})
        self.book.save(proposal)
        self.book.log(proposal_id, "line.withdrawn", actor, {"line_item_id": line_item_id})
        return proposal

    # --- a buyer that found a proposal on a marketplace ----------------------

    def as_listed(self, proposal: Proposal, body: dict[str, Any]) -> dict[str, Any]:
        """A marketplace's copy as the marketplace may read it. One that asks for more than the listed price
        says so, since the buyer has to come to the store."""
        if proposal.audience.kind != AudienceKind.ROUTE or proposal.booking_id:
            return body
        route = self.route(proposal.audience.id)
        held = self.held_back(proposal) != "open"
        if not route.needs_passport and not held:
            return body
        price = "on_request" if held else route.price
        if price == "on_request":
            body = wire.without_prices(body, proposal.line_items)
        return {**body, "ext": {**body.get("ext", {}), "listing": {"price": price, "buyers": "passport"}}}

    def _may_sell(self, route: Route, proposal: Proposal) -> None:
        """Whether the marketplace can deal on this proposal itself. One already booked goes on as it was."""
        held = self.held_back(proposal) != "open"
        if (route.needs_passport or held) and not proposal.booking_id:
            raise Forbidden(
                "the buyer has to open this proposal at the seller's store with its Buyer Passport",
                reason="passport_required",
            )

    async def open(self, principal: Principal, proposal_id: str) -> Proposal:
        """The proposal this caller may read under this id. With a Buyer Passport the id can be a marketplace
        listing's: the buyer gets a copy of its own, at its own rates. The marketplace isn't told."""
        listing = self._listed(proposal_id) if principal.passport and principal.kind == "buyer" else None
        if listing is None:
            return self.get_for(principal, proposal_id)
        passport = principal.passport
        assert passport is not None
        if not passport.trusted:
            raise access.unproven(passport)
        async with self._opening:
            to = IssueTo(kind=AudienceKind.BUYER, id=principal.id, advertiser=self._client(principal))
            mine = self._copies(to, listing.template_id, tuple(Stage))
            if working := [p for p in mine if p.stage in OUT]:
                return max(working, key=lambda p: p.created_at)
            if any(p.stage == Stage.WITHDRAWN and p.updated_at > listing.created_at for p in mine):
                raise Forbidden("the seller took this proposal back", reason="taken_back")
            actor, codes = f"buyer:{principal.id}", _codes(listing.line_items)
            codes = [c for c in codes if c not in listing.withdrawn_lines]
            until = listing.offer_window.end
            [p] = await self.issue(listing.template_id, [to], actor, codes, until, via=listing.audience.id)
            self.book.log(p.proposal_id, "proposal.opened", actor, {"listing": proposal_id, "via": p.via})
            await self._replace_unnamed(to, listing.template_id, actor)
            return p

    def _listed(self, proposal_id: str) -> Proposal | None:
        """A listing that is up on a marketplace now."""
        try:
            p = self.book.proposal(proposal_id)
        except NotFound:
            return None
        up = p.audience.kind == AudienceKind.ROUTE and p.stage == Stage.OPEN and p.route_ref
        return p if up and self.route(p.audience.id).active else None

    def _client(self, principal: Principal) -> str:
        """The client a passport proves, put on the buyer's record if this is the first time it is seen."""
        if principal.acting_for:
            return principal.acting_for
        assert principal.passport is not None and principal.passport.client is not None
        party = Advertiser(**principal.passport.client.model_dump())
        buyer = self.identity.buyer(principal.id)
        self.identity.save_buyer(_with_client(buyer, party))
        self.book.log(
            buyer.buyer_id, "buyer.client_added", f"buyer:{buyer.buyer_id}", {"client": party.domain}
        )
        principal.acting_for = party.domain
        return party.domain

    # --- what a counterparty can see ---------------------------------------

    def visible_to(self, principal: Principal) -> list[Proposal]:
        audience = principal.audience
        if audience is None:
            return []
        return [p for p in self.book.proposals(audience=audience) if self._shown(principal, p)]

    def _shown(self, principal: Principal, proposal: Proposal) -> bool:
        """With a passport: only offers for the client it proves. Until that client has confirmed the
        buyer, only open offers, and only what the shelf still sells."""
        passport = principal.passport
        if passport is None:
            return True
        issued_to = self.issued_to(proposal)
        if not access.concerns(passport, issued_to):
            return False
        at = self.clock()
        if any(access.rates(passport, issued_to, li, at) == "client" for li in proposal.line_items):
            return True
        return proposal.stage == Stage.OPEN and bool(self._shelf_lines(proposal))

    def _shelf_lines(self, proposal: Proposal) -> list[LineItem]:
        """A proposal's lines as its template lists them, before anything was agreed with this buyer."""
        template_id, window = proposal.template_id, self.book.template(proposal.template_id).offer_window
        codes = {li.line_item_id for li in proposal.line_items}
        found = (self.book.source(template_id, li.line_item_id, window) for li in proposal.line_items)
        lines = [fit(li, window, codes) for li in found if li]
        if proposal.request_id:  # its dates are its own
            lines = [x.model_copy(update={"flight": proposal.line(x.line_item_id).flight}) for x in lines]
        return lines

    def to_deal(
        self,
        principal: Principal,
        proposal_id: str,
        line_ids: list[str] | None = None,
        needs_price: bool = True,
    ) -> Proposal:
        """A proposal the caller may price, hold, negotiate or buy. `line_ids`: the lines it asks about;
        none means every core line, as it does to the gateway. `needs_price`: whether a price the seller
        holds back has to be reached first."""
        proposal = self.get_for(principal, proposal_id)
        if principal.kind == "route":
            self._may_sell(self.route(principal.id), proposal)
        lines = line_ids or packages.core_lines(proposal)
        access.may_deal(principal, proposal, self.issued_to(proposal), self.clock(), lines)
        held = self.price_held(principal, proposal) if needs_price else set()
        if held & set(lines):
            note = self.price_note(principal, proposal, held)
            raise Forbidden(note.pop("message"), reason="price_held", **note)
        return proposal

    def get_for(self, principal: Principal, proposal_id: str) -> Proposal:
        """A proposal issued to someone else looks exactly like one that does not exist."""
        try:
            proposal = self.book.proposal(proposal_id)
        except NotFound:
            raise NotFound(f"proposal {proposal_id} not found") from None
        if principal.kind != "operator" and proposal.audience != principal.audience:
            raise NotFound(f"proposal {proposal_id} not found")
        if not self._shown(principal, proposal):
            raise NotFound(f"proposal {proposal_id} not found")
        return proposal

    def get_version_for(self, principal: Principal, proposal_id: str, version: int) -> Proposal:
        """One version of a proposal the principal can see (spec §4.1.2)."""
        self.get_for(principal, proposal_id)
        return self.book.proposal_version(proposal_id, version)

    def render_for(
        self, principal: Principal, proposal: Proposal, summary: bool = False, usage: Usage | None = None
    ) -> dict[str, Any]:
        """A proposal as this caller may read it. See `access` for the levels a passport gives."""
        passport = principal.passport
        if passport is None:
            return self.as_listed(proposal, self.render(proposal, summary, usage))
        issued_to, at = self.issued_to(proposal), self.clock()
        level = {li.line_item_id: access.rates(passport, issued_to, li, at) for li in proposal.line_items}
        held = self.price_held(principal, proposal)
        if held:
            level = {i: "none" if i in held else x for i, x in level.items()}
        issued = "client" in level.values()
        if issued:
            body = self.render(proposal, summary, usage)
            if set(level.values()) != {"client"}:  # the history quotes rates for every line
                body.pop("negotiation_history", None)
            lines = proposal.line_items
        else:
            template = proposal if held else self.book.template(proposal.template_id)
            lines = proposal.line_items if held else self._shelf_lines(proposal)
            shelf = Proposal(
                proposal_id=proposal.proposal_id,
                template_id=proposal.template_id,
                audience=proposal.audience,
                version=proposal.version,
                seller=proposal.seller,
                issued_to=issued_to,
                name=template.name,
                description=template.description,
                offer_window=proposal.offer_window,
                case_studies=template.case_studies,
                line_items=lines,
                sold_as=template.sold_as,
            )
            body = self.render(shelf, summary, usage, listed=True)
            if "list" not in level.values():
                body.pop("sold_as", None)  # its thresholds are prices too
        by_id = {li.line_item_id: li for li in lines}
        body["line_items"] = [
            wire.product(by_id[x["line_item_id"]]) if level[x["line_item_id"]] == "none" else x
            for x in body["line_items"]
        ]
        shown = {i: level[i] for i in by_id}
        self.looks.note(principal.id, passport, proposal, lines, shown)
        body["ext"] = {"buyer_passport": {"level": passport.level, "rates": shown}}
        if held:
            body["ext"]["price_access"] = self.price_note(principal, proposal, held)
        return body

    def price_looks(
        self, proposal_id: str | None = None, buyer_id: str | None = None, route_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Who saw which price, newest first. For a marketplace's listing, the buyers that opened it there."""
        where: dict[str, Any] = {}
        if proposal_id:
            proposal = self.book.proposal(proposal_id)
            if proposal.audience.kind == AudienceKind.ROUTE:
                where = {"via": proposal.audience.id, "template_id": proposal.template_id}
            else:
                where = {"proposal_id": proposal_id}
        if buyer_id:
            where["buyer_id"] = buyer_id
        if route_id:
            where["via"] = route_id
        names = {b.buyer_id: b.name for b in self.identity.buyers()}
        return [
            {
                **look,
                "buyer_name": names.get(look["buyer_id"], look["buyer_id"]),
                "plan": (
                    self.unlocked(look["template_id"], look["buyer_id"], look["client"]["domain"]) or {}
                ).get("plan"),
            }
            for look in self.looks.find(**where)
        ]

    def render(
        self, proposal: Proposal, summary: bool = False, usage: Usage | None = None, listed: bool = False
    ) -> dict[str, Any]:
        """`usage` is shared by the caller when it renders a list, so each pool is read once. An earlier
        version shows the holds asked for on it, not the ones asked for since. `listed`: a shelf copy, with
        no holds or floors of the buyer's own."""
        if summary:
            return wire.summary(proposal, self.issued_to(proposal))  # collections are named, not listed
        booking = self.book.booking_at(proposal)
        catalog = self.book.catalog
        if catalog is not None:
            picks = {bl.line_item_id: bl.selections for bl in booking.lines} if booking else {}
            reader = proposal.audience.id
            lines = [catalog.write_out(li, picks.get(li.line_item_id), reader) for li in proposal.line_items]
            proposal = proposal.model_copy(update={"line_items": lines})
        usage = usage or Usage(self.book)
        availability = {
            li.line_item_id: usage.remaining(proposal.template_id, li) for li in proposal.line_items
        }
        holds = [] if listed else self.book.holds(proposal_id=proposal.proposal_id)
        if proposal.version < self.book.proposal(proposal.proposal_id).version:
            holds = [h for h in holds if h.version == proposal.version]
        return wire.full(
            proposal,
            availability,
            self.settings.expose_floor and not listed,
            self.clock(),
            booking,
            holds,
            share_template_ref=self.settings.share_template_ref,
            issued_to=self.issued_to(proposal),
        )

    def issued_to(self, proposal: Proposal) -> dict[str, Any]:
        return recipients.recipient(self.book, self.identity, proposal)

    def fix_issued_to(self) -> None:
        """Proposals saved before `issued_to` was kept get it once: what was agreed, or the records as they
        are now."""
        with self.book.storage.transaction():
            for body in self.book.storage.list(PROPOSALS):
                if body.get("issued_to") is None:
                    issued_to = self.issued_to(Proposal.model_validate(body))
                    self.book.storage.put(PROPOSALS, body["proposal_id"], {**body, "issued_to": issued_to})

    # --- what routes send back ---------------------------------------------

    async def receive_reports(self, principal: Principal, payload: dict[str, Any]) -> dict[str, Any]:
        """Decisions, creative and win/loss a demand route sends back.

        The route's adapter turns its payload into reports. Each one is applied on its own, through
        the same gateway rules as the buy-side API, so one bad report never blocks the rest."""
        if principal.kind != "route":
            raise Forbidden("route reports come from a route's key")
        route = self.route(principal.id)
        adapter = self.demand.get(route.adapter)
        if adapter is None:
            raise Conflict(f"no demand adapter named {route.adapter}")
        try:
            raw = await adapter.receive(route, payload)
        except StoreError:
            raise
        except Exception as exc:  # a route's own format the adapter could not read
            raise Invalid(
                f"{route.route_id}: the report payload could not be read",
                problems=[f"{type(exc).__name__}: {exc}"],
            ) from exc
        if not isinstance(raw, list):
            raise Invalid(f"{route.route_id}: the adapter did not return a list of reports")
        results = []
        for i, item in enumerate(raw):
            try:
                report = ROUTE_REPORT.validate_python(item)
                results.append(
                    {
                        "index": i,
                        "type": report.type,
                        "ok": True,
                        **await self._apply(route, principal, report),
                    }
                )
            except ValidationError as exc:
                problems = [
                    f"{'.'.join(str(p) for p in e['loc']) or 'report'}: {e['msg']}" for e in exc.errors()
                ]
                results.append(
                    {"index": i, "type": _kind(item), "ok": False, "error": "invalid", "problems": problems}
                )
            except StoreError as exc:
                results.append(
                    {"index": i, "type": _kind(item), "ok": False, "error": exc.code, "message": exc.message}
                )
        applied = sum(1 for r in results if r["ok"])
        self.book.log(
            route.route_id,
            "route.reports",
            f"route:{route.route_id}",
            {"received": len(raw), "applied": applied},
        )
        return {"route_id": route.route_id, "received": len(raw), "applied": applied, "results": results}

    async def _apply(self, route: Route, principal: Principal, report: Any) -> dict[str, Any]:
        actor = f"route:{route.route_id}"
        if isinstance(report, WinLossReport):
            return self.book.record_win_loss(route.route_id, report, actor)
        proposal = self._route_proposal(route, report.proposal_ref)
        if isinstance(report, CreativeReport):
            booking = await self.gateway.supply(proposal, principal, report.supply)
            return {"proposal_id": proposal.proposal_id, "booking_id": booking.booking_id}
        if report.decision == "declined":
            p = await self.gateway.decline(proposal, principal, Decline(reason=report.reason))
            return {"proposal_id": p.proposal_id, "stage": p.stage.value, "status": p.status}
        self._may_sell(route, proposal)
        if report.commitment is None:
            raise Invalid("an accepted decision needs a commitment: amount, flight and idempotency_key")
        booking = await self.gateway.accept(proposal, principal, report.commitment)
        return {
            "proposal_id": proposal.proposal_id,
            "booking_id": booking.booking_id,
            "state": booking.state.value,
        }

    def _route_proposal(self, route: Route, ref: str) -> Proposal:
        for p in self.book.proposals(audience=Audience(kind=AudienceKind.ROUTE, id=route.route_id)):
            if ref in (p.proposal_id, p.route_ref):
                return p
        raise NotFound(f"no proposal {ref} on route {route.route_id}")

    def request_access(self, name: str, domain: str, kind: BuyerKind, advertisers: list[str]) -> Buyer:
        buyer = Buyer(
            buyer_id=new_id("buyer"),
            name=name,
            domain=domain,
            kind=kind,
            advertisers=advertisers,
            status="pending",
            created_at=self.clock(),
        )
        self.identity.save_buyer(buyer)
        self.book.log(buyer.buyer_id, "buyer.access_requested", "public", {"name": name, "domain": domain})
        return buyer

    def met(self, passport: Passport) -> None:
        """A company that connects with a checked passport and isn't a buyer here asks for access by doing
        so. The passport also names a company that had only filled in the form, which nobody checked."""
        domain = passport.buyer.domain
        found = [b for b in self.identity.buyers() if (b.domain or "").lower() == domain]
        if any(b.status != "pending" for b in found):
            return  # allowed or blocked: the seller has decided
        name = passport.buyer.legal_name
        if found:
            buyer = found[0]
            if self.identity.passports(buyer.buyer_id):
                return
        else:
            kind = BuyerKind.ADVERTISER if passport.level == "own_brand" else BuyerKind.AGENCY
            buyer = self.request_access(name, domain, kind, [])
        client = passport.client
        if client and passport.trusted and client.domain not in buyer.advertisers:
            buyer = _with_client(buyer, Advertiser(**client.model_dump()))
        self.identity.save_buyer(buyer.model_copy(update={"name": name}))

    def approve_buyer(self, buyer_id: str, actor: str, discount: float | None = None) -> Buyer:
        """Let a buyer in. It signs in with its passport."""
        buyer = self.identity.buyer(buyer_id)
        buyer = buyer.model_copy(
            update={"status": "active", "discount": buyer.discount if discount is None else discount}
        )
        self.identity.save_buyer(buyer)
        self.book.log(buyer_id, "buyer.approved", actor, {"discount": buyer.discount})
        return buyer


def _kind(item: Any) -> str | None:
    return item.get("type") if isinstance(item, dict) else None


def _with_client(buyer: Buyer, party: Advertiser) -> Buyer:
    clients = list(dict.fromkeys([*buyer.advertisers, party.domain]))
    parties = {**buyer.advertiser_parties, party.domain: party}
    return buyer.model_copy(update={"advertisers": clients, "advertiser_parties": parties})


LISTED_OPEN = {"price": "shown", "buyers": "anyone"}


def _listed_as(route: Route, template: Template) -> dict[str, str]:
    if template.price_access != "open":
        return {"price": "on_request", "buyers": "passport"}
    return {"price": route.price, "buyers": route.buyers}


def _clients(buyer: Buyer) -> list[str | None]:
    """The clients a buyer can be sent proposals for, or None alone when no client is on record."""
    return [a for a in buyer.advertisers if a in buyer.advertiser_parties] or [None]


def _why(exc: StoreError) -> str:
    return "; ".join(str(p) for p in exc.details.get("problems") or []) or exc.message


def _codes(lines: list[LineItem]) -> list[str]:
    return [li.line_item_id for li in lines]


def _rates(line: LineItem) -> list[tuple[str | None, float, float | None]]:
    return [(p.pricing_id, p.gross_rate, p.min_rate) for p in line.pricing]
