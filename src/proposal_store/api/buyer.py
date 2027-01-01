"""The buy-side surface: the four OpenProposal verbs, status, and custom requests.

Every route here answers only for proposals issued to the caller. Optional
buyer context (suitability, category) filters results and is never stored.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

from fastapi import APIRouter, Body, Depends, Query
from pydantic import BaseModel, Field

from ..core.supply import chains
from ..core.usage import Usage
from ..errors import Conflict, Invalid, NotFound
from ..models import (
    BuyerKind,
    ChangeRequest,
    Commitment,
    Counter,
    CustomRequest,
    Decline,
    Hold,
    HoldRequest,
    IssueReport,
    PriceAsk,
    Principal,
    Proposal,
    QuoteRequest,
    SelectRequest,
    SupplyRequest,
)
from ..store import ProposalStore
from ..taxonomy import category_id, prohibited
from .deps import counterparty, get_store

router = APIRouter(prefix="/op/v1", tags=["buyer"])


class ProposalQuery(BaseModel):
    view: Literal["summary", "full"] = "summary"
    channels: list[str] | None = None
    context: dict[str, Any] = Field(
        default_factory=dict, description="Not stored. e.g. {'category': 'alcohol'}"
    )


class RequestIn(BaseModel):
    message: str = Field(min_length=1, max_length=5000)
    context: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = Field(
        default=None, min_length=8, max_length=255, description="Send the same key to repeat safely."
    )


class ReplyIn(BaseModel):
    message: str = Field(min_length=1, max_length=5000)
    client: str | None = Field(
        default=None,
        description="The client this is for, by domain. A passport already says it.",
    )
    idempotency_key: str | None = Field(
        default=None, min_length=8, max_length=255, description="Send the same key to repeat safely."
    )


class AccessRequestIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    domain: str = Field(
        min_length=1, pattern=r"\S", description="Your registrable domain; proposals name you by it."
    )
    kind: BuyerKind = BuyerKind.AGENCY
    advertisers: list[str] = Field(default_factory=list)


def signed_in(who: Principal) -> bool:
    """Whether a person signed in from an assistant, which can look and ask but not agree (§ 6.4)."""
    return who.passport is not None and who.passport.person is not None


async def recheck(store: ProposalStore, who: Principal) -> None:
    """Just before an agent's deal is booked, or a person is asked to approve one: the passport has not been
    cancelled (§ 7.3)."""
    if who.passport:
        await store.passports.still_good(who.passport)


def _asked(counter: Counter) -> list[str]:
    return [ask.line_item_id for ask in (*counter.asks, *counter.metrics, *counter.materials_due)]


def _matches(p: Proposal, channels: list[str] | None, context: dict[str, Any]) -> bool:
    if channels and not any(li.channel in channels for li in p.line_items):
        return False
    category = context.get("category")
    return not (category and category_id(category) in prohibited(p.line_items))


def _list(store: ProposalStore, who: Principal, q: ProposalQuery) -> dict[str, Any]:
    items = [p for p in store.distribution.visible_to(who) if _matches(p, q.channels, q.context)]
    usage = Usage(store.book)
    return {"proposals": [store.distribution.render_for(who, p, q.view == "summary", usage) for p in items]}


@router.get("/proposals")
def get_proposals(
    view: Literal["summary", "full"] = "summary",
    channel: list[str] | None = Query(default=None),
    who: Principal = Depends(counterparty),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    return _list(store, who, ProposalQuery(view=view, channels=channel))


@router.post("/proposals/query")
def query_proposals(
    q: ProposalQuery, who: Principal = Depends(counterparty), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    return _list(store, who, q)


@router.get("/proposals/{proposal_id}")
async def get_proposal(
    proposal_id: str,
    version: int | None = Query(
        default=None, ge=1, description="An earlier version, as it stood when it was replaced (spec §4.1.2)."
    ),
    who: Principal = Depends(counterparty),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    if version is None:
        return store.distribution.render_for(who, await store.distribution.open(who, proposal_id))
    return store.distribution.render_for(who, store.distribution.get_version_for(who, proposal_id, version))


@router.get("/proposals/{proposal_id}/catalog")
def browse_catalog(
    proposal_id: str,
    line_item_id: str,
    field: str = "audiences",
    q: str | None = None,
    taxonomy_id: str | None = None,
    provenance: str | None = None,
    min_scale: int | None = None,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    who: Principal = Depends(counterparty),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """Search the collection a line's options come from (spec §2.2), at the version the line pins."""
    proposal = store.distribution.to_deal(who, proposal_id, [line_item_id])
    return store.book.catalog.browse(
        proposal,
        line_item_id,
        field,
        q=q,
        taxonomy_id=taxonomy_id,
        provenance=provenance,
        min_scale=min_scale,
        offset=offset,
        limit=limit,
    )


