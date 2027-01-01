"""What buyers see: the spec's Full and Summary representations (spec §2.1).

Seller-side fields never leave here: template_id, request_id, route_ref,
inventory_refs, capacity_units, and `pricing[].min_rate` (the floor) unless the
publisher shares it, and then only with a named buyer. Each issued copy has its
own opaque proposal_id, so two buyers cannot tell they were offered the same
template.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any

from ..models import (
    AudienceKind,
    BookedLine,
    Booking,
    Buyer,
    Commitment,
    Hold,
    HoldRequest,
    LineItem,
    Proposal,
    RouteNode,
    Seat,
    Selectable,
)
from . import packages
from .catalog import public
from .digest import record_digest
from .pricing import UNIT

SELLER_ONLY_PROPOSAL = {
    "template_id",
    "request_id",
    "route_ref",
    "via",
    "listed_as",
    "rounds",
    "booking_id",
    "audience",
    "advertiser",
    "stage",
    "withdrawn_lines",
    "promoted_to",
    "template_version",
    "line_versions",
    "sent_rates",
    "left_out",
    "created_at",
    "updated_at",
}
# §5.2.3 names what is available; a cost method names what is counted.
AVAILABLE_IN = {"CPM": "impressions", "vCPM": "impressions", "per_unit": "spots"}
DEALS = ("programmatic_guaranteed", "preferred_deal", "private_auction")
REFERENCE_TYPES = {
    "deal_id": "deal",
    "order": "order",
    "sales_order": "order",
    "line_item": "line",
    "line": "line",
}
SELLER_ONLY_LINE = {
    "inventory_refs",
    "execution_connection",
    "capacity_units",
    "capacity_pool",
    "requestable_limits",
}


def full(
    proposal: Proposal,
    availability: dict[str, int | None] | None = None,
    expose_floor: bool = False,
    as_of: datetime | None = None,
    booking: Booking | None = None,
    holds: list[Hold] | None = None,
    share_template_ref: bool = False,
    issued_to: dict[str, Any] | None = None,
) -> dict[str, Any]:
    body = _head(proposal, issued_to, share_template_ref)
    floor = expose_floor and proposal.audience.kind == AudienceKind.BUYER
    # A commitment is on the record from when it is made (§4.1.5), and off it if it is turned down.
    live = booking is not None and booking.state in ("pending_approval", "booking", "booked")
    committed = {bl.line_item_id: bl for bl in booking.lines} if booking and live else {}
    lines = []
    for li in proposal.line_items:
        lid, left = li.line_item_id, (availability or {}).get(li.line_item_id)
        out = offered(li, floor)
        held = any(lid in h.lines and h.active(as_of or datetime.now(UTC)) for h in holds or [])
        out["status"] = line_status(li, proposal, booking, left, as_of, held)
        hold = next((h for h in reversed(holds or []) if lid in h.lines), None)
        if hold:
            out["hold"] = {
                "status": hold.state.value,
                "version": hold.version,
                **({"record_digest": hold.record_digest} if hold.record_digest else {}),
                **({"valid_until": hold.hold_expires_at.isoformat()} if hold.hold_expires_at else {}),
                "reference": hold.hold_id,
            }
        if left is not None:
            out["availability"] = {
                "type": "reservable",
                "as_of": (as_of or datetime.now(UTC)).isoformat(),
                "unit": AVAILABLE_IN.get(li.price().cost_method) or UNIT.get(li.price().cost_method, "units"),
                "quantity": left,
            }
        if booking and lid in committed:
            write(out, li, committed[lid], booking.commitment, body["issued_to"])
            if booking.state == "booked":
                _delivered(out, li, committed[lid], proposal)
        lines.append(out)
    packages.sell_out_together(proposal, lines)
    core = [x for x in lines if x["line_item_id"] not in proposal.sold_as.add_ons()]
    if core and all(x["status"] == "sold_out" for x in core):
        body["status"] = "sold_out"
    body["line_items"] = lines
    return body


def _head(proposal: Proposal, issued_to: dict[str, Any] | None, share_template_ref: bool) -> dict[str, Any]:
    exclude = SELLER_ONLY_PROPOSAL | {"line_items"}
    body = _trim(proposal.model_dump(mode="json", exclude=exclude, exclude_none=True))
    body["status"] = proposal.status
    body["issued_to"] = issued_to or {}
    body.setdefault("assent", [])
    if share_template_ref:
        body["issued_from"] = proposal.template_id
    return body


def offered(li: LineItem, expose_floor: bool = False) -> dict[str, Any]:
    """What the seller offers on a line, before anything the buyer writes."""
    body = _trim(li.model_dump(mode="json", exclude=SELLER_ONLY_LINE, exclude_none=True))
    for price, entry in zip(body["pricing"], li.pricing, strict=True):
        if not expose_floor:
            price.pop("min_rate", None)
        if entry.net_rate is not None:
            price["net_rate"] = entry.net_rate
    for place in (body, body.get(li.channel)):
        for value in place.values() if isinstance(place, dict) else ():
            if isinstance(value, dict) and isinstance(value.get("available"), list):
                value["available"] = [public(o) for o in value["available"]]
                value.setdefault("included", [])
    ext = {k: v for k, v in (body.get("ext") or {}).items() if k != "buyer_data"}
    body.pop("ext", None)
    if ext:
        body["ext"] = ext
    if takes_buyer_data(li):
        # Written by the buyer later (§5.7.1). Present from the start, because the digest keeps the
        # object and drops what is in it: adding it after the commitment would change the digest.
        body.setdefault(li.channel, {})["buyer_supplied"] = {}
    return body


def takes_buyer_data(li: LineItem) -> bool:
    """A line sold with clean-room or ID-partner activation takes the buyer's own audience data."""
    routes = li.selectable("activation_route")
    terms = li.ext.get("buyer_data") or {}
    offered = routes is not None and any(r in ("clean_room", "id_partner") for r in routes.available)
    return bool(terms.get("segments_allowed") or terms.get("suppression_allowed") or offered)


