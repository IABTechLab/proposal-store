"""Changes to an order after it is booked: its dates, a line's units or rate, makegoods, and cancelling.

Either side asks and the other answers; nothing changes until it says yes. The side that asked can take
it back. Two kinds need no answer: free units the seller adds, and a buyer moving the dates by up to three
days on an order that needed no approval when it was booked. A seller cannot ask for a change that costs
the buyer more: only the buyer can raise its total.

A change is made here first, then sent to every system that has the order. A system that refuses it can
be tried again. One that takes no changes from the store is named, so a person can make the change there
and say so. What an order must follow (offer floor, minimums, dates, inventory, exclusivity, credit) is
checked again, when it is asked for and when it is made.

An agreed change makes the proposal's next version (spec §4.1.2); the one before stays as it was agreed.
Asking for a change or saying yes to one is that side's assent to its terms. Free units have only the
seller's, so the last version both agreed to still binds. A
cancellation makes no version: it uses a right the agreement gave (§5.5.7), and the proposal stays agreed.
What the agreed terms say about it, with any fee, shows before the seller answers (core/cancelling.py).

The kinds of change, the three days and the makegood came from the IAB Tech Lab seller agent
(Apache-2.0, Green Mountain Systems AI Inc.).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from ..adapters.base import NoOrder, NotSupported, NotYet
from ..errors import Conflict, Forbidden, Invalid, NotFound
from ..models import (
    BookedLine,
    Booking,
    BookingState,
    CancellationNotice,
    ChangeRequest,
    HistoryEntry,
    HistoryPath,
    OrderChange,
    OrderTerms,
    Principal,
    Proposal,
    SystemChange,
    money,
    new_id,
)
from . import cancelling, exclusivity, pricing
from .gateway import ExecutionGateway, check_bounds, check_flight, said
from .usage import Usage

SMALL_SHIFT = timedelta(days=3)


class OrderChanges:
    def __init__(self, gateway: ExecutionGateway) -> None:
        self.gateway = gateway
        self.book = gateway.book

    # --- asking ------------------------------------------------------------

    async def ask(self, proposal: Proposal, who: Principal, request: ChangeRequest) -> Booking:
        """The buyer asks. It waits for the seller unless it is a small move of the dates."""
        if not proposal.booking_id:
            raise Conflict("this proposal has no order to change; accept or counter it instead")
        asker = f"{who.kind}:{who.id}"
        booking, change, new = await self._open(proposal.booking_id, request, asker)
        if not new or not self._small(booking, change):
            return booking
        return await self._apply(booking.booking_id, change.change_id, "seller:rule")

    def preview(
        self, booking_id: str, request: ChangeRequest
    ) -> tuple[OrderTerms, OrderTerms, CancellationNotice | None]:
        """What the buyer's change would do to the order, with nothing saved."""
        booking, at = self.book.booking(booking_id), self.gateway.clock()
        after = self._changed(booking, request, at)
        return _terms(booking), _terms(after), self._notice(booking, at) if request.cancel else None

    async def make(self, booking_id: str, actor: str, request: ChangeRequest) -> Booking:
        """The seller asks. It waits for the buyer unless it only adds free units."""
        booking, change, new = await self._open(booking_id, request, actor, by_seller=True)
        if not new or not _free(request):
            return booking
        return await self._apply(booking.booking_id, change.change_id, actor)

    async def _open(
        self, booking_id: str, request: ChangeRequest, asker: str, by_seller: bool = False
    ) -> tuple[Booking, OrderChange, bool]:
        """Save the change as asked, after every check. The same one asked again is returned, not repeated."""
        same = self._same(self.book.booking(booking_id), request, asker)
        if same:
            return self.book.booking(booking_id), same, False
        await self.gateway.refresh(booking_id)  # what has delivered decides what can still change
        booking = self.book.booking(booking_id)
        asked = None if by_seller else self.gateway.clock()
        await self._credit(booking, self._changed(booking, request, asked).total - booking.total)
        with self.book.storage.transaction():
            booking = self.book.booking(booking_id)
            same = self._same(booking, request, asker)
            if same:
                return booking, same, False
            if any(c.state == "waiting" for c in booking.changes):
                raise Conflict("a change to this order is already waiting for an answer")
            if any(c.unfinished for c in booking.changes):
                raise Conflict("the last change to this order has not reached every system yet")
            after = self._changed(booking, request, asked)
            if by_seller and after.total > booking.total:
                raise Invalid(
                    f"this change costs the buyer {after.total - booking.total:,.2f} more, "
                    "so the buyer has to ask for it"
                )
            change = OrderChange(
                change_id=new_id("chg"),
                request=request,
                state="waiting",
                asked_by=asker,
                asked_at=self.gateway.clock(),
                before=_terms(booking),
                after=_terms(after),
                cancellation=self._notice(booking, asked) if request.cancel else None,
            )
            booking = booking.model_copy(update={"changes": [*booking.changes, change]})
            self.book.save_booking(booking)
            quiet = request.cancel or (by_seller and _free(request))
            entry = None if quiet else self._entry(booking, change, "requested", asker, request.reason)
            self._log(booking, "order.change_requested", asker, change, entry)
        return booking, change, True

    @staticmethod
    def _same(booking: Booking, request: ChangeRequest, asker: str) -> OrderChange | None:
        for c in booking.changes:
            if c.asked_by != asker:
                continue
            if request.idempotency_key and c.request.idempotency_key == request.idempotency_key:
                return c
            if c.state == "waiting" and _wants(c.request) == _wants(request):
                return c
        return None

    def _small(self, booking: Booking, change: OrderChange) -> bool:
        asked, was, will = change.request, change.before, change.after
        return (
            not asked.cancel
            and not asked.lines
            and not any(s.kind == "approval" for s in booking.steps)
            and abs(will.flight_start - was.flight_start) <= SMALL_SHIFT
            and abs(will.flight_end - was.flight_end) <= SMALL_SHIFT
        )

    def allowed(self, booking: Booking) -> list[dict[str, Any]]:
        """What the buyer may ask for now, and whether it applies at once (`instant`) or the seller has to
        answer (`seller`). Sending a change is still what decides: a limit can be met in between."""
        if booking.state != BookingState.BOOKED:
            return []
        asks = {"action": "report_problem", "mode": "instant"}
        theirs = [c.change_id for c in booking.changes if c.state == "waiting" and not _by_buyer(c)]
        if theirs:
            return [{"action": "answer_change", "mode": "instant", "change_id": theirs[0]}, asks]
        busy = any(c.state == "waiting" or c.unfinished for c in booking.changes)
        today, flight = self.gateway.clock().date(), booking.commitment
        if busy or flight.flight_end < today:
            return [asks]
        quick = not any(s.kind == "approval" for s in booking.steps)
        media = [bl for bl in booking.lines if bl.deal_id]
        counted = [bl.line_item_id for bl in media if bl.cost_method != "FLAT"]
        dates = {"first_day": flight.flight_start > today, "last_day": True}
        move: dict[str, Any] = {"action": "change_dates", "mode": "seller", **dates}
        if quick:
            move["instant_days"] = SMALL_SHIFT.days
        out = [move]
        if counted:
            out.append({"action": "change_units", "mode": "seller", "line_item_ids": counted})
        if media:
            ids = [bl.line_item_id for bl in media]
            out.append({"action": "change_rate", "mode": "seller", "line_item_ids": ids})
        if counted:
            out.append({"action": "makegood", "mode": "seller", "line_item_ids": counted})
        terms = self._notice(booking, self.gateway.clock())
        assert terms is not None
        cancel = {"action": "cancel", "mode": "seller", "within_terms": terms.within_terms, "fee": terms.fee}
        return [*out, {**cancel, "why": terms.why} if terms.why else cancel, asks]

    # --- answering ---------------------------------------------------------

    async def approve(self, booking_id: str, change_id: str, actor: str) -> Booking:
        """The side that did not ask says yes."""
        change = _waiting(self.book.booking(booking_id), change_id)
        if _by_buyer(change) == _buyer_side(actor):
            other = "seller" if _by_buyer(change) else "buyer"
            raise Forbidden(f"you asked for this change, so the {other} has to answer it")
        await self.gateway.refresh(booking_id)
        return await self._apply(booking_id, change_id, actor)

    def decline(self, booking_id: str, change_id: str, actor: str, note: str | None = None) -> Booking:
        """The other side says no, or the side that asked takes it back."""
        with self.book.storage.transaction():
            booking = self.book.booking(booking_id)
            change = _waiting(booking, change_id).model_copy(
                update={
                    "state": "declined",
                    "decided_by": actor,
                    "decided_at": self.gateway.clock(),
                    "note": note,
                }
            )
            booking = _with(booking, change)
            self.book.save_booking(booking)
            action = "withdrawn" if _by_buyer(change) == _buyer_side(actor) else "declined"
            entry = None if change.request.cancel else self._entry(booking, change, action, actor, note)
            self._log(booking, "order.change_declined", actor, change, entry)
        return booking

    async def _apply(self, booking_id: str, change_id: str, actor: str) -> Booking:
        with self.book.storage.transaction():
            booking = self.book.booking(booking_id)
            change = _waiting(booking, change_id)
            # The notice counts from when the buyer asked, not from when the seller answers.
            asked = change.asked_at if _by_buyer(change) else None
            after = self._changed(booking, change.request, asked)
            owed = money(after.total - booking.total)
            change = change.model_copy(
                update={
                    "state": "applied",
                    "decided_by": actor,
                    "decided_at": self.gateway.clock(),
                    "before": _terms(booking),
                    "after": _terms(after),
                    "systems": self._systems(booking),
                    "cancellation": self._notice(booking, asked) if change.request.cancel else None,
                }
            )
            if not change.request.cancel:
                after, change = self._next_version(booking, after, change, actor)
            booking = _with(after, change)
            self.book.save_booking(booking)
            if change.request.cancel:
                self._log(booking, "order.changed", actor, change)
                self.book.record(
                    self.book.proposal(booking.proposal_id),
                    "booking.cancelled",
                    actor,
                    {
                        "booking_id": booking_id,
                        "owed": booking.total,
                        "reason": change.request.reason,
                        **({"fee": change.cancellation.fee} if change.cancellation else {}),
                    },
                )
        proposal = self.book.proposal(booking.proposal_id)
        buyer = self.gateway.buyer_of(booking, proposal)
        if buyer and owed:
            await self.gateway.accounts.charge(buyer, owed)
        return await self._send(booking_id, change_id)

    def _next_version(
        self, was: Booking, after: Booking, change: OrderChange, actor: str
    ) -> tuple[Booking, OrderChange]:
        """The changed order as the proposal's next version, with who agreed to it. Runs inside the write
        lock of the change."""
        proposal = self.book.proposal(was.proposal_id)
        self.book.keep_agreed(was, proposal.version)
        change = change.model_copy(update={"version": proposal.version + 1})
        entry = self._entry(after, change, "granted", actor)
        proposal = proposal.model_copy(
            update={
                "version": entry.version,
                "negotiation_history": [*proposal.negotiation_history, entry],
            }
        )
        digest, assent = self.gateway.digest(proposal, after.lines, after.commitment), [*proposal.assent]
        if _by_buyer(change) or _buyer_side(actor):
            after = after.model_copy(update={"record_digest": digest})
            said_yes = change.asked_at if _by_buyer(change) else None
            assent.append(self.gateway._assent("commitment", proposal, after, at=said_yes))
        assent.append(self.gateway._assent("acceptance", proposal, after, digest))
        self.book.record(
            proposal.model_copy(update={"assent": assent}),
            "order.changed",
            actor,
            {**_said(after, change), "version": entry.version},
        )
        return after, change

    def _entry(
        self, booking: Booking, change: OrderChange, action: Any, actor: str, message: str | None = None
    ) -> HistoryEntry:
        """A change in the proposal's history (spec §4.1.8), which goes on after agreement."""
        proposal = self.book.proposal(booking.proposal_id)
        return HistoryEntry(
            version=change.version or proposal.version,
            actor="buyer" if _buyer_side(actor) else "seller",
            action=action,
            paths=_paths(proposal, booking, change),
            at=self.gateway.clock(),
            message=message,
        )

    async def undo(self, booking_id: str, actor: str, reason: str | None = None) -> Booking:
        """Give up on an order that failed: cancel whatever each system has of it. Its inventory stays
        reserved until every system that booked some has let it go."""
        with self.book.storage.transaction():
            booking = self.book.booking(booking_id)
            if booking.state != BookingState.FAILED:
                state = booking.state.value.replace("_", " ")
                raise Conflict(f"the order is {state}; only one that failed is undone")
            at, proposal = self.gateway.clock(), self.book.proposal(booking.proposal_id)
            if proposal.booking_id != booking_id:
                raise Conflict("the buyer has ordered again since; this one is closed")
            terms = _terms(booking)
            change = OrderChange(
                change_id=new_id("chg"),
                request=ChangeRequest(cancel=True, reason=reason),
                state="applied",
                asked_by=actor,
                asked_at=at,
                decided_by=actor,
                decided_at=at,
                before=terms,
                after=terms.model_copy(update={"total": 0.0}),
                systems=self._systems(booking),
            )
            booking = booking.model_copy(
                update={
                    "state": BookingState.REJECTED,
                    "changes": [*booking.changes, change],
                    "updated_at": at,
                }
            )
            self.book.save_booking(booking)
            history = [
                *proposal.negotiation_history,
                HistoryEntry(version=proposal.version, actor="seller", action="withdrawn", at=at),
            ]
            self.book.record(
                proposal.model_copy(
                    update={
                        "negotiation_history": history,
                        "assent": [*proposal.assent, self.gateway._assent("decline", proposal, booking)],
                    }
                ),
                "booking.rejected",
                actor,
                {"booking_id": booking_id, "reason": reason},
            )
        return await self._send(booking_id, change.change_id)

    # --- what the order becomes ----------------------------------------------

    def _changed(self, booking: Booking, request: ChangeRequest, asked: datetime | None) -> Booking:
        """The order as the change would leave it. Raises when it breaks a rule the order must follow.
        `asked`: when the buyer asked for it; None when the seller did."""
        if booking.state != BookingState.BOOKED:
            raise Conflict(f"the order is {booking.state.value.replace('_', ' ')}; only a booked one changes")
        moved = request.flight_start is not None or request.flight_end is not None
        if request.cancel:
            if moved or request.lines:
                raise Invalid("cancel the order or change it, not both")
            return self._with_fees(self._cancelled(booking), self._notice(booking, asked))
        proposal = self.book.proposal(booking.proposal_id)
        flight = booking.commitment
        if moved:
            flight = self._moved(booking, proposal, request)
        by_id = {bl.line_item_id: bl for bl in booking.lines}
        problems = [f"{lid} is not on this order" for lid in request.lines if lid not in by_id]
        for lid in request.lines:
            if lid in by_id and not problems:
                try:
                    by_id[lid] = self._line(proposal, by_id[lid], request.lines[lid])
                except Invalid as exc:
                    problems.append(exc.message)
        if problems:
            raise Invalid("this change does not fit the order", problems=problems)
        lines = [by_id[bl.line_item_id] for bl in booking.lines]
        after = booking.model_copy(
            update={
                "commitment": flight,
                "lines": lines,
                "total": pricing.money_sum(bl.amount for bl in lines),
                "updated_at": self.gateway.clock(),
            }
        )
        if _terms(after) == _terms(booking):
            raise Invalid("this changes nothing on the order")
        self._room(booking, after)
        if moved:
            exclusivity.check(self.book, after)
        return after

    def _moved(self, booking: Booking, proposal: Proposal, request: ChangeRequest) -> Any:
        today, was = self.gateway.clock().date(), booking.commitment
        start, end = request.flight_start or was.flight_start, request.flight_end or was.flight_end
        if start != was.flight_start and was.flight_start <= today:
            raise Invalid("the order has started, so its first day cannot move")
        if start != was.flight_start and start < today:
            raise Invalid("the first day cannot be in the past")
        if end != was.flight_end and end < today:
            raise Invalid("the last day cannot be in the past")
        if end < start:
            raise Invalid("the last day is before the first")
        for bl in booking.lines:
            check_flight(proposal.line(bl.line_item_id), start, end)
        return was.model_copy(update={"flight_start": start, "flight_end": end})

    def _line(self, proposal: Proposal, bl: BookedLine, asked: Any) -> BookedLine:
        lid, line = bl.line_item_id, proposal.line(bl.line_item_id)
        if not bl.deal_id:
            raise Invalid(f"{lid} is a service; it has no units to change")
        if bl.cost_method == "FLAT" and (asked.units or asked.extra_units):
            raise Invalid(f"{lid} has a flat price, so it has no units to change")
        if asked.extra_units:
            if asked.units or asked.agreed_rate:
                raise Invalid(f"{lid}: a makegood changes nothing else on the line")
            return bl.model_copy(
                update={
                    "units": bl.units + asked.extra_units,
                    "bonus_units": bl.bonus_units + asked.extra_units,
                }
            )
        units, rate = asked.units or bl.units, asked.agreed_rate or bl.agreed_rate
        if units == bl.units and rate == bl.agreed_rate:
            return bl
        if units < bl.delivered_units:
            raise Invalid(f"{lid} has already delivered {bl.delivered_units:,} units")
        floor = line.price(bl.pricing_id or bl.cost_method).min_rate
        if rate != bl.agreed_rate and floor is not None and rate < floor:
            raise Invalid(f"{lid}: {rate:,.2f} is below the lowest rate this line sells at")
        paid = units - bl.bonus_units
        if paid <= 0:
            raise Invalid(f"{lid}: {bl.bonus_units:,} units are a makegood, so it needs more than that")
        amount = money(pricing.spend_for_units(bl.cost_method, rate, paid) + bl.fees)
        check_bounds(line, bl.pricing_id, amount, paid)
        return bl.model_copy(update={"units": units, "agreed_rate": rate, "amount": amount})

    def _cancelled(self, booking: Booking) -> Booking:
        """What has delivered is owed. A flat line or a service is owed in full once the order has started."""
        started = booking.commitment.flight_start <= self.gateway.clock().date()
        lines = []
        for bl in booking.lines:
            if bl.cost_method == "FLAT" or not bl.deal_id:
                lines.append(bl if started else bl.model_copy(update={"units": 0, "amount": 0.0}))
                continue
            units = min(bl.units, bl.delivered_units)
            paid = min(units, bl.units - bl.bonus_units)
            spend = pricing.spend_for_units(bl.cost_method, bl.agreed_rate, paid) + bl.fees if paid else 0.0
            lines.append(
                bl.model_copy(
                    update={
                        "units": units,
                        "bonus_units": units - paid,
                        "amount": min(bl.amount, money(spend)),
                    }
                )
            )
        return booking.model_copy(
            update={
                "state": BookingState.CANCELLED,
                "lines": lines,
                "total": pricing.money_sum(bl.amount for bl in lines),
                "updated_at": self.gateway.clock(),
            }
        )

    def _notice(self, booking: Booking, asked: datetime | None) -> CancellationNotice | None:
        """What the agreed terms say about cancelling now. A seller that cancels is owed no fee."""
        if asked is None:
            return None
        proposal = self.book.proposal(booking.proposal_id)
        return cancelling.notice(booking, self._cancelled(booking), proposal, asked, self.book.catalog)

    @staticmethod
    def _with_fees(booking: Booking, terms: CancellationNotice | None) -> Booking:
        if terms is None or not terms.fee:
            return booking
        lines = [
            bl.model_copy(update={"amount": money(bl.amount + terms.lines[bl.line_item_id].fee)})
            if bl.line_item_id in terms.lines
            else bl
            for bl in booking.lines
        ]
        total = pricing.money_sum(bl.amount for bl in lines)
        return booking.model_copy(update={"lines": lines, "total": total})

    def _room(self, before: Booking, after: Booking) -> None:
        """The inventory has room for the units added."""
        usage, added = Usage(self.book, exclude_proposal=before.proposal_id), Counter[str]()
        for was, will in zip(before.lines, after.lines, strict=True):
            if will.units <= was.units:
                continue
            pool = usage.pool(before.template_id, will.line_item_id)
            added[pool] += will.units - was.units
            source = self.book.source(before.template_id, will.line_item_id)
            left = usage.remaining(before.template_id, source) if source else None
            if left is not None and added[pool] > left:
                raise Conflict(
                    f"{will.line_item_id}: only {left:,} more units are available",
                    reason="unavailable",
                    remaining=left,
                )

    async def _credit(self, booking: Booking, more: float) -> None:
        if more <= 0:
            return
        buyer = self.gateway.buyer_of(booking, self.book.proposal(booking.proposal_id))
        account = await self.gateway.accounts.account(buyer) if buyer else None
        if account and account.credit_available is not None and account.credit_available < more:
            raise Forbidden(
                f"{buyer.name} has {account.credit_available:,.2f} credit left; this needs {more:,.2f}"
            )

    # --- the systems that have the order -------------------------------------

    @staticmethod
    def _systems(booking: Booking) -> list[SystemChange]:
        """Every system that booked its lines or may have, then every one that was given the order."""
        booked = {bl.connection_id: bl.booked_in for bl in booking.lines if bl.deal_id and bl.booked_in}
        booked |= {s.connection_id: s.name for s in booking.unsure if s.connection_id not in booked}
        return [SystemChange(connection_id=cid, name=name or "") for cid, name in booked.items()] + [
            SystemChange(connection_id=s.connection_id, name=s.name, every_order=True)
            for s in booking.steps
            if s.every_order and s.state == "done"
        ]

    async def retry(self, booking_id: str, change_id: str) -> Booking:
        """Send the change again to the systems that do not have it."""
        change = _find(self.book.booking(booking_id), change_id)
        if not change.unfinished:
            raise Conflict("this change has reached every system it can")
        return await self._send(booking_id, change_id)

    async def _send(self, booking_id: str, change_id: str) -> Booking:
        booking = self.book.booking(booking_id)
        change = _find(booking, change_id)
        proposal = self.book.proposal(booking.proposal_id)
        whole = self.gateway.request_for(booking, proposal, self.gateway.buyer_of(booking, proposal))
        placed = {bl.line_item_id: bl.connection_id for bl in booking.lines if bl.booked_in}
        left = whole.model_copy(update={"lines": [li for li in whole.lines if li.line_item_id not in placed]})
        for cid, (_, some) in self.gateway.execution.parts(left).items():
            placed |= {li.line_item_id: cid for li in some}
        unsure = {s.connection_id for s in booking.unsure}
        for i, system in enumerate(change.systems):
            if system.state not in ("waiting", "failed"):
                continue
            lines = [
                li
                for li in whole.lines
                if system.every_order or placed[li.line_item_id] == system.connection_id
            ]
            request = whole.model_copy(update={"lines": lines})
            state, error, waiting = "done", None, ""
            try:
                await self.gateway.execution.amend_in(request, system.connection_id, change.request.cancel)
                hand = "" if change.request.cancel else _by_hand(booking, system)
                if hand:
                    state, error = "by_hand", f"set there by hand: {hand}"
            except NotSupported as exc:
                state, error = "by_hand", exc.message
            except NotYet as exc:  # the change is in; the store takes the last step later
                waiting = exc.message
            except NoOrder as exc:  # it never got the order, so there is nothing to cancel
                gone = change.request.cancel and system.connection_id in unsure
                state, error = ("done", None) if gone else ("failed", said(exc))
            except Exception as exc:  # noqa: BLE001 - the change stands; this system can be tried again
                state, error = "failed", said(exc)
            booking = self._note(
                booking_id,
                change_id,
                lambda n, s, i=i, state=state, error=error: (
                    s.model_copy(update={"state": state, "error": error}) if n == i else s
                ),
            )
            if waiting:
                with self.book.storage.transaction():
                    booking = self.book.booking(booking_id)
                    waiting = waiting.removeprefix(f"{system.name}: ")
                    booking = self.gateway.unfinished(booking, system.connection_id, system.name, waiting)
                    self.book.save_booking(booking)
            if state == "failed":
                data = {"booking_id": booking_id, "system": system.name, "error": error}
                self.book.log(booking.proposal_id, "order.change_failed", "gateway", data)
        return booking

    def done_by_hand(self, booking_id: str, change_id: str, actor: str) -> Booking:
        """A person made the change in the systems the store could not change."""
        change = _find(self.book.booking(booking_id), change_id)
        left = [s.name for s in change.systems if s.state in ("by_hand", "failed")]
        if change.state != "applied" or not left:
            raise Conflict("no system is waiting for this change")
        booking = self._note(
            booking_id,
            change_id,
            lambda _, s: s.model_copy(update={"state": "done", "error": None}) if s.name in left else s,
        )
        data = {"booking_id": booking_id, "change_id": change_id, "systems": left}
        self.book.log(booking.proposal_id, "order.change_made_by_hand", actor, data)
        return booking

    def _note(
        self, booking_id: str, change_id: str, edit: Callable[[int, SystemChange], SystemChange]
    ) -> Booking:
        """Update a change's systems on the booking as it is now, so nothing saved meanwhile is lost."""
        with self.book.storage.transaction():
            booking = self.book.booking(booking_id)
            change = _find(booking, change_id)
            systems = [edit(i, s) for i, s in enumerate(change.systems)]
            booking = _with(booking, change.model_copy(update={"systems": systems}))
            self.book.save_booking(booking)
        return booking

    def _log(
        self,
        booking: Booking,
        kind: str,
        actor: str,
        change: OrderChange,
        entry: HistoryEntry | None = None,
    ) -> None:
        proposal = self.book.proposal(booking.proposal_id)
        if entry:
            history = [*proposal.negotiation_history, entry]
            proposal = proposal.model_copy(update={"negotiation_history": history})
        self.book.record(proposal, kind, actor, _said(booking, change))


