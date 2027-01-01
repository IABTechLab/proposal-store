"""Execution Gateway: checks, prices, books exactly once, reports.

Everything that moves money happens here, deterministically:

* `check` runs before a proposal is issued (floors, inventory, market policy).
* `counter` answers a rate ask by rule (or by the Agent module, within floors).
* `accept` re-checks entitlement and the buyer's account, reserves inventory
  shared by every copy of the template, and books once per idempotency key.
* `approve` / `reject` are the human gate for bookings that need one.
* `refresh` pulls delivery from the execution adapter.
"""

from __future__ import annotations

import asyncio
import re
import secrets
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from ..adapters.base import (
    AccountAdapter,
    BookLine,
    BookRequest,
    DemandAdapter,
    NoOrder,
    NotSupported,
    NotYet,
)
from ..adapters.router import ExecutionRouter
from ..config import Settings
from ..errors import AdapterError, Conflict, Forbidden, Invalid, NotFound, StoreError
from ..models import (
    AssentEntry,
    Asset,
    AudienceKind,
    BookedLine,
    Booking,
    BookingState,
    BookingStep,
    Commitment,
    Counter,
    CreativeDelivery,
    Decline,
    Due,
    HistoryEntry,
    HistoryPath,
    Hold,
    HoldRequest,
    HoldState,
    LineItem,
    Metric,
    PolicyRule,
    Principal,
    Proposal,
    Route,
    Selectable,
    SelectRequest,
    Settable,
    Stage,
    SupplyRequest,
    SystemChange,
    Template,
    Unfinished,
    money,
    new_id,
    now,
)
from ..taxonomy import category_id
from . import exclusivity, packages, pricing
from .book import ProposalBook
from .composition import compose
from .hooks import (
    AgentModule,
    HookContext,
    HookRunner,
    SupplyDraft,
    SupplyLineDraft,
    clean_counter,
    describe_agent_error,
)
from .identity import ROUTES, Identity
from .lifecycle import can
from .recipient import recipient
from .usage import Usage
from .wire import composed, mechanism, takes_buyer_data
from .workflow import Workflow

POLICIES = "policies"
TRY_AGAIN = timedelta(minutes=5)  # how often a system that was not ready is asked again
GIVE_UP = timedelta(days=7)  # Google can take a week to have a forecast for new inventory


