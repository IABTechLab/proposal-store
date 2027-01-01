"""Who a proposal is issued to, as the recipient reads it (spec §4.1.4)."""

from __future__ import annotations

from typing import Any

from ..errors import NotFound
from ..models import Audience, AudienceKind, Proposal, Route
from . import wire
from .book import ProposalBook
from .identity import ROUTES, Identity


def recipient(book: ProposalBook, identity: Identity, proposal: Proposal) -> dict[str, Any]:
    """issued_to, fixed when the proposal was issued. One saved before it was kept has what the buyer
    assented to, or else the buyer or route record as it is now."""
    if proposal.issued_to is not None:
        return proposal.issued_to
    if proposal.booking_id:
        agreed = book.booking(proposal.booking_id).issued_to
        if agreed is not None:
            return agreed
    return issued_to(book, identity, proposal.audience)


def issued_to(
    book: ProposalBook, identity: Identity, a: Audience, advertiser: str | None = None
) -> dict[str, Any]:
    """issued_to from the buyer or route record as it is now, for a proposal being issued."""
    if a.kind == AudienceKind.ROUTE:
        body = book.storage.get(ROUTES, a.id)
        if not body:
            return wire.issued_to(route=[])
        route = Route.model_validate(body)
        return wire.issued_to(route=route.nodes, allowed_seats=route.allowed_seats)
    try:
        return wire.issued_to(buyer=identity.buyer(a.id), advertiser=advertiser)
    except NotFound:
        return wire.issued_to()
