"""Proposal Book: templates, issued proposals, bookings and the event log behind them.

Every change to a proposal goes through `record`, which checks the transition,
saves the new state and appends the event in one transaction. The book stores
no buyer data beyond the ids it needs to route a proposal.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from ..errors import Conflict, Invalid, NotFound
from ..models import (
    Audience,
    Booking,
    BookingState,
    Event,
    Hold,
    HoldState,
    Interval,
    LineItem,
    PriceAccess,
    Promotion,
    Proposal,
    Stage,
    Template,
    TemplateInput,
    WinLoss,
    check_line_items,
    new_id,
    now,
)
from ..storage import SqliteStorage
from .catalog import Catalog
from .composition import option_id
from .convert import convert, discounts
from .hooks import HookContext, HookRunner
from .library import ALIASES, LINES, LineLibrary, fit
from .lifecycle import advance, effective_stage
from .usage import Usage

TEMPLATES, PROPOSALS, BOOKINGS, HOLDS = "templates", "proposals", "bookings", "holds"
VERSIONS = "proposal_versions"  # each version a proposal had, as it stood when the next replaced it
AGREED = "agreed_orders"  # the order as it stood under each version a change replaced
WIN_LOSS = "win_loss"
SIGNED = "signed_orders"  # the message a buyer signed with its passport to agree to an order


class ProposalBook:
    def __init__(
        self,
        storage: SqliteStorage,
        hooks: HookRunner,
        clock: Callable[[], datetime] = now,
        catalog: Catalog | None = None,
    ) -> None:
        self.storage = storage
        self.hooks = hooks
        self.clock = clock
        self.catalog = catalog
        self.library = LineLibrary(storage, self.log, clock, catalog)
        convert(storage, clock)
        discounts(storage)

    # --- templates: proposals that have not been sent ------------------------

    def _checked(self, data: TemplateInput) -> TemplateInput:
        """Spec §2.2 and §5: collections exist at the version a line pins, and the lines are complete."""
        if self.catalog is not None:
            pinned = [self.catalog.pin(li) for li in data.line_items]
            problems = [p for _, found in pinned for p in found]
            if problems:
                raise Invalid("catalog collections do not resolve", problems=problems)
            data = data.model_copy(update={"line_items": [li for li, _ in pinned]})
        problems = check_line_items(data.line_items)
        if problems:
            raise Invalid("line items do not follow spec §5", problems=problems)
        return data

    def compose(
        self, body: dict[str, Any], template_id: str | None = None
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """Fill in the line items `body` names by id. Returns it with every line in full, and the id of
        each named line by the code it has in the proposal."""
        held = set(self.line_codes(template_id)) if template_id else set()
        named = [x for x in body.get("line_items") or [] if isinstance(x, str)]
        if len(named) != len(set(named)):
            raise Invalid("a line item can be in a proposal once")
        taken = {x["line_item_id"] for x in body.get("line_items") or [] if isinstance(x, dict)}
        refs: dict[str, str] = {}
        for x in named:
            line_id = self.library.key(template_id, x) if template_id and x in held else x
            if self.library.record(line_id)["retired"] and x not in held:
                raise Conflict(f"line item {line_id} is retired")
            code, n = x, 2
            while code in taken or code in refs or self._used_for_another(template_id, code, line_id):
                code, n = f"{x}-{n}", n + 1
            refs[code] = line_id
        codes = taken | set(refs)
        try:
            window = Interval.model_validate(body.get("offer_window"))
        except ValidationError:
            window = None  # the whole body is checked once its lines are filled in
        by_code = {code: self._line(line_id, code, window, codes) for code, line_id in refs.items()}
        alone = [c for c, li in by_code.items() if li.service and not li.service.applies_to]
        if alone:
            raise Invalid(
                f"{by_code[alone[0]].name} is a service for a line item that is not in this proposal"
            )
        order = iter(by_code.values())
        lines = [
            next(order).model_dump(mode="json") if isinstance(x, str) else x
            for x in body.get("line_items") or []
        ]
        return {**body, "line_items": lines}, refs

    def _used_for_another(self, template_id: str | None, code: str, line_id: str) -> bool:
        alias = self.storage.get(ALIASES, f"{template_id}/{code}")
        return alias is not None and alias["line_item_id"] != line_id

    def _line(self, line_id: str, code: str, window: Interval | None, codes: set[str]) -> LineItem:
        return fit(self.library.get(line_id, window).model_copy(update={"line_item_id": code}), window, codes)

    def _place(self, template_id: str, data: TemplateInput, refs: dict[str, str], actor: str) -> list[str]:
        """Find or add the line item behind each line of a template, and return the codes it stores."""
        held = set(self.line_codes(template_id))
        lines = sorted(data.line_items, key=lambda li: li.line_item_id not in refs)
        for li in lines:
            code = li.line_item_id
            if code in refs:
                line_id = refs[code]
            else:
                li = li.model_copy(update={"capacity_pool": self._pool_id(li.capacity_pool)})
                line_id = self.library.key(template_id, code)
                if code not in held:
                    if self._sent_as(template_id, code):
                        raise Conflict(f"{code} is a line already sent from this proposal; use another id")
                    line_id = self.library.create(li, actor)
                elif not self.library.same(line_id, li, data.offer_window):
                    raise Invalid(
                        f"{code} is a line item of its own; change it there, and its price on the rate card",
                        reason="edit_line_item",
                    )
            if line_id != self.library.key(template_id, code):
                self.library.alias(template_id, code, line_id)
        return [li.line_item_id for li in data.line_items]

    def _sent_as(self, template_id: str, code: str) -> bool:
        return any(
            li["line_item_id"] == code
            for p in self.storage.list(PROPOSALS, template_id=template_id)
            for li in p["line_items"]
        )

    def _pool_id(self, pool: str | None) -> str | None:
        """A pool named as "template/line", as it was before line items had records of their own."""
        if not pool or "/" not in pool:
            return pool
        template_id, code = pool.split("/", 1)
        return self.library.key(template_id, code) if code in self.line_codes(template_id) else pool

    async def shelve(
        self,
        data: TemplateInput,
        actor: str,
        refs: dict[str, str] | None = None,
        request_id: str | None = None,
    ) -> Template:
        """Save a new proposal without sending it. A line given in full becomes a new line item, even
        when one like it exists: name a line item by its id to sell it, and its stock, in another proposal.
        `request_id`: it answers that request alone, so it is never listed."""
        data = self._checked(data)
        template = Template(template_id=new_id("tpl"), request_id=request_id, **data.model_dump())
        template = await self.hooks.run("template", template, HookContext(template=template))
        with self.storage.transaction():
            codes = self._place(template.template_id, template, refs or {}, actor)
            self._save_template(template, codes)
            self.log(template.template_id, "template.shelved", actor, {"name": template.name})
        return self.template(template.template_id)

    async def revise_template(
        self, template_id: str, data: TemplateInput, actor: str, refs: dict[str, str] | None = None
    ) -> Template:
        """Change what a proposal holds and says. Its line items are changed on their own records, and
        copies already sent stay as they were sent."""
        current = self.template(template_id)
        data = self._checked(data)
        template = Template(
            template_id=template_id,
            version=current.version + 1,
            source_proposal_id=current.source_proposal_id,
            request_id=current.request_id,
            created_at=current.created_at,
            updated_at=self.clock(),
            **data.model_dump(),
        )
        template = await self.hooks.run("template", template, HookContext(template=template))
        with self.storage.transaction():
            codes = self._place(template_id, template, refs or {}, actor)
            self._save_template(template, codes)
            self.log(template_id, "template.revised", actor, {"version": template.version})
        return self.template(template_id)

    def _save_template(self, template: Template, codes: list[str]) -> None:
        self.storage.put(TEMPLATES, template.template_id, {**_dump(template), "line_items": codes})

    def _hydrate(self, body: dict[str, Any]) -> Template:
        window, codes = Interval.model_validate(body["offer_window"]), body["line_items"]
        lines = [self._line(self.library.key(body["template_id"], c), c, window, set(codes)) for c in codes]
        return Template.model_validate({**body, "line_items": [li.model_dump(mode="json") for li in lines]})

    def line_codes(self, template_id: str) -> list[str]:
        return (self.storage.get(TEMPLATES, template_id) or {}).get("line_items", [])

    def source(self, template_id: str, code: str, window: Interval | None = None) -> LineItem | None:
        """The line item behind a line of a sent proposal, whether or not its template still holds it."""
        try:
            line = self.library.get(self.library.key(template_id, code), window)
        except NotFound:
            return None
        return line.model_copy(update={"line_item_id": code})

    def holders(self) -> dict[str, list[dict[str, str]]]:
        """The proposals not yet retired that hold each line item, by its id."""
        out: dict[str, list[dict[str, str]]] = {}
        for t in self.storage.list(TEMPLATES):
            if not t["retired"] and not t.get("request_id"):
                for code in t["line_items"]:
                    line_id = self.library.key(t["template_id"], code)
                    out.setdefault(line_id, []).append({"template_id": t["template_id"], "name": t["name"]})
        return out

    def retire_line(self, line_id: str, actor: str) -> None:
        held = self.holders().get(line_id)
        if held:
            raise Conflict(f"it is in {', '.join(t['name'] for t in held)}; take it out first")
        self.library.set_retired(line_id, True, actor)

    async def promote(self, proposal_id: str, actor: str, options: Promotion | None = None) -> Template:
        """Make a shelf template from a custom proposal, so good custom work can be sold again.

        The template keeps the lines as sold (or the ones chosen), with the negotiated rate as its
        list rate unless `pricing="shelf"`. Floors carry over; the buyer, the negotiation, the
        flight's materials dates and every derived field stay behind. Both records point at each
        other, and the event log has the promotion on each."""
        options = options or Promotion()
        proposal = self.proposal(proposal_id)
        if not proposal.request_id:
            raise Invalid(
                "only proposals that answered a brief are promoted; the rest already come from the shelf"
            )
        lines = [li for li in proposal.line_items if li.line_item_id not in proposal.withdrawn_lines]
        if options.line_item_ids:
            unknown = set(options.line_item_ids) - {li.line_item_id for li in lines}
            if unknown:
                raise Invalid("some line_item_ids are not on this proposal", problems=sorted(unknown))
            lines = [li for li in lines if li.line_item_id in options.line_item_ids]
        if not lines:
            raise Invalid("no lines left to promote")
        valid_from = options.valid_from or proposal.valid_from
        valid_until = options.valid_until or proposal.valid_until
        if valid_until <= self.clock():
            raise Invalid("this proposal's dates have passed; give the template a new valid_until")
        data = TemplateInput.model_validate(
            {
                "name": options.name or proposal.name,
                "description": options.description or proposal.description,
                "offer_window": {"start": valid_from, "end": valid_until},
                "case_studies": [c.model_dump(mode="json") for c in proposal.case_studies],
                "sold_as": proposal.sold_as.limited_to({li.line_item_id for li in lines}).model_dump(
                    mode="json", exclude_none=True
                ),
                "line_items": [
                    {
                        **_shelf_line(li, options.pricing),
                        "capacity_pool": self.pool_id(proposal.template_id, li.line_item_id),
                        # New dates for the offer are new dates for the flight too.
                        **({"flight": None} if options.valid_from or options.valid_until else {}),
                        **_still_applies(li, {x.line_item_id for x in lines}),
                    }
                    for li in lines
                ],
            }
        )
        template = await self.shelve(data, actor)
        template = template.model_copy(update={"source_proposal_id": proposal_id})
        codes = self.line_codes(template.template_id)
        evidence = self._sold(proposal)
        with self.storage.transaction():
            self._save_template(template, codes)
            self.log(
                template.template_id,
                "template.promoted",
                actor,
                {"source_proposal_id": proposal_id, "pricing": options.pricing, **evidence},
            )
        self.record(
            proposal.model_copy(update={"promoted_to": [*proposal.promoted_to, template.template_id]}),
            "proposal.promoted",
            actor,
            {"template_id": template.template_id},
        )
        return template

    def promotion_candidates(self) -> list[dict[str, Any]]:
        """Custom proposals that sold, biggest first: the custom work worth putting on the shelf."""
        out = []
        for p in self.proposals():
            if not p.request_id:
                continue
            sold = self._sold(p)
            if sold["booked_total"] is None:
                continue
            out.append({"proposal_id": p.proposal_id, "name": p.name, "promoted_to": p.promoted_to, **sold})
        return sorted(out, key=lambda c: c["booked_total"], reverse=True)

    def _sold(self, proposal: Proposal) -> dict[str, Any]:
        booking = self.booking(proposal.booking_id) if proposal.booking_id else None
        booked = booking is not None and booking.state == BookingState.BOOKED
        return {
            "stage": proposal.stage.value,
            "booked_total": booking.total if booked else None,
            "currency": booking.commitment.currency if booked else None,
        }

    def retire(self, template_id: str, actor: str) -> Template:
        template = self.template(template_id).model_copy(update={"retired": True, "updated_at": self.clock()})
        with self.storage.transaction():
            self._save_template(template, self.line_codes(template_id))
            self.log(template_id, "template.retired", actor)
        return template

    def template(self, template_id: str) -> Template:
        body = self.storage.get(TEMPLATES, template_id)
        if body is None:
            raise NotFound(f"template {template_id} not found")
        return self._hydrate(body)

    def price_access(self, template_id: str) -> PriceAccess:
        """Read on its own, since every look at a proposal asks for it."""
        return (self.storage.get(TEMPLATES, template_id) or {}).get("price_access", "open")

    def templates(self, include_retired: bool = False) -> list[Template]:
        """The proposals in the book. One made to answer a request is that buyer's alone, and not here."""
        items = [self._hydrate(b) for b in self.storage.list(TEMPLATES) if not b.get("request_id")]
        return [t for t in items if include_retired or not t.retired]

    # --- issued proposals --------------------------------------------------

    def create(self, proposal: Proposal, actor: str, data: dict[str, Any] | None = None) -> Proposal:
        proposal.stage = advance(None, "proposal.issued")  # type: ignore[assignment]
        with self.storage.transaction():
            self.storage.put(PROPOSALS, proposal.proposal_id, _dump(proposal))
            self.log(
                proposal.proposal_id,
                "proposal.issued",
                actor,
                {
                    "template_id": proposal.template_id,
                    "audience": proposal.audience.model_dump(),
                    **(data or {}),
                },
            )
        return proposal

    def record(
        self, proposal: Proposal, kind: str, actor: str, data: dict[str, Any] | None = None
    ) -> Proposal:
        """Apply one event to a proposal: check the transition, save, log."""
        stage = advance(proposal.stage, kind)
        updated = proposal.model_copy(update={"stage": stage, "updated_at": self.clock()})
        with self.storage.transaction():
            self._keep_replaced(updated)
            self.storage.put(PROPOSALS, updated.proposal_id, _dump(updated))
            self.log(updated.proposal_id, kind, actor, data)
        return updated

    def save(self, proposal: Proposal) -> None:
        with self.storage.transaction():
            self._keep_replaced(proposal)
            self.storage.put(PROPOSALS, proposal.proposal_id, _dump(proposal))

    def _keep_replaced(self, proposal: Proposal) -> None:
        """Spec §4.1.2: a frozen version stays retrievable. When a save starts a new version, the one it
        replaces is kept as it stood, and never written again."""
        before = self.storage.get(PROPOSALS, proposal.proposal_id)
        if before is not None and before.get("version", 1) < proposal.version:
            self.storage.insert(VERSIONS, f"{proposal.proposal_id}@{before.get('version', 1)}", before)

    def proposal_version(self, proposal_id: str, version: int) -> Proposal:
        """One version of a proposal: the current one, or an earlier one as it stood when it was replaced."""
        current = self.proposal(proposal_id)
        if version == current.version:
            return current
        body = (
            self.storage.get(VERSIONS, f"{proposal_id}@{version}") if 0 < version < current.version else None
        )
        if body is None:
            earlier = ", and versions replaced before this store kept them are not on record"
            raise NotFound(
                f"proposal {proposal_id} has no version {version}; it is at version {current.version}"
                + (earlier if version < current.version else ""),
                version=current.version,
            )
        return Proposal.model_validate(body)

    def proposal(self, proposal_id: str) -> Proposal:
        body = self.storage.get(PROPOSALS, proposal_id)
        if body is None:
            raise NotFound(f"proposal {proposal_id} not found")
        return self._current(Proposal.model_validate(body))

    def proposals(
        self,
        audience: Audience | None = None,
        template_id: str | None = None,
        stage: Stage | None = None,
    ) -> list[Proposal]:
        where: dict[str, Any] = {}
        if audience:
            where = {"audience__kind": audience.kind.value, "audience__id": audience.id}
        if template_id:
            where["template_id"] = template_id
        items = [self._current(Proposal.model_validate(b)) for b in self.storage.list(PROPOSALS, **where)]
        if stage:
            items = [p for p in items if p.stage == stage]
        return items

    def _current(self, proposal: Proposal) -> Proposal:
        stage = effective_stage(proposal, self.clock())
        return proposal if stage == proposal.stage else proposal.model_copy(update={"stage": stage})

    # --- bookings ----------------------------------------------------------

    def save_booking(self, booking: Booking) -> None:
        self.storage.put(BOOKINGS, booking.booking_id, _dump(booking))

    def booking(self, booking_id: str) -> Booking:
        body = self.storage.get(BOOKINGS, booking_id)
        if body is None:
            raise NotFound(f"booking {booking_id} not found")
        return Booking.model_validate(body)

    def keep_agreed(self, booking: Booking, version: int) -> None:
        """Keep the order as agreed at this version, before a change replaces it. Never written again."""
        self.storage.insert(AGREED, f"{booking.proposal_id}@{version}", _dump(booking))

    def booking_at(self, proposal: Proposal) -> Booking | None:
        """The order under this version of a proposal: what the buyer agreed to then, not since."""
        if not proposal.booking_id:
            return None
        kept = self.storage.get(AGREED, f"{proposal.proposal_id}@{proposal.version}")
        return Booking.model_validate(kept) if kept else self.booking(proposal.booking_id)

    def booking_by_key(self, idempotency_key: str) -> Booking | None:
        rows = self.storage.list(BOOKINGS, idempotency_key=idempotency_key)
        return Booking.model_validate(rows[0]) if rows else None

    def bookings(self, state: BookingState | None = None) -> list[Booking]:
        where = {"state": state.value} if state else {}
        return [Booking.model_validate(b) for b in self.storage.list(BOOKINGS, **where)]

    def used_units(self, template_id: str, line_item_id: str, exclude_proposal: str | None = None) -> int:
        """Units reserved against one line's pool right now (see `Usage`)."""
        return Usage(self, exclude_proposal).units(template_id, line_item_id)

    # --- win/loss from demand routes ------------------------------------------

    def record_win_loss(self, route_id: str, report: WinLoss, actor: str) -> dict[str, str]:
        """Keep a route's auction figures for one deal and period. Sending the same period again
        replaces it, so a route can resend without double counting. A route only reports on deals
        it carries."""
        found = next(
            (
                (b, bl)
                for b in self.bookings()
                for bl in b.lines
                if bl.deal_id and bl.deal_id == report.deal_id
            ),
            None,
        )
        proposal = self.proposal(found[0].proposal_id) if found else None
        carried = proposal and (proposal.audience.id if proposal.audience.kind == "route" else proposal.via)
        if proposal is None or carried != route_id:
            raise NotFound(f"deal {report.deal_id} is not one this route carries")
        booking, line = found  # type: ignore[misc]
        figures = report.model_dump(mode="json", exclude={"type"})
        key = f"{report.deal_id}:{report.period_start.isoformat()}:{report.period_end.isoformat()}"
        with self.storage.transaction():
            self.storage.put(
                WIN_LOSS,
                key,
                {
                    **figures,
                    "proposal_id": proposal.proposal_id,
                    "booking_id": booking.booking_id,
                    "line_item_id": line.line_item_id,
                    "route_id": route_id,
                    "received_at": self.clock().isoformat(),
                },
            )
            self.log(proposal.proposal_id, "deal.win_loss", actor, figures)
        return {"proposal_id": proposal.proposal_id, "line_item_id": line.line_item_id}

    def win_loss(self, proposal_id: str) -> dict[str, dict[str, Any]]:
        """Per line: totals across every reported period, the win rate and why auctions were lost."""
        out: dict[str, dict[str, Any]] = {}
        rows = sorted(self.storage.list(WIN_LOSS, proposal_id=proposal_id), key=lambda r: r["period_start"])
        for r in rows:
            t = out.setdefault(
                r["line_item_id"],
                {"deal_id": r["deal_id"], "periods": 0, "bids": 0, "wins": 0, "impressions": 0, "spend": 0.0,
                 "loss_reasons": {}, "from": r["period_start"], "to": r["period_end"]},
            )  # fmt: skip
            t["periods"] += 1
            for k in ("bids", "wins", "impressions"):
                t[k] += r.get(k) or 0
            t["spend"] = round(t["spend"] + (r.get("spend") or 0), 2)
            for reason, n in (r.get("loss_reasons") or {}).items():
                t["loss_reasons"][reason] = t["loss_reasons"].get(reason, 0) + n
            t["to"] = max(t["to"], r["period_end"])
        for t in out.values():
            t["win_rate"] = round(t["wins"] / t["bids"], 4) if t["bids"] else None
            t["loss_reasons"] = dict(sorted(t["loss_reasons"].items(), key=lambda kv: (-kv[1], kv[0])))
        return out

    # --- inventory pools -----------------------------------------------------

    def pool_id(self, template_id: str, line_item_id: str) -> str:
        """The line item whose stock a line sells from: the one it shares with, or itself."""
        line_id = self.library.key(template_id, line_item_id)
        body = self.storage.get(LINES, line_id)
        return ((body or {}).get("item") or {}).get("capacity_pool") or line_id

    def stored_bookings(self) -> list[dict[str, Any]]:
        return self.storage.list(BOOKINGS)

    # --- holds ---------------------------------------------------------------

    def save_hold(self, hold: Hold) -> None:
        self.storage.put(HOLDS, hold.hold_id, _dump(hold))

    def hold(self, hold_id: str) -> Hold:
        body = self.storage.get(HOLDS, hold_id)
        if body is None:
            raise NotFound(f"hold {hold_id} not found")
        return self._hold_now(Hold.model_validate(body))

    def holds(self, proposal_id: str | None = None, template_id: str | None = None) -> list[Hold]:
        where = {k: v for k, v in (("proposal_id", proposal_id), ("template_id", template_id)) if v}
        return [self._hold_now(Hold.model_validate(b)) for b in self.storage.list(HOLDS, **where)]

    def _hold_now(self, hold: Hold) -> Hold:
        """A held hold past its expiry reads as expired; nothing needs to sweep it."""
        if hold.state == HoldState.HELD and hold.hold_expires_at and self.clock() > hold.hold_expires_at:
            return hold.model_copy(update={"state": HoldState.EXPIRED, "closed_at": hold.hold_expires_at})
        return hold

    # --- events ------------------------------------------------------------

    def keep_signed(self, booking: Booking, signed: dict[str, Any]) -> None:
        """Keep the message a buyer signed to agree to an order. The first one stands."""
        self.storage.insert(SIGNED, booking.booking_id, {**signed, "at": self.clock().isoformat()})

    def signed(self, booking_id: str) -> dict[str, Any] | None:
        return self.storage.get(SIGNED, booking_id)

    def log(self, subject: str, kind: str, actor: str, data: dict[str, Any] | None = None) -> Event:
        event = Event(
            event_id=new_id("evt"), subject=subject, kind=kind, actor=actor, data=data or {}, at=self.clock()
        )
        event.seq = self.storage.append_event(event.model_dump())
        return event

    def events(self, subject: str | None = None, limit: int = 500) -> list[Event]:
        return [Event.model_validate(e) for e in self.storage.events(subject, limit)]