class ExecutionGateway:
    def __init__(
        self,
        book: ProposalBook,
        identity: Identity,
        execution: ExecutionRouter,
        workflow: Workflow,
        accounts: AccountAdapter,
        demand: dict[str, DemandAdapter],
        hooks: HookRunner,
        settings: Settings,
        agent: AgentModule | None = None,
        clock: Callable[[], datetime] = now,
    ) -> None:
        self.book = book
        self.identity = identity
        self.execution = execution
        self.workflow = workflow
        self.accounts = accounts
        self.demand = demand
        self.hooks = hooks
        self.settings = settings
        self.agent = agent
        self.clock = clock

    # --- checks ------------------------------------------------------------

    def policies(self) -> list[PolicyRule]:
        return [PolicyRule.model_validate(b) for b in self.book.storage.list(POLICIES)]

    def save_policy(self, rule: PolicyRule) -> PolicyRule:
        self.book.storage.put(POLICIES, rule.rule_id, rule.model_dump())
        return rule

    def remove_policy(self, rule_id: str) -> bool:
        return self.book.storage.delete(POLICIES, rule_id)

    def remaining(self, template_id: str, line: LineItem, exclude_proposal: str | None = None) -> int | None:
        """Units left of the line's pool, read fresh. For many lines at once, use one `Usage`."""
        return Usage(self.book, exclude_proposal).remaining(template_id, line)

    def check(
        self,
        template: Template,
        lines: list[LineItem],
        category: str | None = None,
        markets: dict[str, list[str]] | None = None,
        exclude_proposal: str | None = None,
    ) -> list[str]:
        """Problems that stop a draft from being issued or booked. Empty means it may go."""
        problems: list[str] = []
        held = {li.line_item_id for li in template.line_items}
        for line in lines:
            source = self.book.source(template.template_id, line.line_item_id)
            # A proposal already sent may still hold a line its template has since dropped.
            if source is None or not (line.line_item_id in held or exclude_proposal):
                problems.append(f"{line.line_item_id}: not a line on template {template.template_id}")
                continue
            for price in line.pricing:
                base = price.agreed_rate if price.agreed_rate is not None else price.gross_rate
                if price.min_rate is not None and base < price.min_rate:
                    problems.append(
                        f"{line.line_item_id}: {price.cost_method} rate {base:.2f} is below the floor "
                        f"{price.min_rate:.2f}"
                    )
            left = self.remaining(template.template_id, source, exclude_proposal)
            if left is not None and left <= 0:
                problems.append(f"{line.line_item_id}: sold out")
            if category and category_id(category) in line.prohibited_categories:
                problems.append(f"{line.line_item_id}: {category} is not taken by any property on this line")
            if category:
                problems += [
                    f"{line.line_item_id}: {category} is not allowed in {market}"
                    for market in _blocked_markets(
                        (markets or {}).get(line.line_item_id) or _declared_markets(line),
                        category,
                        self.policies(),
                    )
                ]
        return problems

    # --- buyer decisions ---------------------------------------------------

    async def counter(self, proposal: Proposal, principal: Principal, counter: Counter) -> Proposal:
        if not can(proposal.stage, "proposal.countered"):
            raise Conflict(f"proposal is {proposal.stage.value}; only open proposals take counters")
        rounds = self.settings.max_counter_rounds
        if rounds is not None and proposal.rounds >= rounds:
            raise Conflict(f"counter limit of {rounds} rounds reached")
        for lid in {a.line_item_id for a in [*counter.asks, *counter.metrics, *counter.materials_due]}:
            proposal.line(lid)
            if lid in proposal.withdrawn_lines:
                raise Invalid(f"{lid} has been withdrawn from this proposal")
        for m in counter.metrics:
            if _metric(proposal.line(m.line_item_id), m.metric) is None:
                raise Invalid(f"{m.line_item_id} does not commit to {m.metric}")

        paths = _paths(proposal, counter)
        history = [
            *proposal.negotiation_history,
            HistoryEntry(
                version=proposal.version,
                actor="buyer",
                action="requested",
                paths=paths,
                at=self.clock(),
                message=counter.note,
            ),
        ]
        proposal = proposal.model_copy(update={"negotiation_history": history, "rounds": proposal.rounds + 1})
        proposal = self.book.record(
            proposal,
            "proposal.countered",
            _actor(principal),
            counter.model_dump(mode="json"),
        )

        agent_answer = await self._agent_counter(proposal, counter)
        answer, rationale = agent_answer or (None, None)
        lines, held = [], []
        met = True
        for line in proposal.line_items:
            ask = next((a for a in counter.asks if a.line_item_id == line.line_item_id), None)
            if ask is None:
                lines.append(line)
                continue
            asked = (answer or {}).get(line.line_item_id, ask.gross_rate)
            new_rate = pricing.counter_rate(line, asked, ask.cost_method, self.settings.max_counter_discount)
            if new_rate > pricing.counter_rate(line, asked, ask.cost_method):
                held.append(line.line_item_id)
            met = met and new_rate == pricing.unit_money(ask.gross_rate)
            lines.append(_with_rate(line, line.price(ask.cost_method).pricing_id, new_rate))

        # Requestable fields: agreed by rule inside the seller's limits, countered at the limit beyond.
        metric_answers: dict[str, dict[str, float]] = {}
        materials_answers: dict[str, str] = {}
        for m in counter.metrics:
            i = next(n for n, li in enumerate(lines) if li.line_item_id == m.line_item_id)
            value, ok = _answer_metric(lines[i], m.metric, m.value)
            met = met and ok
            lines[i] = _with_metric(lines[i], m.metric, value)
            metric_answers.setdefault(m.line_item_id, {})[m.metric] = value
        for m in counter.materials_due:
            i = next(n for n, li in enumerate(lines) if li.line_item_id == m.line_item_id)
            due, ok = _answer_materials(lines[i], m.materials_due)
            met = met and ok
            delivery = lines[i].creative_delivery or CreativeDelivery(method="upload")
            lines[i] = lines[i].model_copy(
                update={"creative_delivery": delivery.model_copy(update={"due": due})}
            )
            materials_answers[m.line_item_id] = _say_due(due)

        version = proposal.version + 1
        history = [
            *proposal.negotiation_history,
            HistoryEntry(
                version=version,
                actor="seller",
                action="granted" if met else "countered",
                paths=paths,
                at=self.clock(),
            ),
        ]
        proposal = proposal.model_copy(
            update={
                "line_items": lines,
                "version": version,
                "negotiation_history": history,
            }
        )
        return self.book.record(
            proposal,
            "proposal.revised",
            "seller:" + ("agent" if answer else "rule"),
            {
                "rates": {
                    a.line_item_id: pricing.rate(proposal.line(a.line_item_id), a.cost_method)
                    for a in counter.asks
                },
                "metrics": metric_answers,
                "materials_due": materials_answers,
                "met": met,
                # both are for the seller: a buyer that knew the limit would ask down to it
                **({"rationale": rationale} if rationale else {}),
                **({"held_by_limit": held} if held else {}),
            },
        )

    async def _agent_counter(
        self, proposal: Proposal, counter: Counter
    ) -> tuple[dict[str, float], str | None] | None:
        """The agent's answer, or None for the core rule. A failing or slow agent is logged and
        skipped; the buyer still gets an answer."""
        if not self.agent or self.settings.agent_mode == "off":
            return None
        try:
            raw = await asyncio.wait_for(
                self.agent.counter(proposal, counter), timeout=self.settings.agent_timeout
            )
            return clean_counter(raw)
        except Exception as exc:  # an agent must never break a negotiation
            self.book.log(
                proposal.proposal_id,
                "agent.failed",
                f"agent:{self.agent.name}",
                {"error": describe_agent_error(exc)},
            )
            return None

    async def decline(self, proposal: Proposal, principal: Principal, decline: Decline) -> Proposal:
        history = [
            *proposal.negotiation_history,
            HistoryEntry(version=proposal.version, actor="buyer", action="declined", at=self.clock()),
        ]
        proposal = proposal.model_copy(update={"negotiation_history": history})
        proposal = self.book.record(
            proposal, "proposal.declined", _actor(principal), {"reason": decline.reason}
        )
        self.release_holds(proposal.proposal_id, _actor(principal), "declined")
        return proposal

    def terms(
        self, proposal: Proposal, commitment: Commitment
    ) -> tuple[list[str], list[LineItem], list[BookedLine], str]:
        """What a commitment would agree to: its lines, each priced, and their record_digest. Nothing is
        booked."""
        line_ids = commitment.line_item_ids or packages.core_lines(proposal)
        packages.check_whole(proposal, line_ids)
        lines = [proposal.line(lid) for lid in line_ids]
        for line in lines:
            check_flight(line, commitment.flight_start, commitment.flight_end)
        booked = self.price(
            proposal,
            line_ids,
            commitment.selections,
            commitment.settings,
            commitment.cost_methods,
            basis=commitment.basis,
            amount=commitment.amount,
            allocation=commitment.allocation,
        )
        for bl in booked:
            currency = proposal.line(bl.line_item_id).price(bl.pricing_id).currency
            if commitment.currency != currency:
                raise Invalid(f"{bl.line_item_id} is priced in {currency}, not {commitment.currency}")
        self._check_written(proposal, lines, commitment.selections)
        digest = self.digest(proposal, booked, commitment)
        if commitment.record_digest is not None and commitment.record_digest != digest:
            raise Conflict(
                "record_digest does not match what this commitment would agree to (spec §4.1.5)",
                reason="record_mismatch",
                record_digest=digest,
            )
        return line_ids, lines, booked, digest

    async def ready(self, proposal: Proposal, principal: Principal, commitment: Commitment) -> str:
        """Everything `accept` checks, with nothing booked. Returns the record_digest it would agree to. Run
        before a person is asked to approve, so nobody is asked about a deal that can't be made."""
        if not can(proposal.stage, "proposal.accepted"):
            raise Conflict(f"proposal is {proposal.stage.value}; it cannot be accepted")
        _, lines, booked, digest = await self._checked(proposal, principal, commitment)
        self._room(proposal, booked, lines)
        return digest

    def _room(self, proposal: Proposal, booked: list[BookedLine], lines: list[LineItem]) -> None:
        """Whether each line still has the units. The buyer's own hold on this proposal counts as theirs."""
        for bl, line in zip(booked, lines, strict=True):
            left = self.remaining(proposal.template_id, line, exclude_proposal=proposal.proposal_id)
            if left is not None and bl.units > left:
                raise Conflict(
                    f"{line.line_item_id}: only {left:,} units remain",
                    reason="unavailable",
                    line_item_id=line.line_item_id,
                    remaining=left,
                )

    async def _checked(
        self, proposal: Proposal, principal: Principal, commitment: Commitment
    ) -> tuple[Template, list[LineItem], list[BookedLine], str]:
        if self.clock() < proposal.valid_from:
            raise Conflict("the offer window has not opened yet")
        if proposal.advertiser and principal.acting_for not in (None, proposal.advertiser):
            raise Conflict(
                f"this proposal was issued for {proposal.advertiser}, not {principal.acting_for}; "
                "ask the seller for one of its own",
                reason="advertiser_mismatch",
            )
        if proposal.audience.kind == AudienceKind.BUYER and not recipient(
            self.book, self.identity, proposal
        ).get("advertiser"):
            # §5.5.2: issued_to.advertiser is set before a line item is agreed. issued_to never changes, so
            # the seller issues a copy that names the advertiser.
            raise Conflict(
                "this proposal does not name the advertiser it is for, so it cannot be agreed; "
                "ask the seller to issue it again for your advertiser",
                reason="advertiser_required",
            )
        if commitment.version is not None and commitment.version != proposal.version:
            # A commitment names the current version (spec §4.1.2).
            raise Conflict(
                f"this commit is for version {commitment.version}; "
                f"the proposal is now version {proposal.version}",
                reason="stale_version",
                version=proposal.version,
            )
        template = self.book.template(proposal.template_id)
        _, lines, booked, digest = self.terms(proposal, commitment)
        total = pricing.money_sum(b.amount for b in booked)

        packages.check_unlocks(proposal, booked)
        below = packages.minimum_problem(proposal, booked)
        if below:
            raise Invalid(below, reason="below_minimum", problems=[below])
        problems = self.check(
            template,
            lines,
            commitment.category,
            markets={b.line_item_id: geo_codes(b.settings.get("geo")) for b in booked},
            exclude_proposal=proposal.proposal_id,
        )
        if problems:
            raise Invalid("the booking does not pass the gateway's checks", problems=problems)
        if principal.kind == "buyer":
            buyer = self.identity.buyer(principal.id)
            account = await self.accounts.account(buyer)
            if account is None or not account.msa_signed:
                raise Forbidden(f"{buyer.name} has no signed MSA on file")
            if account.credit_available is not None and account.credit_available < total:
                raise Forbidden(
                    f"{buyer.name} has {account.credit_available:,.2f} credit available; "
                    f"this booking needs {total:,.2f}"
                )

        return template, lines, booked, digest

    async def accept(self, proposal: Proposal, principal: Principal, commitment: Commitment) -> Booking:
        existing = self.book.booking_by_key(commitment.idempotency_key)
        if existing:
            if existing.proposal_id != proposal.proposal_id:
                raise Conflict("idempotency_key was already used for a different proposal")
            return existing

        at = self.clock()
        if not can(proposal.stage, "proposal.accepted"):
            raise Conflict(f"proposal is {proposal.stage.value}; it cannot be accepted")
        if proposal.booking_id:
            await self._let_go(self.book.booking(proposal.booking_id), proposal)
        template, lines, booked, digest = await self._checked(proposal, principal, commitment)
        line_ids = [li.line_item_id for li in lines]
        total = pricing.money_sum(b.amount for b in booked)
        buyer = self.identity.buyer(principal.id) if principal.kind == "buyer" else None

        steps = self.workflow.plan(total, must_approve=template.approval_required)
        needs_approval = bool(steps) and steps[0].kind == "approval"
        if needs_approval:
            steps = [_timed(steps[0], at), *steps[1:]]
        booking = Booking(
            booking_id=new_id("bkg"),
            proposal_id=proposal.proposal_id,
            template_id=proposal.template_id,
            buyer_id=principal.id,
            acting_for=principal.acting_for or proposal.advertiser,
            idempotency_key=commitment.idempotency_key,
            state=BookingState.PENDING_APPROVAL if needs_approval else BookingState.BOOKING,
            commitment=commitment,
            lines=booked,
            total=total,
            correlation_id=f"{proposal.proposal_id}/{commitment.idempotency_key}",
            record_digest=digest,
            issued_to=recipient(self.book, self.identity, proposal),
            steps=steps,
            created_at=at,
            updated_at=at,
        )
        with self.book.storage.transaction():
            now = self.book.proposal(proposal.proposal_id)
            if (now.stage, now.version, now.withdrawn_lines) != (
                proposal.stage,
                proposal.version,
                proposal.withdrawn_lines,
            ):  # the seller changed it or took it back while the account was looked up
                raise Conflict(
                    f"the proposal changed while you were accepting it; it is now {now.stage.value}, "
                    f"version {now.version}",
                    reason="stale_version",
                    version=now.version,
                )
            # Re-read inside the write lock: two copies of one template may race for the same pool.
            # The buyer's own hold on this proposal counts as theirs to book.
            self._room(proposal, booked, lines)
            exclusivity.check(self.book, booking)
            if not self.book.storage.insert(
                "idempotency", commitment.idempotency_key, {"booking_id": booking.booking_id}
            ):
                raise Conflict("idempotency_key is already in use")
            self.book.save_booking(booking)
            for hold in self.book.holds(proposal_id=proposal.proposal_id):
                if hold.active(at):  # the booking's reservation takes over from a hold on its lines
                    taken = not hold.lines.keys().isdisjoint(line_ids)
                    state = HoldState.CONVERTED if taken else HoldState.RELEASED
                    self.book.save_hold(hold.model_copy(update={"state": state, "closed_at": at}))
                    self.book.log(
                        proposal.proposal_id,
                        f"hold.{state.value}",
                        "gateway",
                        {"hold_id": hold.hold_id, "booking_id": booking.booking_id},
                    )
            proposal = proposal.model_copy(
                update={
                    "assent": [*proposal.assent, self._assent("commitment", proposal, booking)],
                    "booking_id": booking.booking_id,
                }
            )
            proposal = self.book.record(
                proposal,
                "proposal.accepted",
                _actor(principal),
                {"booking_id": booking.booking_id, "total": total},
            )
            if needs_approval:
                self.book.record(
                    proposal,
                    "booking.pending_approval",
                    "gateway",
                    {"booking_id": booking.booking_id, "total": total, "step": steps[0].name},
                )

        if needs_approval:
            return booking
        return await self._commit(booking, proposal, buyer)

    def price(
        self,
        proposal: Proposal,
        line_ids: list[str],
        selections: dict[str, dict[str, list[str]]] | None = None,
        settings: dict[str, dict[str, Any]] | None = None,
        cost_methods: dict[str, str] | None = None,
        basis: str = "spend",
        amount: float | None = None,
        allocation: dict[str, float] | None = None,
    ) -> list[BookedLine]:
        """Resolve the buyer's composition per line and, given an amount, its units and spend.

        Raises Invalid with every problem at once, so a buyer can fix a whole commitment in one go.
        """
        selections, settings, cost_methods = selections or {}, settings or {}, cost_methods or {}
        stray = (set(selections) | set(settings) | set(cost_methods)) - set(line_ids)
        if stray:
            raise Invalid(f"choices given for line items not in this commitment: {sorted(stray)}")
        at = self.clock()
        unknown = {
            lid: key
            for lid, key in cost_methods.items()
            if key not in {k for p in proposal.line(lid).pricing for k in (p.pricing_id, p.cost_method)}
        }
        if unknown:  # §4.1.8: named apart from other problems, so a buyer knows to read the pricing again
            names = ", ".join(f"{lid} has no price {key!r}" for lid, key in unknown.items())
            raise Invalid(names, reason="unknown_pricing_id", unknown=unknown)
        comps = [
            compose(
                self._resolved(proposal, proposal.line(lid), selections.get(lid)),
                selections.get(lid),
                settings.get(lid),
                cost_methods.get(lid),
            )
            for lid in line_ids
        ]
        problems = [
            f"{lid} has been withdrawn from this proposal"
            for lid in line_ids
            if lid in proposal.withdrawn_lines
        ]
        problems += [p for c in comps for p in c.problems]
        if problems:
            raise Invalid("the choices do not fit what this proposal offers", problems=problems)
        for comp in comps:
            until = proposal.line(comp.line_item_id).price(comp.pricing_id).price_valid_until
            if until and at > until:
                raise Conflict(f"{comp.line_item_id}: the quoted price expired at {until.isoformat()}")

        shares: dict[str, float] = {}
        # A service line has one price (§5.1.2), so it takes that and the rest splits across the media.
        fixed = {
            c.line_item_id: money(c.agreed_rate + c.fees)
            for c in comps
            if proposal.line(c.line_item_id).channel == "service"
            and c.cost_method == "FLAT"
            and not (allocation or {}).get(c.line_item_id)
        }
        if amount is not None:
            media = [lid for lid in line_ids if lid not in fixed]
            left = amount if basis == "units" else money(amount - sum(fixed.values()))
            if left < 0 or (media and left <= 0):
                raise Invalid(f"{amount:,.2f} does not cover the services in this commitment")
            split = {k: v for k, v in (allocation or {}).items() if k not in fixed} or None
            shares = pricing.split(basis, left, split, media) if media else {}
        out: list[BookedLine] = []
        for comp in comps:
            line = proposal.line(comp.line_item_id)
            spend, units = 0.0, 0
            if amount is not None and comp.line_item_id in fixed:
                spend, units = fixed[comp.line_item_id], 1
            elif amount is not None:
                share = shares[comp.line_item_id]
                if basis == "units":
                    units = int(share)
                    spend = money(
                        pricing.spend_for_units(comp.cost_method, comp.agreed_rate, units) + comp.fees
                    )
                else:
                    spend = share
                    if spend <= comp.fees:
                        raise Invalid(
                            f"{comp.line_item_id}: {spend:,.2f} does not cover the {comp.fees:,.2f} in fees"
                        )
                    units = pricing.units_for_spend(comp.cost_method, comp.agreed_rate, spend - comp.fees)
                check_bounds(line, comp.pricing_id, spend, units)
            out.append(
                BookedLine(
                    line_item_id=comp.line_item_id,
                    amount=spend,
                    units=units,
                    agreed_rate=comp.agreed_rate,
                    cost_method=comp.cost_method,
                    pricing_id=comp.pricing_id,
                    fees=comp.fees,
                    selections=comp.selections,
                    settings=comp.settings,
                    addressable_scale=comp.addressable_scale,
                    deal_id="" if _service(line) else self._deal_id(),
                )
            )
        return out

    def quote(self, proposal: Proposal, request: Any) -> dict[str, Any]:
        """Price a composition without committing to it. Nothing is reserved."""
        line_ids = request.line_item_ids or packages.core_lines(proposal)
        lines = self.price(
            proposal,
            line_ids,
            request.selections,
            request.settings,
            request.cost_methods,
            basis=request.basis,
            amount=request.amount,
            allocation=request.allocation,
        )
        return {
            "proposal_id": proposal.proposal_id,
            "version": proposal.version,
            "total": pricing.money_sum(b.amount for b in lines) if request.amount is not None else None,
            "lines": [
                {
                    "line_item_id": b.line_item_id,
                    "cost_method": b.cost_method,
                    "pricing_id": b.pricing_id,
                    "currency": proposal.line(b.line_item_id).price(b.pricing_id).currency,
                    "base_rate": pricing.rate(proposal.line(b.line_item_id), b.pricing_id),
                    "agreed_rate": b.agreed_rate,
                    "fees": b.fees,
                    "selections": b.selections,
                    "settings": b.settings,
                    "addressable_scale": b.addressable_scale,
                    **({"amount": b.amount, "units": b.units} if request.amount is not None else {}),
                }
                for b in lines
            ],
        }

    def select(self, proposal: Proposal, principal: Principal, request: SelectRequest) -> Proposal:
        """Write the buyer's picks into `selected[]`, and those from a collection out in full, as the
        proposal's next version (spec §2.2, §3.1). Nothing new to write leaves the version as it is."""
        if not can(proposal.stage, "proposal.accepted"):
            raise Conflict(f"proposal is {proposal.stage.value}; only open proposals take picks")
        self.price(proposal, list(request.selections), request.selections)  # every pick is one on offer
        lines, paths = [], []
        for line in proposal.line_items:
            picked = request.selections.get(line.line_item_id) or {}
            new = self._resolved(proposal, line, picked) if picked else line
            for field, ids in picked.items():
                was, now_ = line.selectable(field), new.selectable(field)
                assert was is not None and now_ is not None  # priced above
                now_ = now_.picking(ids)
                new = new.with_field(field, now_)
                at = f"/{field}" if field in LineItem.model_fields else f"/{line.channel}/{field}"
                paths += [
                    HistoryPath(line_item_id=line.line_item_id, pointer=f"{at}/{key}")
                    for key in ("available", "selected")
                    if getattr(was, key) != getattr(now_, key)
                ]
            lines.append(new)
        if not paths:
            return proposal
        version = proposal.version + 1
        written = HistoryEntry(
            version=version, actor="seller", action="granted", paths=paths, at=self.clock()
        )
        history = [*proposal.negotiation_history, written]
        return self.book.record(
            proposal.model_copy(
                update={"line_items": lines, "version": version, "negotiation_history": history}
            ),
            "options.written",
            _actor(principal),
            {"version": version, "selections": request.selections},
        )

    def _check_written(
        self, proposal: Proposal, lines: list[LineItem], selections: dict[str, dict[str, list[str]]]
    ) -> None:
        """Spec §2.2: a commitment names entries the version it commits to carries in full."""
        catalog = self.book.catalog
        if catalog is None:
            return
        found = {
            li.line_item_id: catalog.unwritten(li, (selections or {}).get(li.line_item_id)) for li in lines
        }
        missing = {lid: ids for lid, ids in found.items() if ids}
        if missing:
            raise Conflict(
                f"version {proposal.version} does not write these picks out in full; "
                "select them first, then accept the version that returns",
                reason="record_mismatch",
                version=proposal.version,
                unwritten=missing,
            )

    # --- holds (spec §5.6.2) ------------------------------------------------

    async def hold(self, proposal: Proposal, principal: Principal, request: HoldRequest) -> Hold:
        """Hold inventory for a composition. Granted by rule when the line offers holds and has room."""
        if proposal.stage not in (Stage.OPEN, Stage.NEGOTIATING):
            raise Conflict(f"proposal is {proposal.stage.value}; only open proposals can be held")
        if proposal.audience.kind == AudienceKind.ROUTE:  # §5.1.3
            raise Conflict("a proposal issued to a route carries no holds", reason="not_offered")
        at = self.clock()
        line_ids = request.line_item_ids or packages.core_lines(proposal)
        packages.check_whole(proposal, line_ids)  # holds on a whole proposal apply to the core lines together
        # A service reserves nothing, so it is held with the lines it applies to.
        terms = {lid: proposal.line(lid).hold_terms for lid in line_ids if not _service(proposal.line(lid))}
        closed = [lid for lid, t in terms.items() if t is None or not t.available]
        if closed or not terms:
            raise Conflict(f"holds are not offered on {', '.join(closed or line_ids)}", reason="not_offered")
        if (request.flight_start is None) != (request.flight_end is None):
            raise Invalid("give both flight_start and flight_end, or neither")
        if request.flight_start and request.flight_end:
            for lid in line_ids:
                check_flight(proposal.line(lid), request.flight_start, request.flight_end)
        scope = "proposal" if proposal.sold_as.mode == "whole" else "line_item"
        booked = self.price(
            proposal,
            line_ids,
            request.selections,
            request.settings,
            request.cost_methods,
            basis=request.basis,
            amount=request.amount,
            allocation=request.allocation,
        )
        packages.check_unlocks(proposal, booked)
        offered = [t for t in terms.values() if t]
        duration = min(_duration(t.duration or DEFAULT_HOLD) for t in offered)
        rates = [proposal.line(b.line_item_id).price(b.pricing_id).price_valid_until for b in booked]
        latest = min([proposal.valid_until, *(u for u in rates if u)])
        expires = min(at + duration, latest)
        digest = self.digest(proposal, booked, request)
        hold = Hold(
            hold_id=new_id("hold"),
            proposal_id=proposal.proposal_id,
            template_id=proposal.template_id,
            buyer_id=principal.id,
            scope=scope,
            state=HoldState.HELD,
            lines={b.line_item_id: b.units for b in booked},
            requested_at=at,
            hold_expires_at=expires,
            version=proposal.version,
            record_digest=digest,
        )
        with self.book.storage.transaction():
            # Read inside the write lock, so a hold released meanwhile is not written back as held.
            current = [h for h in self.book.holds(proposal_id=proposal.proposal_id) if h.active(at)]
            same = next((h for h in current if h.record_digest == digest), None)
            if same:  # the same request again asks to extend the hold; it never starts a second one (§5.1.3)
                longest = [same.requested_at + _duration(t.max_total) for t in offered if t.max_total]
                until = min([expires, *longest])
                return self._extend(same, until, principal) if all(t.extendable for t in offered) else same
            replaced = [h for h in current if not h.lines.keys().isdisjoint(line_ids)]
            apart = sorted({lid for h in replaced for lid in h.lines} - set(line_ids))
            if apart:
                raise Conflict(
                    f"{', '.join(apart)} is held together with these lines; release that hold first"
                )
            # A different composition takes the place of the current hold. If there is no room for it, the
            # transaction is undone and the current hold stands.
            for h in replaced:
                self._release(h, at, _actor(principal), "replaced by another hold")
            for b in booked:
                left = self.remaining(proposal.template_id, proposal.line(b.line_item_id))
                if left is not None and b.units > left:
                    raise Conflict(
                        f"{b.line_item_id}: only {left:,} units remain to hold",
                        reason="unavailable",
                        remaining=left,
                    )
            self.book.save_hold(hold)
            self.book.log(
                proposal.proposal_id,
                "hold.requested",
                _actor(principal),
                {"hold_id": hold.hold_id, "lines": hold.lines},
            )
            self.book.log(
                proposal.proposal_id,
                "hold.granted",
                "seller:rule",
                {"hold_id": hold.hold_id, "hold_expires_at": expires.isoformat()},
            )
        return hold

    def _extend(self, hold: Hold, until: datetime, principal: Principal) -> Hold:
        if hold.hold_expires_at is None or until <= hold.hold_expires_at:
            return hold
        with self.book.storage.transaction():
            hold = hold.model_copy(update={"hold_expires_at": until})
            self.book.save_hold(hold)
            data = {"hold_id": hold.hold_id, "hold_expires_at": until.isoformat()}
            self.book.log(hold.proposal_id, "hold.extended", _actor(principal), data)
        return hold

    def _release(self, hold: Hold, at: datetime, actor: str, reason: str | None) -> Hold:
        hold = hold.model_copy(update={"state": HoldState.RELEASED, "closed_at": at, "reason": reason})
        self.book.save_hold(hold)
        data = {"hold_id": hold.hold_id, "reason": reason}
        self.book.log(hold.proposal_id, "hold.released", actor, data)
        return hold

    def release_holds(
        self,
        proposal_id: str,
        actor: str,
        reason: str | None = None,
        hold_id: str | None = None,
        line_item_id: str | None = None,
    ) -> list[Hold]:
        """Let go of a proposal's holds: all of them, one by its id, or the one on a line."""
        at = self.clock()
        with self.book.storage.transaction():
            return [
                self._release(h, at, actor, reason)
                for h in self.book.holds(proposal_id=proposal_id)
                if h.active(at)
                and hold_id in (None, h.hold_id)
                and (line_item_id is None or line_item_id in h.lines)
            ]

    # --- what the buyer supplies after accepting (spec §5.3, §5.4) ------------

    async def supply(self, proposal: Proposal, principal: Principal, request: SupplyRequest) -> Booking:
        """Take creative and audience data for booked lines. Every problem is reported at once.

        Modules see the call at the `supply` hook first (specs, reuse, approval by rule,
        clean-room matching); the core then checks what it always checks.
        """
        if not proposal.booking_id:
            raise Conflict("accept the proposal before supplying creative or audience data")
        booking = self.book.booking(proposal.booking_id)
        if not booking.reserves_inventory():
            raise Conflict(f"the booking is {booking.state.value}; there is nothing to supply creative for")
        at = self.clock()
        booked_by_id = {bl.line_item_id: bl for bl in booking.lines}
        drafts, problems = [], []
        for lid, supplied in request.lines.items():
            if lid not in booked_by_id:
                problems.append(f"{lid} is not part of this booking")
                continue
            line = self._resolved(proposal, proposal.line(lid), booked_by_id[lid].selections)
            delivery = line.creative_delivery
            due = due_at(delivery.due, booking.commitment.flight_start) if delivery else None
            assets = [
                Asset(
                    asset_id=a.asset_id or new_id("asset"),
                    format_ref=a.format_ref,
                    url_or_tag=a.url_or_tag or "",
                    submitted_at=at,
                    late=due is not None and at > due,
                    attributes=a.attributes(),
                )
                for a in supplied.assets
            ]
            drafts.append(
                SupplyLineDraft(
                    lid, line, booked_by_id[lid], assets, supplied.segments, supplied.suppression_list
                )
            )
        draft = SupplyDraft(proposal, booking, principal.id, drafts, problems)
        buyer = self.identity.buyer(principal.id) if principal.kind == "buyer" else None
        ctx = HookContext(
            template=self.book.template(proposal.template_id),
            buyer=buyer,
        )
        draft = await self.hooks.run("supply", draft, ctx)

        problems, events = list(draft.problems), [(k, d) for k, d in draft.notes]
        lines = dict(booked_by_id)
        for d in draft.lines:
            lid, allowed = d.line_item_id, _formats(d.line, d.booked)
            secure = bool(d.line.creative_delivery and d.line.creative_delivery.secure_required)
            assets = list(d.booked.assets)
            for asset in d.assets:
                if not asset.url_or_tag:
                    problems.append(
                        f"{lid}: {asset.asset_id} has no url_or_tag and is not an asset you sent before"
                    )
                    continue
                if allowed and asset.format_ref not in allowed:
                    bought = ", ".join(allowed)
                    problems.append(
                        f"{lid}: {asset.format_ref} is not a format bought on this line ({bought})"
                    )
                if secure and "http://" in asset.url_or_tag:
                    problems.append(f"{lid}: creative must be served over https")
                existing = next((x for x in assets if x.asset_id == asset.asset_id), None)
                if existing and existing.approval_status == "approved":
                    problems.append(
                        f"{lid}: {asset.asset_id} is already approved; send changes as a new asset"
                    )
                    continue
                if existing:
                    asset = asset.model_copy(update={"revision": existing.revision + 1})
                assets = [x for x in assets if x.asset_id != asset.asset_id] + [asset]
                events.append(
                    ("asset.submitted", {"line_item_id": lid, "asset_id": asset.asset_id, "late": asset.late})
                )
            update: dict[str, Any] = {"assets": assets}
            takes, terms = takes_buyer_data(d.line), d.line.ext.get("buyer_data") or {}
            if d.segments is not None:
                if not terms.get("segments_allowed", takes):
                    problems.append(f"{lid}: this line does not take buyer segments")
                update["segments"] = d.segments
                events.append(("audience.supplied", {"line_item_id": lid, "segments": len(d.segments)}))
            if d.suppression_list is not None:
                if not terms.get("suppression_allowed", takes):
                    problems.append(f"{lid}: this line does not take a suppression list")
                update["suppression_list"] = d.suppression_list
                events.append(("audience.supplied", {"line_item_id": lid, "suppression_list": True}))
            lines[lid] = d.booked.model_copy(update=update)
        if problems:
            raise Invalid("the supplied creative or data does not fit what was bought", problems=problems)
        before = booking
        booking = booking.model_copy(
            update={"lines": [lines[bl.line_item_id] for bl in booking.lines], "updated_at": at}
        )
        with self.book.storage.transaction():
            self.book.save_booking(booking)
            for kind, data in events:
                self.book.log(proposal.proposal_id, kind, _actor(principal), data)
        if booking.state == BookingState.BOOKED:
            booking = await self._traffic(booking)
            booking = await self._push_targeting(before, booking)
        return booking

    async def retarget(self, booking_id: str, actor: str) -> Booking:
        """Run the `book` hook again (e.g. after mapping an audience) and push changed targeting."""
        before = self.book.booking(booking_id)
        proposal = self.book.proposal(before.proposal_id)
        buyer = self.identity.buyer(before.buyer_id) if proposal.audience.kind == AudienceKind.BUYER else None
        booking = await self.hooks.run("book", before, self._book_ctx(proposal, buyer, before))
        self.book.save_booking(booking)
        self.book.log(proposal.proposal_id, "targeting.recomputed", actor, {"booking_id": booking_id})
        if booking.state == BookingState.BOOKED:
            booking = await self._push_targeting(before, booking, force=True)
        return booking

    def _book_ctx(self, proposal: Proposal, buyer: Any, booking: Booking) -> HookContext:
        picked = {bl.line_item_id: bl.selections for bl in booking.lines}
        return HookContext(
            template=self.book.template(proposal.template_id),
            buyer=buyer,
            extra={
                "lines": {
                    li.line_item_id: self._resolved(proposal, li, picked.get(li.line_item_id))
                    for li in proposal.line_items
                }
            },
        )

    async def _push_targeting(self, before: Booking, after: Booking, force: bool = False) -> Booking:
        """Send targeting to the ad server for lines whose audience activations changed."""
        old = {bl.line_item_id: bl.activations for bl in before.lines}
        changed = {
            bl.line_item_id: line_targeting(bl)
            for bl in after.lines
            if force or bl.activations != old.get(bl.line_item_id)
        }
        if not changed:
            return after
        try:
            await self.execution.update_targeting(after, changed)
        except NotSupported:
            return after
        except Exception as exc:  # noqa: BLE001 - the booking stands; the seller can push again
            message = exc.message if isinstance(exc, StoreError) else str(exc)
            self.book.log(after.proposal_id, "targeting.failed", "gateway", {"error": message})
            return after
        self.book.log(after.proposal_id, "targeting.updated", "gateway", {"lines": sorted(changed)})
        return after

    async def review_asset(
        self, booking_id: str, asset_id: str, approve: bool, actor: str, note: str | None = None
    ) -> Booking:
        """The seller's creative approval. Approved creative on a booked deal goes to the ad server."""
        booking = self.book.booking(booking_id)
        found = [(bl, a) for bl in booking.lines for a in bl.assets if a.asset_id == asset_id]
        if not found:
            raise NotFound(f"asset {asset_id} is not on booking {booking_id}")
        booked, asset = found[0]
        if asset.approval_status != "pending":
            raise Conflict(f"asset {asset_id} is already {asset.approval_status}")
        reviewed = asset.model_copy(
            update={"approval_status": "approved" if approve else "rejected", "review_note": note}
        )
        booking = _with_asset(booking, booked.line_item_id, reviewed).model_copy(
            update={"updated_at": self.clock()}
        )
        self.book.save_booking(booking)
        self.book.log(
            booking.proposal_id,
            "asset.approved" if approve else "asset.rejected",
            actor,
            {"line_item_id": booked.line_item_id, "asset_id": asset_id, "note": note},
        )
        if approve and booking.state == BookingState.BOOKED:
            booking = await self._traffic(booking)
        return booking

    async def _traffic(self, booking: Booking) -> Booking:
        """Send approved, not-yet-trafficked creative to the execution adapter."""
        ready = [
            {
                "line_item_id": bl.line_item_id,
                **a.model_dump(include={"asset_id", "format_ref", "url_or_tag"}),
            }
            for bl in booking.lines
            for a in bl.assets
            if a.approval_status == "approved" and a.trafficked_at is None
        ]
        if not ready:
            return booking
        try:
            refs = await self.execution.traffic(booking, ready)
        except Exception as exc:  # noqa: BLE001 - creative stays approved; the seller can retry
            message = exc.message if isinstance(exc, StoreError) else str(exc)
            self.book.log(booking.proposal_id, "asset.traffic_failed", "gateway", {"error": message})
            return booking
        at = self.clock()
        for c in ready:
            line = next(bl for bl in booking.lines if bl.line_item_id == c["line_item_id"])
            asset = next(a for a in line.assets if a.asset_id == c["asset_id"])
            booking = _with_asset(
                booking,
                line.line_item_id,
                asset.model_copy(update={"trafficked_at": at, "ad_server_ref": refs.get(asset.asset_id)}),
            )
        self.book.save_booking(booking)
        self.book.log(
            booking.proposal_id, "asset.trafficked", "gateway", {"assets": [c["asset_id"] for c in ready]}
        )
        return booking

    # --- human approval ----------------------------------------------------

    async def approve(self, booking_id: str, actor: str, step_id: str | None = None) -> Booking:
        """Pass the approval the booking waits for, then carry on to the next step. `step_id` names the
        approval the person saw, so a second click cannot pass the one after it."""
        if await self.expire(booking_id):
            raise Conflict("the time to approve this order ran out, so it was turned down")
        with self.book.storage.transaction():
            booking = self.book.booking(booking_id)
            if booking.state != BookingState.PENDING_APPROVAL:
                raise Conflict(f"booking is {booking.state.value}, not waiting for approval")
            step = booking.approval()
            if step_id is not None and (step is None or step.step_id != step_id):
                raise Conflict("that approval was already given")
            if step:
                booking = _with_step(booking, step.step_id, state="done", at=self.clock(), by=actor)
            else:  # accepted before bookings kept their steps
                rest = [s for s in self.workflow.plan(booking.total) if s.kind == "system"]
                booking = booking.model_copy(update={"steps": rest})
            booking = booking.model_copy(
                update={"state": BookingState.BOOKING, "approved_by": actor, "updated_at": self.clock()}
            )
            self.book.save_booking(booking)
            proposal = self.book.record(
                self.book.proposal(booking.proposal_id),
                "booking.approved",
                actor,
                {"booking_id": booking_id, **({"step": step.name} if step else {})},
            )
        return await self._commit(booking, proposal, self.buyer_of(booking, proposal))

    async def expire(self, booking_id: str | None = None) -> int:
        """Turn down the orders whose approval ran out of time. Returns how many."""
        at, late = self.clock(), 0
        for booking in self.book.bookings(BookingState.PENDING_APPROVAL):
            step = booking.approval()
            if booking_id not in (None, booking.booking_id) or not step or not step.due or step.due > at:
                continue
            hours = "an hour" if step.hours == 1 else f"{step.hours} hours"
            with suppress(Conflict):  # someone answered it meanwhile
                await self.reject(booking.booking_id, "gateway", f"{step.name} did not answer within {hours}")
                late += 1
        return late

    def buyer_of(self, booking: Booking, proposal: Proposal) -> Any:
        return self.identity.buyer(booking.buyer_id) if proposal.audience.kind == AudienceKind.BUYER else None

    async def retry(self, booking_id: str, actor: str) -> Booking:
        """Send a failed booking to its ad servers again. Each system books under the same key, so one
        that took its lines the first time returns them instead of booking twice."""
        booking = self.book.booking(booking_id)
        if booking.state == BookingState.BOOKED and any(u.error for u in booking.unfinished):
            booking = await self._finish(booking)
            if not booking.unrecorded():
                return booking
        if booking.state == BookingState.BOOKED and booking.unrecorded():
            return await self._record_missed(booking)
        if booking.state != BookingState.FAILED:
            raise Conflict(f"booking is {booking.state.value}; only a failed booking can be retried")
        proposal = self.book.proposal(booking.proposal_id)
        with self.book.storage.transaction():  # it may have held no inventory; check it is still there
            for bl in booking.lines:
                source = self.book.source(booking.template_id, bl.line_item_id)
                left = (
                    self.remaining(booking.template_id, source, exclude_proposal=proposal.proposal_id)
                    if source
                    else None
                )
                if left is not None and bl.units > left:
                    raise Conflict(
                        f"{bl.line_item_id}: only {left:,} units remain", reason="unavailable", remaining=left
                    )
            exclusivity.check(self.book, booking)
            booking = booking.model_copy(
                update={"state": BookingState.BOOKING, "error": None, "updated_at": self.clock()}
            )
            self.book.save_booking(booking)
            proposal = self.book.record(proposal, "booking.retried", actor, {"booking_id": booking_id})
        return await self._commit(booking, proposal, self.buyer_of(booking, proposal))

    async def reject(self, booking_id: str, actor: str, reason: str | None = None) -> Booking:
        with self.book.storage.transaction():
            booking = self.book.booking(booking_id)
            if booking.state != BookingState.PENDING_APPROVAL:
                raise Conflict(f"booking is {booking.state.value}, not waiting for approval")
            booking = booking.model_copy(
                update={"state": BookingState.REJECTED, "error": reason, "updated_at": self.clock()}
            )
            self.book.save_booking(booking)
            proposal = self.book.proposal(booking.proposal_id)
            history = [
                *proposal.negotiation_history,
                HistoryEntry(version=proposal.version, actor="seller", action="withdrawn", at=self.clock()),
            ]
            self.book.record(
                proposal.model_copy(
                    update={
                        "negotiation_history": history,
                        "assent": [*proposal.assent, self._assent("decline", proposal, booking)],
                    }
                ),
                "booking.rejected",
                actor,
                {"booking_id": booking_id, "reason": reason},
            )
        await self._close_records(booking, booked=False)
        return booking

    # --- commit ------------------------------------------------------------

    async def _commit(self, booking: Booking, proposal: Proposal, buyer: Any) -> Booking:
        """Walk the booking's steps from the first one not done. An approval stops it until a person
        answers; a system books its lines or records the order. What each step did is saved as it goes,
        so a retry does only what is left."""
        booking = await self.hooks.run("book", booking, self._book_ctx(proposal, buyer, booking))
        problems = await self._refusals(booking, proposal, buyer)
        if problems:  # nothing is sent until every system can take its part
            return self._failed(booking, proposal, "\n".join(problems))
        fallback = self.settings.execution_label or self.execution.fallback.label
        for step in booking.steps:
            if step.state == "done":
                continue
            if step.kind == "approval":
                return self._wait(booking, proposal, step)
            if step.every_order:
                booking, error = await self._record_order(booking, proposal, buyer, step)
                if error and not any(bl.booked_in for bl in booking.lines):
                    return self._failed(booking, proposal, error)
                continue  # lines already placed stay placed; the record can be sent again
            try:
                booking = await self._book_lines(booking, proposal, buyer, step.connection_id, fallback)
            except Exception as exc:  # noqa: BLE001 - any adapter failure fails the booking, not the store
                booking = self._unsure(booking, proposal, buyer, step.connection_id)
                return self._failed(booking, proposal, said(exc), step.step_id)
            booking = _with_step(booking, step.step_id, state="done", at=self.clock(), error=None)
            self.book.save_booking(booking)
        try:  # lines whose system changed after the buyer committed, and bookings saved without steps
            booking = await self._book_lines(booking, proposal, buyer, ..., fallback)
        except Exception as exc:  # noqa: BLE001
            return self._failed(self._unsure(booking, proposal, buyer, ...), proposal, said(exc))

        lines = booking.lines
        lines_by_id = {li.line_item_id: li for li in proposal.line_items}
        booking = booking.model_copy(
            update={
                "state": BookingState.BOOKED,
                "unsure": [],
                "booked_in": " + ".join(dict.fromkeys(bl.booked_in for bl in lines if bl.booked_in))
                or fallback,
                "updated_at": self.clock(),
            }
        )
        self.book.save_booking(booking)
        # Spec §2.2: the agreed record needs no lookup. Picks were written out before the buyer committed;
        # what a line includes is written out here.
        picks = {bl.line_item_id: bl.selections for bl in lines}
        resolved = [self._resolved(proposal, li, picks.get(li.line_item_id)) for li in proposal.line_items]
        assent = [*proposal.assent, self._assent("acceptance", proposal, booking)]
        proposal = self.book.record(
            proposal.model_copy(update={"assent": assent, "line_items": resolved}),
            "booking.booked",
            "gateway",
            {
                "booking_id": booking.booking_id,
                "deal_ids": [bl.deal_id for bl in lines if not _service(lines_by_id[bl.line_item_id])],
            },
        )
        if buyer:
            await self.accounts.charge(buyer, booking.total)
        await self._close_records(booking, booked=True)
        booking = await self._traffic(booking)  # creative approved while the booking waited
        await self._sync_route(proposal, booking)
        return booking

    def request_for(self, booking: Booking, proposal: Proposal, buyer: Any) -> BookRequest:
        lines_by_id = {li.line_item_id: li for li in proposal.line_items}
        found = {li: self.book.source(proposal.template_id, li) for li in lines_by_id}
        source = {code: li for code, li in found.items() if li}
        client = (booking.issued_to or {}).get("advertiser") or {}
        if not client and buyer and (party := buyer.advertiser_parties.get(booking.acting_for or "")):
            client = {"legal_name": party.legal_name, "domain": party.domain}
        routed = _route_of(proposal)  # the buyer is named too when it opened the listing with its passport
        route = (self.book.storage.get(ROUTES, routed) or {}) if routed else {}
        return BookRequest(
            idempotency_key=booking.idempotency_key,
            correlation_id=booking.correlation_id,
            proposal_id=proposal.proposal_id,
            template_name=self.book.template(booking.template_id).name,
            buyer_id=booking.buyer_id,
            buyer_name=buyer.name if buyer else booking.buyer_id,
            buyer_seats=[s.seat_id for s in buyer.seats] if buyer else [],
            advertiser=booking.acting_for,
            client_name=client.get("legal_name"),
            client_domain=client.get("domain"),
            buyer_domain=buyer.domain if buyer else None,
            route_name=(route.get("name") or routed) if routed else None,
            flight_start=booking.commitment.flight_start,
            flight_end=booking.commitment.flight_end,
            total=booking.total,
            lines=[
                BookLine(
                    line_item_id=bl.line_item_id,
                    name=lines_by_id[bl.line_item_id].name,
                    channel=lines_by_id[bl.line_item_id].channel,
                    deal_id=bl.deal_id,
                    mechanism=mechanism(bl.selections),
                    cost_method=bl.cost_method,
                    agreed_rate=_rate(bl),
                    currency=lines_by_id[bl.line_item_id].price(bl.pricing_id or bl.cost_method).currency,
                    fees=bl.fees,
                    selections=bl.selections,
                    targeting=line_targeting(bl),
                    units=bl.units,
                    amount=bl.amount,
                    inventory_refs=source[bl.line_item_id].inventory_refs
                    if bl.line_item_id in source
                    else [],
                    connection_id=source[bl.line_item_id].execution_connection
                    if bl.line_item_id in source
                    else None,
                )
                for bl in booking.lines
                if not _service(lines_by_id[bl.line_item_id])  # nothing to traffic
            ],
        )

    async def _let_go(self, booking: Booking, proposal: Proposal) -> None:
        """Before the buyer orders again: cancel what a system that failed may have kept of the first try."""
        request = self._left(booking, proposal, self.buyer_of(booking, proposal))
        parts = self.execution.parts(request) if booking.unsure else {}
        for system in booking.unsure:
            _, lines = parts.get(system.connection_id, ("", []))
            part = request.model_copy(update={"lines": lines})
            try:
                await self.execution.amend_in(part, system.connection_id, cancel=True)
            except NoOrder:
                pass  # it never got the order
            except Exception:  # noqa: BLE001 - it stays unsure, so the buyer cannot order twice
                continue
            left = [s for s in booking.unsure if s.connection_id != system.connection_id]
            booking = booking.model_copy(update={"unsure": left})
        if booking.placed():
            raise Conflict("your earlier order went through in part; the seller has to finish or cancel it")
        if parts:
            self.book.save_booking(booking)

    def _left(self, booking: Booking, proposal: Proposal, buyer: Any) -> BookRequest:
        """The order with only the lines no system has booked yet."""
        request = self.request_for(booking, proposal, buyer)
        done = {bl.line_item_id for bl in booking.lines if bl.booked_in}
        lines = [li for li in request.lines if li.line_item_id not in done]
        return request.model_copy(update={"lines": lines})

    async def _refusals(self, booking: Booking, proposal: Proposal, buyer: Any) -> list[str]:
        """Why a system the order still has to go to would refuse it."""
        if any(s.kind == "approval" and s.state != "done" for s in booking.steps):
            return []  # checked once it is approved
        whole, left = self.request_for(booking, proposal, buyer), self._left(booking, proposal, buyer)
        placed = len(left.lines) < len(whole.lines)
        try:
            parts = self.execution.parts(left)
        except StoreError as exc:  # a line is pinned to a system that is off
            return [exc.message]
        out = [problem for cid in parts for problem in await self.execution.check_in(left, cid)]
        names = {li.line_item_id: li.name for li in proposal.line_items}
        for step in booking.steps:
            if step.every_order and step.state != "done" and not placed:
                out += await self.execution.check_in(whole, step.connection_id, record=True)
        return _by_system(out, names)

    def _unsure(self, booking: Booking, proposal: Proposal, buyer: Any, connection_id: Any) -> Booking:
        """Note the systems that failed part way: an answer can be lost after the order was made."""
        parts = self.execution.parts(self._left(booking, proposal, buyer))
        known = {s.connection_id for s in booking.unsure}
        new = [
            SystemChange(connection_id=cid, name=name)
            for cid, (name, _) in parts.items()
            if connection_id in (..., cid) and cid not in known
        ]
        return booking.model_copy(update={"unsure": [*booking.unsure, *new]})

    async def _book_lines(
        self, booking: Booking, proposal: Proposal, buyer: Any, connection_id: Any, fallback: str
    ) -> Booking:
        """Book the lines not booked yet that go to one connection (`...`: whichever they go to)."""
        request = self._left(booking, proposal, buyer)
        done = {bl.line_item_id: bl.booked_in for bl in booking.lines if bl.booked_in}
        if not request.lines:
            return booking
        if connection_id is ...:
            refs = await self.execution.book(request)
        else:
            refs = await self.execution.book_in(request, connection_id, dict.fromkeys(done.values()))
        by_line = {ref.line_item_id: ref for ref in refs}
        lines = [
            bl.model_copy(
                update={
                    "deal_id": by_line[bl.line_item_id].deal_id,
                    "external_references": by_line[bl.line_item_id].external_references,
                    "connection_id": by_line[bl.line_item_id].connection_id,
                    "booked_in": by_line[bl.line_item_id].booked_in or fallback,
                }
            )
            if bl.line_item_id in by_line
            else bl
            for bl in booking.lines
        ]
        waiting = {ref.connection_id: ref for ref in refs if ref.waiting_for}
        for cid, ref in waiting.items():
            booking = self.unfinished(booking, cid, ref.booked_in or fallback, ref.waiting_for)
        unsure = [s for s in booking.unsure if connection_id not in (..., s.connection_id)]
        booking = booking.model_copy(update={"lines": lines, "unsure": unsure, "updated_at": self.clock()})
        self.book.save_booking(booking)
        return booking

    def _wait(self, booking: Booking, proposal: Proposal, step: BookingStep) -> Booking:
        at = self.clock()
        steps = [_timed(s, at) if s.step_id == step.step_id else s for s in booking.steps]
        booking = booking.model_copy(
            update={"state": BookingState.PENDING_APPROVAL, "steps": steps, "updated_at": at}
        )
        with self.book.storage.transaction():
            self.book.save_booking(booking)
            self.book.record(
                proposal,
                "booking.pending_approval",
                "gateway",
                {"booking_id": booking.booking_id, "total": booking.total, "step": step.name},
            )
        return booking

    def _failed(
        self, booking: Booking, proposal: Proposal, message: str, step_id: str | None = None
    ) -> Booking:
        if step_id:
            booking = _with_step(booking, step_id, state="failed", at=self.clock(), error=message)
        booking = booking.model_copy(
            update={"state": BookingState.FAILED, "error": message, "updated_at": self.clock()}
        )
        self.book.save_booking(booking)
        self.book.record(
            proposal, "booking.failed", "gateway", {"booking_id": booking.booking_id, "error": message}
        )
        return booking

    async def _record_order(
        self, booking: Booking, proposal: Proposal, buyer: Any, step: BookingStep
    ) -> tuple[Booking, str | None]:
        """Give a CRM or OMS its record of the order. Returns why it could not, if it could not."""
        assert step.connection_id is not None
        error = None
        try:
            refs = await self.execution.record_in(
                self.request_for(booking, proposal, buyer), step.connection_id
            )
            done: dict[str, Any] = {"state": "done", "error": None, "external_references": refs}
        except Exception as exc:  # noqa: BLE001
            error = said(exc)
            done = {"state": "failed", "error": error}
        booking = _with_step(booking, step.step_id, at=self.clock(), **done)
        self.book.save_booking(booking)
        self.book.log(
            proposal.proposal_id,
            "order.record_failed" if error else "order.recorded",
            "gateway",
            {"booking_id": booking.booking_id, "step": step.name, **({"error": error} if error else {})},
        )
        return booking, error

    async def _record_missed(self, booking: Booking) -> Booking:
        """The order is booked, but a CRM or OMS did not get its record: send only that again."""
        proposal = self.book.proposal(booking.proposal_id)
        missed = {s.step_id for s in booking.unrecorded()}
        for step in booking.unrecorded():
            booking, _ = await self._record_order(booking, proposal, self.buyer_of(booking, proposal), step)
        await self._close_records(booking, booked=True, only=missed)
        return booking

    # --- what a system was not ready for -------------------------------------

    def unfinished(self, booking: Booking, connection_id: str | None, name: str, waiting_for: str) -> Booking:
        """Note a step a system will take later. The caller saves the booking."""
        at = self.clock()
        new = Unfinished(
            connection_id=connection_id,
            name=name,
            waiting_for=waiting_for,
            since=at,
            next_try=at + TRY_AGAIN,
        )
        others = [u for u in booking.unfinished if u.connection_id != connection_id]
        data = {"booking_id": booking.booking_id, "system": name, "waiting_for": waiting_for}
        self.book.log(booking.proposal_id, "order.unfinished", "gateway", data)
        return booking.model_copy(update={"unfinished": [*others, new]})

    async def finish_waiting(self) -> int:
        """Try each step a system was not ready for, once its time has come. Returns how many it tried."""
        at, tried = self.clock(), 0
        for booking in self.book.bookings(BookingState.BOOKED):
            if any(u.next_try <= at for u in booking.unfinished):
                await self._finish(booking)
                tried += 1
        return tried

    async def _finish(self, booking: Booking) -> Booking:
        for step in booking.unfinished:
            at, left = self.clock(), None
            try:
                await self.execution.finish_in(booking.idempotency_key, step.connection_id)
            except NotYet:
                late = at - step.since > GIVE_UP
                error = (
                    f"{step.name} is still waiting for {step.waiting_for}; finish it there" if late else None
                )
                left = step.model_copy(update={"next_try": at + TRY_AGAIN, "error": error})
            except Exception as exc:  # noqa: BLE001 - it is tried again; a person can see why it fails
                left = step.model_copy(update={"next_try": at + TRY_AGAIN, "error": said(exc)})
            with self.book.storage.transaction():  # the order may have changed while the system answered
                booking = self.book.booking(booking.booking_id)
                steps = [left if u.connection_id == step.connection_id else u for u in booking.unfinished]
                booking = booking.model_copy(update={"unfinished": [u for u in steps if u]})
                self.book.save_booking(booking)
                if left is None:
                    data = {"booking_id": booking.booking_id, "system": step.name}
                    self.book.log(booking.proposal_id, "order.finished", "gateway", data)
        return booking

    async def deals(self, booking_id: str) -> list[dict[str, Any]]:
        """How the order's deals stand in each system that has them and can say."""
        booking = self.book.booking(booking_id)
        proposal = self.book.proposal(booking.proposal_id)
        whole = self.request_for(booking, proposal, self.buyer_of(booking, proposal))
        have: dict[str | None, tuple[str, set[str]]] = {}
        for bl in booking.lines:
            if bl.booked_in and bl.deal_id:
                have.setdefault(bl.connection_id, (bl.booked_in, set()))[1].add(bl.line_item_id)
        everything = {line.line_item_id for line in whole.lines}
        have |= {
            s.connection_id: (s.name, everything)
            for s in booking.steps
            if s.every_order and s.state == "done"
        }
        out: list[dict[str, Any]] = []
        for cid, (name, ids) in have.items():
            lines = [line for line in whole.lines if line.line_item_id in ids]
            try:
                found = await self.execution.check_deals_in(whole.model_copy(update={"lines": lines}), cid)
            except NotSupported:
                continue
            except Exception as exc:  # noqa: BLE001
                out.append({"system": name, "error": said(exc), "deals": []})
                continue
            if found:
                out.append({"system": name, "error": None, "deals": [d.model_dump() for d in found]})
        return out

    async def _close_records(self, booking: Booking, booked: bool, only: set[str] | None = None) -> None:
        """Tell each system that recorded the order how it ended. The order stands if one cannot be told."""
        for step in booking.steps:
            if not step.every_order or step.state != "done" or (only and step.step_id not in only):
                continue
            assert step.connection_id is not None
            try:
                await self.execution.close_in(booking.idempotency_key, step.connection_id, booked)
            except Exception as exc:  # noqa: BLE001
                self.book.log(
                    booking.proposal_id,
                    "order.record_failed",
                    "gateway",
                    {"booking_id": booking.booking_id, "step": step.name, "error": said(exc)},
                )

    async def _sync_route(self, proposal: Proposal, booking: Booking) -> None:
        carried_by = _route_of(proposal)
        if carried_by is None:
            return
        route = Route.model_validate(self.book.storage.get(ROUTES, carried_by))
        adapter = self.demand.get(route.adapter)
        if adapter is None:
            return
        try:
            await adapter.deal_booked(route, proposal, booking)
            self.book.log(proposal.proposal_id, "deal.synced", "gateway", {"route_id": route.route_id})
        except AdapterError as exc:
            self.book.log(
                proposal.proposal_id,
                "deal.sync_failed",
                "gateway",
                {"route_id": route.route_id, "error": exc.message},
            )

    # --- delivery ----------------------------------------------------------

    async def refresh(self, booking_id: str) -> Booking:
        booking = self.book.booking(booking_id)
        if booking.state != BookingState.BOOKED:
            return booking
        statuses = await self.execution.status(booking.trafficked())
        report = {"booking_id": booking_id, "lines": [s.model_dump() for s in statuses]}
        report = await self.hooks.run(
            "deliver", report, HookContext(template=self.book.template(booking.template_id))
        )
        delivered = {s["line_item_id"]: s["delivered_units"] for s in report["lines"]}
        if all(delivered.get(bl.line_item_id, 0) == bl.delivered_units for bl in booking.lines):
            return booking
        lines = [
            bl.model_copy(update={"delivered_units": delivered.get(bl.line_item_id, bl.delivered_units)})
            for bl in booking.lines
        ]
        booking = booking.model_copy(update={"lines": lines, "updated_at": self.clock()})
        self.book.save_booking(booking)
        proposal = self.book.proposal(booking.proposal_id)
        if proposal.stage in (Stage.BOOKED, Stage.LIVE):
            self.book.record(proposal, "delivery.reported", "gateway", report)
        return booking

    def _resolved(
        self, proposal: Proposal, line: LineItem, picks: dict[str, list[str]] | None = None
    ) -> LineItem:
        catalog = self.book.catalog
        return catalog.write_out(line, picks, proposal.audience.id) if catalog is not None else line

    def digest(self, proposal: Proposal, lines: list[BookedLine], writes: Commitment | HoldRequest) -> str:
        """The record_digest of these choices on this proposal (spec §4.1.5)."""
        picks = {b.line_item_id: b.selections for b in lines}
        written = [self._resolved(proposal, li, picks.get(li.line_item_id)) for li in proposal.line_items]
        return composed(
            proposal.model_copy(update={"line_items": written}),
            lines,
            writes,
            recipient(self.book, self.identity, proposal),
            self.settings.share_template_ref,
        )

    def _assent(
        self, role: str, proposal: Proposal, booking: Booking, digest: str = "", at: datetime | None = None
    ) -> AssentEntry:
        return AssentEntry(
            role=role,  # type: ignore[arg-type]
            version=proposal.version,
            line_item_ids=[bl.line_item_id for bl in booking.lines],
            record_digest=digest or booking.record_digest or "",
            at=at or self.clock(),
        )

    def _deal_id(self) -> str:
        return f"{self.settings.deal_prefix}-{secrets.token_hex(6).upper()}"