def _said(booking: Booking, change: OrderChange) -> dict[str, Any]:
    return {
        "booking_id": booking.booking_id,
        "change_id": change.change_id,
        **change.request.model_dump(mode="json", exclude_defaults=True, exclude={"idempotency_key"}),
        **({"note": change.note} if change.note else {}),
    }


def _buyer_side(actor: str) -> bool:
    return actor.split(":", 1)[0] in ("buyer", "route")


def _by_buyer(change: OrderChange) -> bool:
    return _buyer_side(change.asked_by)


def _free(request: ChangeRequest) -> bool:
    """Only adds units at no charge."""
    moved = request.cancel or request.flight_start is not None or request.flight_end is not None
    return not moved and bool(request.lines) and all(x.extra_units for x in request.lines.values())


def _paths(proposal: Proposal, booking: Booking, change: OrderChange) -> list[HistoryPath]:
    """What a change touches, as JSON Pointers within each line."""
    was, will, out = change.before, change.after, []
    moved = (was.flight_start, was.flight_end) != (will.flight_start, will.flight_end)
    for bl in booking.lines:
        lid, line = bl.line_item_id, proposal.line(bl.line_item_id)
        old, new, at = was.lines[lid], will.lines[lid], []
        if moved:
            at.append("/flight/value")
        if old["agreed_rate"] != new["agreed_rate"]:
            i = line.pricing.index(line.price(bl.pricing_id or bl.cost_method))
            at.append(f"/pricing/{i}/agreed_rate")
        if (old["units"], old["amount"]) != (new["units"], new["amount"]):
            at.append("/commitment")
        out += [HistoryPath(line_item_id=lid, pointer=pointer) for pointer in at]
    return out