def write(
    body: dict[str, Any],
    li: LineItem,
    line: BookedLine,
    commitment: Commitment | HoldRequest,
    issued_to: dict[str, Any] | None = None,
) -> None:
    """Put the buyer's writes on a line: `selected`, `value` and `commitment` (§3, §5.5.2)."""
    places = [body, body.get(li.channel) if isinstance(body.get(li.channel), dict) else {}]
    for key, chosen in line.selections.items():
        for place in places:
            if isinstance(place.get(key), dict):
                place[key]["selected"] = chosen
    for key, value in line.settings.items():
        for place in places:
            if isinstance(place.get(key), dict) and "allowed" in place[key]:
                place[key]["value"] = value
    for price in body["pricing"]:
        if price["pricing_id"] == line.pricing_id or (
            line.pricing_id is None and price["cost_method"] == line.cost_method
        ):
            price["agreed_rate"] = line.agreed_rate
            picked = price["pricing_id"]
            currency = price["currency"]
    units = commitment.basis == "units"
    seats = ((issued_to or {}).get("buyer") or {}).get("seats")
    body["commitment"] = {
        **(body.get("commitment") or {}),
        "pricing_id": picked,
        "basis": UNIT.get(line.cost_method, "units") if units else "spend",
        "amount": line.units if units else line.amount,
        "currency": currency,
        **({"seats": seats} if seats and mechanism(line.selections) in DEALS else {}),
        "derived": {"spend": line.amount, "units": line.units},
    }
    if commitment.flight_start and commitment.flight_end and "flight" in body:
        body["flight"]["value"] = interval(commitment.flight_start, commitment.flight_end)
    scale = body.get(li.channel)
    if line.addressable_scale is not None and isinstance(scale, dict):
        scale["addressable_scale"] = line.addressable_scale


def mechanism(selections: dict[str, list[str]]) -> str:
    """The mechanism a line was bought on. Absent: direct_io (§5.6.1)."""
    return (selections.get("transaction_mechanism") or ["direct_io"])[0]


def interval(start: date, end: date) -> dict[str, str]:
    """Flight dates as an Interval, which leaves out its end: through 20 December ends on the 21st."""
    after = datetime.combine(end + timedelta(days=1), time(), UTC)
    return {"start": datetime.combine(start, time(), UTC).isoformat(), "end": after.isoformat()}