def _route_of(proposal: Proposal) -> str | None:
    """The marketplace a deal runs through: it was listed there, or the buyer opened its listing."""
    return proposal.audience.id if proposal.audience.kind == AudienceKind.ROUTE else proposal.via


def _actor(principal: Principal) -> str:
    return f"{principal.kind}:{principal.id}"


def said(exc: Exception) -> str:
    return exc.message if isinstance(exc, StoreError) else str(exc) or type(exc).__name__


def _timed(step: BookingStep, at: datetime) -> BookingStep:
    """An approval that starts waiting now, with the time it runs out."""
    return step.model_copy(update={"due": at + timedelta(hours=step.hours)}) if step.hours else step


def _rate(bl: BookedLine) -> float:
    """The rate for the systems that book it. A makegood spreads the same money over more units, so the
    line still costs there what the buyer owes."""
    if not bl.bonus_units or not bl.units:
        return bl.agreed_rate
    return round(bl.agreed_rate * (bl.units - bl.bonus_units) / bl.units, 4)


def _with_step(booking: Booking, step_id: str, **changes: Any) -> Booking:
    return booking.model_copy(
        update={"steps": [s.model_copy(update=changes) if s.step_id == step_id else s for s in booking.steps]}
    )


def _service(line: LineItem) -> bool:
    return line.channel == "service"