def _dump(model: Any) -> dict[str, Any]:
    return model.model_dump(mode="json")


def _still_applies(line: LineItem, kept: set[str]) -> dict[str, Any]:
    """A service promoted without every line it applied to names only the ones that came along."""
    if line.service is None:
        return {}
    applies = [x for x in line.service.applies_to if x in kept]
    if not applies:
        raise Invalid(f"{line.line_item_id} is a service for lines that are not being promoted")
    return {"service": {**line.service.model_dump(exclude_none=True), "applies_to": applies}}


def _shelf_line(line: LineItem, pricing: str) -> dict[str, Any]:
    """A sold line as a template line: the agreed rate as the list rate (or the list rate kept),
    with the dates and values that belonged to that one flight removed."""
    body = line.model_dump(mode="json", exclude_none=True)
    (body.get("creative_delivery") or {}).pop("due", None)
    entries = []
    for p in body["pricing"]:
        agreed = p.pop("agreed_rate", None)
        p.pop("price_valid_until", None)
        if pricing == "agreed" and agreed is not None:
            p["gross_rate"] = agreed
        entries.append(p)
    body["pricing"] = entries
    for place in (body, body.get(line.channel)):
        for sel in place.values() if isinstance(place, dict) else ():
            if isinstance(sel, dict) and sel.get("available_from"):
                _drop_written(sel)
    return body


def _drop_written(sel: dict[str, Any]) -> None:
    """Take out the entries the buyer's picks wrote onto the line. The collection still offers them, at
    its own price and to the buyers it names."""
    catalog = sel["available_from"]["catalog"]
    written = {
        o["id"]
        for o in sel.get("available") or []
        if isinstance(o, dict) and (o.get("source") or {}).get("catalog") == catalog
    }
    sel["available"] = [o for o in sel.get("available") or [] if option_id(o) not in written]
    sel["pricing"] = {k: v for k, v in (sel.get("pricing") or {}).items() if k not in written}