@router.post("/proposals/{proposal_id}/quote")
def quote(
    proposal_id: str,
    body: QuoteRequest,
    who: Principal = Depends(counterparty),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """What a composition costs, with nothing reserved. Accept the same choices to book it."""
    proposal = store.distribution.to_deal(who, proposal_id, body.line_item_ids)
    quoted = store.gateway.quote(proposal, body)
    store.distribution.render_for(who, proposal, summary=True)  # notes that this buyer saw its prices
    return quoted


@router.post("/proposals/{proposal_id}/price")
async def ask_for_price(
    proposal_id: str,
    body: PriceAsk,
    who: Principal = Depends(counterparty),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """The proposal, with its price once the buyer may see it."""
    return store.distribution.render_for(who, await store.distribution.ask_price(who, proposal_id, body))


@router.post("/proposals/{proposal_id}/select")
def select(
    proposal_id: str,
    body: SelectRequest,
    who: Principal = Depends(counterparty),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """Picks from a catalog, written out in full in the version this returns. Accept that version."""
    proposal = store.distribution.to_deal(who, proposal_id, list(body.selections))
    return store.distribution.render_for(who, store.gateway.select(proposal, who, body))


@router.post("/proposals/{proposal_id}/hold", status_code=201)
async def hold(
    proposal_id: str,
    body: HoldRequest,
    who: Principal = Depends(counterparty),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """Hold the units a composition needs until `hold_expires_at` (spec §5.1.3). Accepting converts it."""
    return hold_view(
        await store.gateway.hold(store.distribution.to_deal(who, proposal_id, body.line_item_ids), who, body)
    )


@router.post("/proposals/{proposal_id}/hold/release")
def release_hold(
    proposal_id: str, who: Principal = Depends(counterparty), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    proposal = store.distribution.to_deal(who, proposal_id, needs_price=False)
    released = store.gateway.release_holds(proposal.proposal_id, f"{who.kind}:{who.id}", "released by buyer")
    return {"released": [hold_view(h) for h in released]}


@router.post("/proposals/{proposal_id}/supply")
async def supply(
    proposal_id: str,
    body: SupplyRequest,
    who: Principal = Depends(counterparty),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """Creative (assets[]) and audience data (segments, suppression list) for booked lines."""
    booking = await store.gateway.supply(
        store.distribution.to_deal(who, proposal_id, list(body.lines)), who, body
    )
    return order_view(store, booking)


@router.post("/proposals/{proposal_id}/accept", status_code=201)
async def accept(
    proposal_id: str,
    commitment: Commitment,
    who: Principal = Depends(counterparty),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    proposal = store.distribution.to_deal(who, proposal_id, commitment.line_item_ids)
    await recheck(store, who)
    if commitment.version is None:
        raise Invalid(
            "name the proposal version you read, as version (spec §4.1.2)",
            reason="version_required",
            version=proposal.version,
        )
    if signed_in(who):
        made = store.book.booking_by_key(commitment.idempotency_key)
        if made and made.proposal_id == proposal_id:
            return order_view(store, made)
        digest = await store.gateway.ready(proposal, who, commitment)
        exact = commitment.model_copy(update={"version": proposal.version, "record_digest": digest})
        raise store.signin.ask(who, "accept", proposal_id, exact.model_dump(mode="json"))
    booking = await store.gateway.accept(proposal, who, commitment)
    if who.passport:
        store.book.log(proposal_id, "passport.accepted", f"{who.kind}:{who.id}", who.passport.evidence())
        if booking.commitment == commitment:  # not a retry that asks for something else
            store.book.keep_signed(booking, {**who.passport.evidence(), **who.passport.signed_message()})
    return order_view(store, booking)


@router.post("/proposals/{proposal_id}/counter")
async def counter(
    proposal_id: str,
    body: Counter,
    who: Principal = Depends(counterparty),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    proposal = store.distribution.to_deal(who, proposal_id, _asked(body))
    return store.distribution.render_for(who, await store.distribution.counter(proposal, who, body))


@router.post("/proposals/{proposal_id}/decline")
async def decline(
    proposal_id: str,
    body: Decline | None = None,
    who: Principal = Depends(counterparty),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    proposal = store.distribution.to_deal(who, proposal_id, needs_price=False)
    return store.distribution.render_for(
        who, await store.distribution.decline(proposal, who, body or Decline())
    )


@router.get("/proposals/{proposal_id}/status")
async def status(
    proposal_id: str, who: Principal = Depends(counterparty), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    proposal = store.distribution.to_deal(who, proposal_id, needs_price=False)
    out: dict[str, Any] = {"proposal_id": proposal_id, "status": proposal.status, "version": proposal.version}
    if proposal.booking_id:
        out["booking"] = order_view(store, await store.gateway.refresh(proposal.booking_id))
    out["holds"] = [hold_view(h) for h in store.book.holds(proposal_id=proposal_id)]
    return out


@router.post("/proposals/{proposal_id}/changes")
async def change_order(
    proposal_id: str,
    body: ChangeRequest,
    who: Principal = Depends(counterparty),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """Ask to change or cancel a booked order."""
    proposal = store.distribution.to_deal(who, proposal_id, needs_price=False)
    await recheck(store, who)
    if signed_in(who):
        if not proposal.booking_id:
            raise Conflict("this proposal has no order to change; accept or counter it instead")
        store.changes.preview(proposal.booking_id, body)  # refuses what can't be done
        raise store.signin.ask(who, "change", proposal_id, body.model_dump(mode="json"))
    booking = await store.changes.ask(proposal, who, body)
    if who.passport:
        evidence = {**who.passport.evidence(), "change_id": booking.changes[-1].change_id}
        store.book.log(proposal_id, "passport.changed", f"{who.kind}:{who.id}", evidence)
    return order_view(store, booking)


class ChangeReply(BaseModel):
    answer: Literal["approve", "decline"]
    note: str | None = Field(default=None, max_length=500, description="With `decline`: why, for the seller.")


@router.post("/proposals/{proposal_id}/changes/{change_id}")
async def answer_change(
    proposal_id: str,
    change_id: str,
    body: ChangeReply,
    who: Principal = Depends(counterparty),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """Say yes or no to a change the seller asked for, or take back one of your own."""
    proposal, me = store.distribution.to_deal(who, proposal_id, needs_price=False), f"{who.kind}:{who.id}"
    if not proposal.booking_id:
        raise NotFound(f"no change {change_id} on this proposal")
    if body.answer == "approve":
        await recheck(store, who)
        if signed_in(who):
            waiting = [c for c in store.book.booking(proposal.booking_id).changes if c.change_id == change_id]
            if not waiting or waiting[0].state != "waiting":
                raise NotFound(f"no change {change_id} is waiting on this proposal")
            raise store.signin.ask(who, "answer", proposal_id, {"change_id": change_id})
        booking = await store.changes.approve(proposal.booking_id, change_id, me)
    else:
        booking = store.changes.decline(proposal.booking_id, change_id, me, body.note)
    if who.passport:
        evidence = {**who.passport.evidence(), "change_id": change_id}
        store.book.log(proposal_id, "passport.changed", me, evidence)
    return order_view(store, booking)


def request_view(store: ProposalStore, r: CustomRequest) -> dict[str, Any]:
    """A request as its buyer reads it: the conversation, and whose move it is."""
    turn = store.distribution.turn(r)
    shown = {"by", "kind", "text", "agent", "proposal_id", "version", "at"}
    return {
        "request_id": r.request_id,
        "status": r.status,
        "waiting_on": turn if turn in ("buyer", "seller") else None,
        "outcome": turn if turn in ("won", "closed") else None,
        "proposal_id": r.proposal_id,
        **({"price_for": r.price_for.proposal_id} if r.price_for else {}),
        "created_at": r.created_at,
        "messages": [m.model_dump(mode="json", include=shown, exclude_none=True) for m in r.messages],
    }


@router.post("/requests", status_code=201)
async def submit_request(
    body: RequestIn, who: Principal = Depends(counterparty), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    key = body.idempotency_key
    return request_view(store, await store.distribution.submit_request(who, body.message, body.context, key))


@router.get("/requests")
def my_requests(
    who: Principal = Depends(counterparty), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    return {"requests": [request_view(store, r) for r in store.distribution.requests_for(who)]}


@router.get("/requests/{request_id}")
def my_request(
    request_id: str, who: Principal = Depends(counterparty), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    return request_view(store, store.distribution.request_for(who, request_id))


@router.post("/requests/{request_id}/reply")
async def reply(
    request_id: str,
    body: ReplyIn,
    who: Principal = Depends(counterparty),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """Answer the seller's question, or ask for a change to the proposal it sent."""
    said = await store.distribution.reply(who, request_id, body.message, body.client, body.idempotency_key)
    return request_view(store, said)


@router.post("/requests/{request_id}/withdraw")
async def walk_away(
    request_id: str,
    body: Decline | None = None,
    who: Principal = Depends(counterparty),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    reason = body.reason if body else None
    return request_view(store, await store.distribution.walk_away(who, request_id, reason))


@router.post("/routes/reports", tags=["routes"])
async def route_reports(
    payload: dict[str, Any] = Body(...),
    who: Principal = Depends(counterparty),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """For demand routes (route key): decisions, creative and win/loss coming back. The route's
    adapter reads its own format; the default is {"reports": [...]}."""
    return await store.distribution.receive_reports(who, payload)


@router.post("/access-requests", status_code=202, tags=["onboarding"])
def request_access(body: AccessRequestIn, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    buyer = store.distribution.request_access(body.name, body.domain.strip(), body.kind, body.advertisers)
    return {"buyer_id": buyer.buyer_id, "status": buyer.status}


def issue_view(issue: Any) -> dict[str, Any]:
    return {
        **issue.model_dump(mode="json", exclude={"report", "reported_by"}),
        **issue.report.model_dump(mode="json", exclude={"idempotency_key"}),
    }


@router.post("/proposals/{proposal_id}/problems", status_code=201)
def report_problem(
    proposal_id: str,
    body: IssueReport,
    who: Principal = Depends(counterparty),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """Report a problem on a booked order."""
    _, issue = store.issues.report(store.distribution.to_deal(who, proposal_id, needs_price=False), who, body)
    return issue_view(issue)


def order_view(store: ProposalStore, booking: Any) -> dict[str, Any]:
    """The booking, with what the buyer may do to it now."""
    return {**booking_view(booking, chains(store, booking)), "allowed": store.changes.allowed(booking)}


def _side(actor: str) -> str:
    return actor.split(":", 1)[0].replace("operator", "seller")


def booking_view(booking: Any, chain: Callable[[str, str | None], Any] | None = None) -> dict[str, Any]:
    """A booking as the buyer sees it: deal ids, the supply chain each deal's bid requests have to agree
    with, and delivery, not the seller's internal refs."""

    def carried(line_item_id: str, connection_id: str | None) -> dict[str, Any]:
        found = chain(line_item_id, connection_id) if chain and booking.state == "booked" else None
        return {"schain": found} if found else {}

    deals: dict[str, list[dict[str, Any]]] = {}  # the id to bid on, per system that was sent the deal
    for step in booking.steps:
        for r in step.external_references:
            if r.get("role") == "deal" and r.get("line_item_id") and booking.state == "booked":
                sent = carried(r["line_item_id"], step.connection_id)
                deals.setdefault(r["line_item_id"], []).append(
                    {"system": step.name, "deal_id": r["deal_id"], **sent}
                )
    # why a system refused it is for the seller, and names its systems
    failed = "the seller's systems have not taken this order yet" if booking.state == "failed" else None
    return {
        "booking_id": booking.booking_id,
        "proposal_id": booking.proposal_id,
        "state": booking.state,
        "total": booking.total,
        "currency": booking.commitment.currency,
        "correlation_id": booking.correlation_id,
        "idempotency_key": booking.idempotency_key,
        "flight_start": booking.commitment.flight_start,
        "flight_end": booking.commitment.flight_end,
        "error": failed or booking.error,
        "booked_in": booking.booked_in,
        "lines": [
            {
                "line_item_id": bl.line_item_id,
                "deal_id": (bl.deal_id or None) if booking.state == "booked" else None,
                "deals": deals.get(bl.line_item_id, []),
                **carried(bl.line_item_id, bl.connection_id),
                "booked_in": bl.booked_in if booking.state == "booked" else None,
                "amount": bl.amount,
                "units": bl.units,
                "bonus_units": bl.bonus_units,
                "agreed_rate": bl.agreed_rate,
                "delivered_units": bl.delivered_units,
                "assets": [a.model_dump(mode="json", exclude={"ad_server_ref"}) for a in bl.assets],
                "segments": len(bl.segments),
                "suppression_list": bl.suppression_list is not None,
            }
            for bl in booking.lines
        ],
        "changes": [
            {
                **c.model_dump(
                    mode="json",
                    include={
                        *("change_id", "state", "asked_at", "decided_at"),
                        *("note", "before", "after", "version", "cancellation"),
                    },
                ),
                "asked_by": _side(c.asked_by),
                "decided_by": _side(c.decided_by) if c.decided_by else None,
                "cancel": c.request.cancel,
                "reason": c.request.reason,
            }
            for c in booking.changes
        ],
        "problems": [issue_view(i) for i in booking.issues],
    }


def hold_view(hold: Hold) -> dict[str, Any]:
    return {
        "hold_id": hold.hold_id,
        "proposal_id": hold.proposal_id,
        "state": hold.state,
        "scope": hold.scope,
        "lines": hold.lines,
        "hold_expires_at": hold.hold_expires_at,
        "requested_at": hold.requested_at,
        "closed_at": hold.closed_at,
        "reason": hold.reason,
    }