def check_flight(line: LineItem, start: date, end: date) -> None:
    """§5.5.3: the buyer's flight is inside the line's. The seller's dates read in their own offset."""
    if line.runs(start, end):
        return
    first, last = line.run_dates()
    raise Invalid(
        f"{line.line_item_id} can run from {first or 'any date'} to {last or 'any date'}; "
        f"the flight asked for is {start} to {end}",
        reason="outside_flight",
    )


def check_bounds(line: LineItem, pricing_id: str | None, amount: float, units: int) -> None:
    """§5.5.2: the commitment fits every bound on the flight that covers the price it is under."""
    name, unit = line.line_item_id, pricing.UNIT.get(line.price(pricing_id).cost_method)
    for b in line.commitment.bounds if line.commitment else []:
        if b.per != "flight" or (b.pricing_id and b.pricing_id != pricing_id):
            continue
        if b.unit == "spend":
            value, what = amount, "budget"
        elif b.unit in (unit, "units"):
            value, what = units, b.unit.replace("_", " ")
        else:
            continue

        def say(n: float) -> str:
            return f"{n:,.2f}" if what == "budget" else f"{n:,.0f} {what}"  # noqa: B023

        of = " budget" if what == "budget" else ""
        if b.min is not None and value < b.min:
            raise Invalid(f"{name}: {say(value)} is below the minimum{of} of {say(b.min)}")
        if b.max is not None and value > b.max:
            raise Invalid(f"{name}: {say(value)} is above the maximum{of} of {say(b.max)}")
        if b.step is not None:
            steps = (value - (b.min or 0)) / b.step
            if abs(steps - round(steps)) > 1e-6:
                raise Invalid(f"{name}: {say(value)} is not a step of {say(b.step)} from {say(b.min or 0)}")


