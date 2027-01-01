"""By what right a deal is sold: the seller's account at each ad system it passes through, as the OpenRTB
SupplyChain object (spec §4.1.4). `seller_files.py` checks the same accounts against the public files."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..models import Booking, LineItem, Proposal, RouteNode
from .wire import DEALS, mechanism

if TYPE_CHECKING:
    from ..store import ProposalStore

Chain = dict[str, Any]


def schain(nodes: list[RouteNode], line: LineItem, picked: list[str] | None = None) -> Chain | None:
    """The chain for one line, from the seller to the last ad system that carries it. None: no ad system
    on the route has the seller's account on record, so there is nothing true to say."""
    known = [n for n in nodes if n.asi and n.sid]
    if not known:
        return None
    sel = line.selectable("properties")
    right = {p["id"]: p["seller_relationship"] for p in sel.available if isinstance(p, dict)} if sel else {}
    runs_on = [right.get(i, "unknown") for i in (picked or (sel.chosen if sel else []))] or list(
        right.values()
    )
    # Complete means every company back to the owner is named, and who a reseller bought from is not.
    own = bool(runs_on) and all(x in ("owner", "direct") for x in runs_on)
    complete = len(known) == len(nodes) and own
    return {
        "ver": "1.0",
        "complete": int(complete),
        "nodes": [{"asi": n.asi, "sid": n.sid, "hp": 1} for n in known],  # hp is always 1 in version 1.0
    }


def account(store: ProposalStore, connection_id: str | None) -> RouteNode | None:
    """The seller's account at the ad system behind a connection, when it is an exchange and has one."""
    found = next((c for c in store.connections.list() if c.connection_id == connection_id), None)
    kind = store.connections.types.get(found.type) if found else None
    sid = found.config.get("seller_account") if found else None
    if not kind or not kind.asi or not sid:
        return None
    return RouteNode(domain=kind.asi, role="reseller", name=kind.label, asi=kind.asi, sid=sid)


def chains(store: ProposalStore, booking: Booking) -> Callable[[str, str | None], Chain | None]:
    """The chain of each programmatic deal in a booking, by its line and the connection it was sent to. A
    deal a marketplace carries goes through the marketplace, wherever the line is booked."""
    proposal: Proposal = store.book.proposal(booking.proposal_id)
    via = proposal.audience.id if proposal.audience.kind == "route" else proposal.via
    route = store.distribution.route(via) if via else None
    deals = {bl.line_item_id: bl for bl in booking.lines if bl.deal_id and mechanism(bl.selections) in DEALS}

    def chain(line_item_id: str, connection_id: str | None) -> Chain | None:
        if line_item_id not in deals:
            return None
        node = None if route else account(store, connection_id)
        nodes = route.nodes if route else [node] if node else []
        return schain(nodes, proposal.line(line_item_id), deals[line_item_id].selections.get("properties"))

    return chain
