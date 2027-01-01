"""Exclusivity between advertisers (spec §5.5.8).

A booking that picked an exclusivity term keeps other advertisers off the same inventory for its dates.
`check` runs as a booking is saved, inside its write lock, and looks both ways: at the terms accepted
before it, and at who is already booked where it asks for a term of its own.

The same inventory is the same pool (`capacity_pool`, or the line across every issued copy), less bookings
of named properties that share none. `separation` does not narrow the check: the spec has a seller decline
any advertiser an accepted term excludes, and the ad servers are not told the separation, so nothing after
the booking would keep a page or a pod apart. Categories match on the taxonomy id as written.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, NamedTuple

from pydantic import ValidationError

from ..errors import Conflict
from ..models import BookedLine, Booking, ExclusivityOption, Interval, Selectable, fixed_terms
from ..taxonomy import category_id
from .book import ProposalBook
from .usage import Usage

AD_PRODUCT = "iab-ad-product"


class Advertiser(NamedTuple):
    names: frozenset[tuple[str, str]]  # any one in common is the same advertiser
    domain: str | None
    categories: frozenset[tuple[str, str]]


def check(book: ProposalBook, booking: Booking) -> None:
    """Refuse a booking that an accepted term excludes, or whose own term someone booked would break."""
    usage = Usage(book)
    mine = _advertiser(booking)
    for bl in booking.lines:
        terms = _terms(book, booking, bl)
        for other, ol in usage.booked(booking.template_id, bl.line_item_id):
            if other.booking_id == booking.booking_id or _apart(bl, ol):
                continue
            theirs = _advertiser(other)
            if not mine.names.isdisjoint(theirs.names):
                continue
            for term in _terms(book, other, ol):
                _refuse(term, other, booking, mine, bl.line_item_id, held=True)
            for term in terms:
                _refuse(term, booking, other, theirs, bl.line_item_id, held=False)


def _refuse(
    term: ExclusivityOption, holder: Booking, other: Booking, who: Advertiser, line_id: str, held: bool
) -> None:
    """Raise if `term`, picked by `holder`, keeps `who` out on the dates of `other`."""
    start, end = _days(term.window, holder)
    if start > other.commitment.flight_end or end < other.commitment.flight_start:
        return
    named = who.domain is not None and who.domain in {c.lower() for c in term.competitors}
    if term.scope == "sole" or named or not who.categories.isdisjoint(_ids(term)):
        raise Conflict(
            f"{line_id}: another advertiser has exclusivity on these dates"
            if held
            else f"{line_id}: {term.id} is not available on these dates; an advertiser it excludes is booked",
            reason="exclusivity_conflict",
            line_item_id=line_id,
        )
    if not who.categories:
        raise Conflict(
            f"{line_id}: a category is exclusive on these dates and your advertiser's category is not known; "
            "send `category`, or ask the seller to name it on the proposal"
            if held
            else f"{line_id}: {term.id} is not available on these dates; an advertiser is booked whose "
            "category is not known",
            reason="category_unknown",
            line_item_id=line_id,
        )


def _advertiser(booking: Booking) -> Advertiser:
    party: dict[str, Any] = (booking.issued_to or {}).get("advertiser") or {}
    domain = party["domain"].lower() if party.get("domain") else None
    names = {("domain", domain)} if domain else set()
    if booking.acting_for:
        names.add((f"client of {booking.buyer_id}", booking.acting_for))
    categories = {(c["taxonomy"], c["id"]) for c in party.get("categories") or []}
    if booking.commitment.category:
        categories.add((AD_PRODUCT, category_id(booking.commitment.category)))
    return Advertiser(frozenset(names), domain, frozenset(categories))


def _terms(book: ProposalBook, booking: Booking, bl: BookedLine) -> list[ExclusivityOption]:
    """The terms on a booked line: the ones picked, or the seller's own where it left no choice (§3.1)."""
    line = book.proposal(booking.proposal_id).line(bl.line_item_id)
    offered = line.exclusivity
    if not offered:
        return []
    if isinstance(offered, Selectable):
        picked = bl.selections.get("exclusivity") or []
        options = [o for o in offered.available if isinstance(o, dict)]
        # `source` says which catalog an option was written out from (§2.2); it is no part of the term.
        offered = [{k: v for k, v in o.items() if k != "source"} for o in options if o.get("id") in picked]
    try:
        return fixed_terms(offered)
    except ValidationError:  # a record saved before 1.0, in words no rule can be read from
        return []


def _ids(term: ExclusivityOption) -> set[tuple[str, str]]:
    return {(c.taxonomy, c.id) for c in term.categories}


def _apart(a: BookedLine, b: BookedLine) -> bool:
    """Both name properties, and none is the same."""
    mine, theirs = a.selections.get("properties"), b.selections.get("properties")
    return bool(mine and theirs and set(mine).isdisjoint(theirs))


def _days(window: Interval | None, holder: Booking) -> tuple[date, date]:
    """First and last day the term covers: its window, or the holder's whole flight."""
    start, end = holder.commitment.flight_start, holder.commitment.flight_end
    if window and window.start:
        start = max(start, window.start.date())
    if window and window.end:
        end = min(end, (window.end - timedelta(microseconds=1)).date())
    return start, end