DEFAULT_HOLD = "P7D"
_DURATION = re.compile(r"^P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?)?$")


def _duration(text: str) -> timedelta:
    """ISO-8601 durations as sellers write hold terms: P7D, P2W, PT48H, P1DT12H."""
    m = _DURATION.match(text)
    if not m or not any(m.groups()):
        raise Invalid(f"hold_terms.duration {text!r} is not an ISO-8601 duration like P7D or PT48H")
    weeks, days, hours, minutes = (int(g or 0) for g in m.groups())
    return timedelta(weeks=weeks, days=days, hours=hours, minutes=minutes)


def _paths(proposal: Proposal, counter: Counter) -> list[HistoryPath]:
    """Where on each line a counter asks for a change, as JSON Pointers (§4.1.8)."""
    out = []
    for a in counter.asks:
        line = proposal.line(a.line_item_id)
        i = line.pricing.index(line.price(a.cost_method))
        out.append(HistoryPath(line_item_id=a.line_item_id, pointer=f"/pricing/{i}/gross_rate"))
    for m in counter.metrics:
        guarantee = proposal.line(m.line_item_id).guarantee
        i = next(n for n, x in enumerate(guarantee.metrics if guarantee else []) if x.metric == m.metric)
        out.append(HistoryPath(line_item_id=m.line_item_id, pointer=f"/guarantee/metrics/{i}/level"))
    for d in counter.materials_due:
        out.append(HistoryPath(line_item_id=d.line_item_id, pointer="/creative_delivery/due"))
    return out


