"""What is sold and held of each line item, read once and reused.

Stock belongs to a line item, however many proposals sell it, and line items may share one pool
(`capacity_pool`). A list of proposals asks for the units of each of its lines: with one `Usage` for the
whole list, every line item, booking and hold is read once.

It answers as of the moment it was made. Anything that books or holds makes a new one inside its write
lock (`ProposalBook.used_units` does), so it sees every commitment before it.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from functools import cached_property
from typing import TYPE_CHECKING, Any

from ..models import BookedLine, Booking, BookingState, LineItem

if TYPE_CHECKING:
    from .book import ProposalBook


class Usage:
    def __init__(self, book: ProposalBook, exclude_proposal: str | None = None) -> None:
        """`exclude_proposal` leaves out that proposal's own holds, so a buyer can book what they held."""
        self.book = book
        self.exclude_proposal = exclude_proposal
        self.at = book.clock()

    def units(self, template_id: str, line_item_id: str) -> int:
        """Units reserved against one line's pool, across every copy ever sent: bookings and live holds."""
        return self._reserved[self.pool(template_id, line_item_id)]

    def pool(self, template_id: str, line_item_id: str) -> str:
        """The line item whose stock this line sells from: the one it shares with, or itself."""
        line_id = self._line_id(template_id, line_item_id)
        return (self._lines.get(line_id) or {}).get("capacity_pool") or line_id

    def capacity(self, template_id: str, line: LineItem) -> int | None:
        owner = self._lines.get(self.pool(template_id, line.line_item_id))
        return owner.get("capacity_units") if owner else line.capacity_units

    def remaining(self, template_id: str, line: LineItem) -> int | None:
        capacity = self.capacity(template_id, line)
        return None if capacity is None else max(0, capacity - self.units(template_id, line.line_item_id))

    def booked(self, template_id: str, line_item_id: str) -> Iterator[tuple[Booking, BookedLine]]:
        """Every booked line that sells from this line's pool."""
        pool = self.pool(template_id, line_item_id)
        for booking in self._bookings:
            for bl in booking.lines:
                if self.pool(booking.template_id, bl.line_item_id) == pool:
                    yield booking, bl

    def _line_id(self, template_id: str, line_item_id: str) -> str:
        return self._aliases.get(f"{template_id}/{line_item_id}", line_item_id)

    @cached_property
    def _aliases(self) -> dict[str, str]:
        return self.book.library.aliases()

    @cached_property
    def _lines(self) -> dict[str, dict[str, Any]]:
        """Every line item by its id, retired ones included."""
        return {r["line_item_id"]: r["item"] for r in self.book.library.records(include_retired=True)}

    @cached_property
    def _bookings(self) -> list[Booking]:
        """The bookings that reserve inventory."""
        return [b for b in self._all if b.reserves_inventory()]

    @cached_property
    def _all(self) -> list[Booking]:
        return [Booking.model_validate(b) for b in self.book.stored_bookings()]

    @cached_property
    def _reserved(self) -> Counter[str]:
        """Units reserved from each pool."""
        units: Counter[str] = Counter()
        for booking in self._all:  # a cancelled order keeps the units it delivered
            if not booking.reserves_inventory() and booking.state != BookingState.CANCELLED:
                continue
            # until every system has let go of it, a cancelled order keeps all it had
            had = next(
                (c.before.lines for c in booking.changes if c.request.cancel and booking.leaving()), {}
            )
            for bl in booking.lines:
                n = max(bl.units, int(had.get(bl.line_item_id, {}).get("units", 0)))
                units[self.pool(booking.template_id, bl.line_item_id)] += n
        for hold in self.book.holds():
            if hold.proposal_id != self.exclude_proposal and hold.active(self.at):
                for line_item_id, n in hold.lines.items():
                    units[self.pool(hold.template_id, line_item_id)] += n
        return units