def _delivered(body: dict[str, Any], li: LineItem, line: BookedLine, proposal: Proposal) -> None:
    """What arrives after the booking: creative, buyer data and other systems' ids."""
    if line.assets:
        body["assets"] = [asset(a.model_dump(mode="json")) for a in line.assets]
    if line.segments or line.suppression_list:
        body.setdefault(li.channel, {})["buyer_supplied"] = {
            **({"segments": [s.model_dump(mode="json", exclude_none=True) for s in line.segments]}),
            **({"suppression_list": line.suppression_list} if line.suppression_list else {}),
        }
    if li.channel == "service":
        return
    deal = mechanism(line.selections) in DEALS
    namespace = proposal.seller.domain or proposal.seller.registry_id
    body["external_references"] = [
        {
            "system": "openproposal",
            **({"namespace": namespace} if namespace else {}),
            "id": line.deal_id,
            "reference_type": "deal" if deal else "order",
        },
        *(
            {
                **{k: v for k, v in r.items() if k != "role"},
                "reference_type": REFERENCE_TYPES.get(r.get("role", ""), r.get("role") or "line"),
            }
            for r in line.external_references
        ),
    ]


def asset(a: dict[str, Any]) -> dict[str, Any]:
    """§5.4.4."""
    approval = {"status": a["approval_status"]}
    if a.get("review_note"):
        approval["reason"] = a["review_note"]
    return {
        "asset_id": a["asset_id"],
        "format": a["format_ref"],
        "content": {"url_or_tag": a["url_or_tag"]},
        "revision": a.get("revision") or 1,
        "submitted_at": a["submitted_at"],
        "approval": approval,
    }


def composed(
    proposal: Proposal,
    lines: list[BookedLine],
    commitment: Commitment | HoldRequest,
    issued_to: dict[str, Any] | None,
    share_template_ref: bool = False,
) -> str:
    """The record_digest of a composition (§4.1.5), for a commitment, its acceptance or a hold."""
    body = _head(proposal, issued_to, share_template_ref)
    by_id = {bl.line_item_id: bl for bl in lines}
    body["line_items"] = []
    for li in proposal.line_items:
        if li.line_item_id in by_id:
            out = offered(li)
            write(out, li, by_id[li.line_item_id], commitment, issued_to)
            body["line_items"].append(out)
    return record_digest(body, list(by_id))


def _trim(value: Any) -> Any:
    """Optional lists and objects nobody filled in are left out, as the spec's examples do."""
    if isinstance(value, list):
        return [_trim(v) for v in value]
    if not isinstance(value, dict):
        return value
    keep = ("included", "available", "line_items", "assent")
    out = {k: _trim(v) for k, v in value.items()}
    return {k: v for k, v in out.items() if v not in ([], {}) or k in keep}


def issued_to(
    buyer: Buyer | None = None,
    route: list[RouteNode] | None = None,
    allowed_seats: list[Seat] | None = None,
    advertiser: str | None = None,
) -> dict[str, Any]:
    """Who the seller issued the proposal to (spec §4.1.4): the buyer as a Party, or the route's nodes.
    With a buyer, the advertiser it acts for. A buyer that is an advertiser is its own.
    Never the store's own buyer_id or route_id."""
    if route is not None:
        out: dict[str, Any] = {"nodes": [n.model_dump(mode="json", exclude_none=True) for n in route]}
        if allowed_seats:
            out["allowed_seats"] = [s.model_dump(mode="json") for s in allowed_seats]
        return {"route": out}
    if buyer is None:
        return {"buyer": {}}
    party: dict[str, Any] = {"legal_name": buyer.name}
    if buyer.domain:
        party = {"domain": buyer.domain, **party}
    if buyer.seats:
        party["seats"] = [s.model_dump(mode="json") for s in buyer.seats]
    if advertiser:
        body = buyer.advertiser_parties[advertiser].model_dump(mode="json", exclude_none=True)
        return {"buyer": party, "advertiser": {k: v for k, v in body.items() if v != []}}
    if buyer.kind == "advertiser" and buyer.domain:
        return {"buyer": party, "advertiser": {"domain": buyer.domain, "legal_name": buyer.name}}
    return {"buyer": party}