def _metric(line: LineItem, metric: str) -> Metric | None:
    return next((m for m in line.guarantee.metrics if m.metric == metric), None) if line.guarantee else None


def _with_metric(line: LineItem, metric: str, level: float) -> LineItem:
    assert line.guarantee is not None
    metrics = [
        m.model_copy(update={"level": level}) if m.metric == metric else m for m in line.guarantee.metrics
    ]
    return line.model_copy(update={"guarantee": line.guarantee.model_copy(update={"metrics": metrics})})


def _answer_metric(line: LineItem, metric: str, asked: float) -> tuple[float, bool]:
    """Asks no stricter than the declared level, or within the seller's best, are agreed."""
    declared = _metric(line, metric)
    assert declared is not None
    current, sign = declared.level, 1 if declared.direction == "at_least" else -1
    if sign * asked <= sign * current:
        return current, True
    limits = line.requestable_limits
    best = limits.committed_metrics[metric].best if limits and metric in limits.committed_metrics else None
    if best is not None and sign * asked <= sign * best:
        return asked, True
    return (best if best is not None and sign * best > sign * current else current), False


def _answer_materials(line: LineItem, asked: date) -> tuple[datetime | Due, bool]:
    """An earlier deadline is always fine; a later one up to the seller's latest date.

    With no deadline declared the buyer's date stands. A deadline relative to the flight (P10D before
    it starts) is left to the seller unless a latest date is set.
    """
    declared = line.creative_delivery.due if line.creative_delivery else None
    current = declared if isinstance(declared, datetime) else None
    latest = line.requestable_limits.materials_due_latest if line.requestable_limits else None
    zone = current.tzinfo if current else UTC

    def closing(day: date) -> datetime:
        return datetime.combine(day, time(23, 59, 59), zone)

    if declared is None:
        return (closing(asked), True) if latest is None or asked <= latest else (closing(latest), False)
    if (current is not None and asked <= current.date()) or (latest is not None and asked <= latest):
        return closing(asked), True
    if latest is not None and (current is None or latest > current.date()):
        return closing(latest), False
    return declared, False


