"""Problems a buyer reports on an order, and what the seller says to them.

A report changes nothing by itself: the order keeps running. The seller marks it seen, then resolved with
a note the buyer reads. The severities and categories are AdCP's (`report_media_buy_issue`), so an agent
that knows those can use this.
"""

from __future__ import annotations

from ..errors import Conflict, Invalid, NotFound
from ..models import Booking, BookingState, Issue, IssueReport, Principal, Proposal, new_id
from .gateway import ExecutionGateway

OPEN_LIMIT = 20


class Issues:
    def __init__(self, gateway: ExecutionGateway) -> None:
        self.gateway = gateway
        self.book = gateway.book

    def report(self, proposal: Proposal, who: Principal, report: IssueReport) -> tuple[Booking, Issue]:
        if not proposal.booking_id:
            raise Conflict("this proposal has no order to report a problem on")
        with self.book.storage.transaction():
            booking = self.book.booking(proposal.booking_id)
            key = report.idempotency_key
            same = next((i for i in booking.issues if key and i.report.idempotency_key == key), None)
            if same:
                return booking, same
            if booking.state not in (BookingState.BOOKED, BookingState.CANCELLED):
                raise Conflict(f"the order is {booking.state.value.replace('_', ' ')}, not booked")
            if report.line_item_id and report.line_item_id not in {b.line_item_id for b in booking.lines}:
                raise Invalid(f"{report.line_item_id} is not on this order")
            if sum(i.state != "resolved" for i in booking.issues) >= OPEN_LIMIT:
                raise Conflict("this order has too many open problems already; the seller has to answer some")
            issue = Issue(
                issue_id=new_id("iss"),
                report=report,
                reported_by=f"{who.kind}:{who.id}",
                reported_at=self.gateway.clock(),
            )
            booking = booking.model_copy(update={"issues": [*booking.issues, issue]})
            self.book.save_booking(booking)
            self._log(booking, "order.problem_reported", issue.reported_by, issue)
        return booking, issue

    def answer(
        self, booking_id: str, issue_id: str, actor: str, resolved: bool, note: str | None = None
    ) -> Booking:
        with self.book.storage.transaction():
            booking = self.book.booking(booking_id)
            issue = next((i for i in booking.issues if i.issue_id == issue_id), None)
            if issue is None:
                raise NotFound(f"no problem {issue_id} on this order")
            if issue.state == "resolved":
                raise Conflict("this problem is resolved already")
            if resolved and not (note or "").strip():
                raise Invalid("say what was done, for the buyer")
            at = self.gateway.clock()
            seen = {"seen_at": issue.seen_at or at, "note": note or issue.note}
            done = {"state": "resolved", "resolved_at": at} if resolved else {"state": "seen"}
            issue = issue.model_copy(update={**seen, **done})
            issues = [issue if i.issue_id == issue_id else i for i in booking.issues]
            booking = booking.model_copy(update={"issues": issues})
            self.book.save_booking(booking)
            kind = "order.problem_resolved" if resolved else "order.problem_seen"
            self._log(booking, kind, actor, issue)
        return booking

    def _log(self, booking: Booking, kind: str, actor: str, issue: Issue) -> None:
        data = {
            "booking_id": booking.booking_id,
            "issue_id": issue.issue_id,
            **issue.report.model_dump(exclude_none=True, exclude={"idempotency_key"}),
            **({"note": issue.note} if issue.note else {}),
        }
        self.book.log(booking.proposal_id, kind, actor, data)