def line_status(
    li: LineItem,
    proposal: Proposal,
    booking: Booking | None,
    left: int | None,
    at: datetime | None,
    held: bool = False,
) -> str:
    """Spec §5.1: a line's status is independent of its proposal's.

    One line can be withdrawn, sell out or have its price lapse while the rest stay live;
    lines left out of an agreed subset are no longer on offer. A line this buyer holds is not sold out
    to it, even when the hold took the last units (§4.3).
    """
    lid = li.line_item_id
    if lid in proposal.withdrawn_lines:
        return "withdrawn"
    if booking and booking.reserves_inventory():
        if any(bl.line_item_id == lid for bl in booking.lines):
            return "agreed" if booking.state == "booked" else "under_review"
        return "withdrawn"
    if booking and booking.state == "cancelled":  # it stays agreed; the order records the cancellation
        return "agreed" if any(bl.line_item_id == lid for bl in booking.lines) else "withdrawn"
    if proposal.status not in ("published", "under_review"):
        return proposal.status
    if left == 0 and not held:
        return "sold_out"
    validity = [p.price_valid_until for p in li.pricing]
    if at is not None and all(v is not None and at > v for v in validity):
        return "expired"
    return proposal.status


# One pricing[] entry as the Summary shows it (§2.1): no floor or price_valid_until.
SUMMARY_PRICE = {"pricing_id", "cost_method", "gross_rate", "agreed_rate", "currency"}


def summary(proposal: Proposal, issued_to: dict[str, Any] | None = None) -> dict[str, Any]:
    """The Summary Representation (§2.1): enough for a buying agent to screen many shelves. A field
    whose options come from a collection names it and does not list them."""
    return {
        "proposal_id": proposal.proposal_id,
        "name": proposal.name,
        "version": proposal.version,
        "seller": proposal.seller.model_dump(mode="json", exclude_none=True),
        "issued_to": issued_to or {},
        "status": proposal.status,
        "description": proposal.description,
        "offer_window": proposal.offer_window.model_dump(mode="json", exclude_none=True),
        "sold_as": _trim(proposal.sold_as.model_dump(mode="json", exclude_none=True)),
        "line_items": [_summary_line(li) for li in proposal.line_items],
    }


def _summary_line(li: LineItem) -> dict[str, Any]:
    outlets = li.selectable("properties")
    sources = {
        key: {"available_from": sel.available_from.model_dump(exclude_none=True)}
        for key in ("properties", "audiences")
        if (sel := li.selectable(key)) and sel.available_from
    }
    body: dict[str, Any] = {
        "line_item_id": li.line_item_id,
        "name": li.name,
        "channel": li.channel,
        "medium": li.medium,
        "content_scope": li.content_scope.model_dump(exclude_none=True) if li.content_scope else None,
        "pricing": [p.model_dump(mode="json", include=SUMMARY_PRICE, exclude_none=True) for p in li.pricing],
        "commitment": li.commitment.model_dump(exclude_none=True) if li.commitment else None,
        "guarantee": li.guarantee.model_dump(exclude_none=True, include={"delivery_type", "metrics"})
        if li.guarantee
        else None,
    }
    body = {k: v for k, v in _trim(body).items() if v is not None}
    if li.channel == "service":
        return {**body, "service": li.service.model_dump(exclude_none=True) if li.service else {}}
    return {
        **body,
        "properties": {
            "names": [
                p.get("name", p.get("id")) if isinstance(p, dict) else p
                for p in (outlets.available if outlets else [])
            ],
            **sources.pop("properties", {}),
        },
        **sources,
        "formats": {"included": _included(li.formats)},
        "transaction_mechanism": {"included": _included(li.transaction_mechanism) or ["direct_io"]},
    }


def product(li: LineItem) -> dict[str, Any]:
    """What a line is, without what it costs, what must be spent or what is promised for it."""
    return {k: v for k, v in _summary_line(li).items() if k not in ("pricing", "commitment", "guarantee")}


def without_prices(body: dict[str, Any], lines: list[LineItem]) -> dict[str, Any]:
    """A proposal as a marketplace lists it when the price is on request."""
    kept = {k: v for k, v in body.items() if k not in ("sold_as", "negotiation_history", "assent")}
    return {**kept, "line_items": [product(li) for li in lines]}


def _included(value: Any) -> list[Any]:
    if isinstance(value, Selectable):
        return value.included
    if value is None:
        return []
    return value if isinstance(value, list) else [value]