def _say_due(due: datetime | Due) -> str:
    return due.date().isoformat() if isinstance(due, datetime) else f"{due.by} before {due.before}"


def due_at(due: datetime | Due | None, flight_start: date) -> datetime | None:
    """When creative is due on a booked line. Only deadlines before the flight starts can be worked out."""
    if due is None or isinstance(due, datetime):
        return due
    if due.before != "flight_start":
        return None
    start = datetime.combine(flight_start, time(), UTC)
    if not due.business_days:
        return start - _duration(due.by)
    days = _duration(due.by).days
    while days > 0:
        start -= timedelta(days=1)
        days -= start.weekday() < 5
    return start


def geo_codes(geo: Any) -> list[str]:
    """Where a line runs, as plain codes for ad servers and market policy: ["US-NY", "nielsen_dma:501"].
    Bookings saved before 1.0 hold a plain list already."""
    entries = (geo.get("include") or geo.get("allowed") or []) if isinstance(geo, dict) else geo or []
    out: list[str] = []
    for e in entries if isinstance(entries, list) else [entries]:
        if not isinstance(e, dict):
            out.append(str(e))
            continue
        scope = e.get("system") or e.get("country")
        for v in e.get("values", []):
            if isinstance(v, dict):
                v = ",".join(str(v[k]) for k in ("lat", "lon", "m") if k in v)
            out.append(str(v) if e.get("type") in ("country", "region") else f"{scope or e['type']}:{v}")
    return out