def _wants(request: ChangeRequest) -> dict[str, Any]:
    return request.model_dump(exclude={"idempotency_key", "reason"})


def _terms(b: Booking) -> OrderTerms:
    return OrderTerms(
        flight_start=b.commitment.flight_start,
        flight_end=b.commitment.flight_end,
        total=b.total,
        lines={
            bl.line_item_id: {"units": bl.units, "agreed_rate": bl.agreed_rate, "amount": bl.amount}
            for bl in b.lines
        },
    )


def _by_hand(booking: Booking, system: SystemChange) -> str:
    """What a person set in this system when it was given the order, and has to set again."""
    refs = [
        r
        for s in booking.steps
        if system.every_order and s.connection_id == system.connection_id
        for r in s.external_references
    ]
    return "; ".join(dict.fromkeys(r["by_hand"] for r in refs if r.get("by_hand")))


def _find(booking: Booking, change_id: str) -> OrderChange:
    found = next((c for c in booking.changes if c.change_id == change_id), None)
    if found is None:
        raise NotFound(f"no change {change_id} on this order")
    return found


def _waiting(booking: Booking, change_id: str) -> OrderChange:
    change = _find(booking, change_id)
    if change.state != "waiting":
        raise Conflict(f"this change was already {change.state}")
    return change


def _with(booking: Booking, change: OrderChange) -> Booking:
    changes = [change if c.change_id == change.change_id else c for c in booking.changes]
    return booking.model_copy(update={"changes": changes})