PERIOD_NAMES = {"PT1H": "hour", "P1D": "day", "P7D": "week", "P1W": "week", "P30D": "month"}


def line_targeting(bl: BookedLine) -> dict[str, Any]:
    """What the ad server targets on a booked line: the buyer's settings plus audience activations.

    Publisher segments mapped to the ad server, and buyer audiences matched through a clean
    room or ID partner, become audience targeting (suppression lists become exclusions).
    Bidstream segments ride on the deal instead. Unmapped audiences are left out.
    """
    t = dict(bl.settings)
    if t.get("geo"):
        excluded = geo_codes(t["geo"].get("exclude")) if isinstance(t["geo"], dict) else []
        t["geo"] = geo_codes(t["geo"])
        if excluded:
            t["excluded_geo"] = excluded
    if isinstance(t.get("frequency_cap"), dict):  # ad servers take a `max`, over a named period
        cap = t["frequency_cap"]
        period = PERIOD_NAMES.get(cap.get("period"), cap.get("period", "day"))
        rest = {k: v for k, v in cap.items() if k != "count"}
        t["frequency_cap"] = {**rest, "max": cap["count"], "period": period}
    acts = [a for a in bl.activations if a.get("ref")]
    include = [
        a["ref"]
        for a in acts
        if a.get("route") in ("ad_server", *BUYER_ROUTES) and a.get("kind", "include") == "include"
    ]
    exclude = [
        a["ref"]
        for a in acts
        if a.get("route") in ("ad_server", *BUYER_ROUTES) and a.get("kind") == "exclude"
    ]
    bidstream = [a["ref"] for a in acts if a.get("route") == "bidstream"]
    if include:
        t["audiences"] = include
    if exclude:
        t["excluded_audiences"] = exclude
    if bidstream:
        t["deal_segments"] = bidstream
    return t


BUYER_ROUTES = ("clean_room", "id_partner")


def _formats(line: LineItem, booked: BookedLine) -> list[str]:
    """The formats the buyer can send creative for: what they picked, else what the line offers."""
    if booked.selections.get("formats"):
        return booked.selections["formats"]
    value = line.formats
    if isinstance(value, Selectable):
        return [str(o) for o in value.available if isinstance(o, str)] or value.included
    if isinstance(value, list):
        return [str(v) for v in value]
    return [value] if isinstance(value, str) else []


def _with_asset(booking: Booking, line_item_id: str, asset: Asset) -> Booking:
    lines = [
        bl.model_copy(update={"assets": [asset if a.asset_id == asset.asset_id else a for a in bl.assets]})
        if bl.line_item_id == line_item_id
        else bl
        for bl in booking.lines
    ]
    return booking.model_copy(update={"lines": lines})


def _with_rate(line: LineItem, pricing_id: str, rate: float) -> LineItem:
    entries = [
        p.model_copy(update={"agreed_rate": rate}) if p.pricing_id == pricing_id else p for p in line.pricing
    ]
    return line.model_copy(update={"pricing": entries})


def _declared_markets(line: LineItem) -> list[str]:
    allowed = line.geo.allowed if isinstance(line.geo, Settable) else line.geo
    return geo_codes(allowed) or ["*"]


def _blocked_markets(markets: list[str], category: str, rules: list[PolicyRule]) -> list[str]:
    blocked: list[str] = []
    for rule in rules:
        if category not in rule.blocked_categories:
            continue
        if rule.market == "*":
            return ["every market"]
        if any(m == "*" or m.startswith(rule.market) or rule.market.startswith(m) for m in markets):
            blocked.append(rule.market)
    return blocked


def _by_system(problems: list[str], names: dict[str, str]) -> list[str]:
    """The problems "GAM: ctv: why" and "GAM: web: why" as "GAM can't take this order." and "TV, Web: why"."""
    found: dict[str, dict[str, list[str]]] = {}
    for problem in problems:
        system, _, rest = problem.partition(": ")
        line, _, why = rest.partition(": ")
        if line not in names:
            line, why = "", rest
        found.setdefault(system, {}).setdefault(why, []).append(names.get(line, ""))
    out = []
    for system, whys in found.items():
        out.append(f"{system} can't take this order.")
        for why, lines in whys.items():
            said = ", ".join(dict.fromkeys(name for name in lines if name))
            out.append(f"{said}: {why}" if said else f"{why[:1].upper()}{why[1:]}")
    return out
