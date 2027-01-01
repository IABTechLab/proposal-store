"""The publisher's surface: shelf, issuing, approvals, requests, partners and settings.

Every route needs an operator key. The web console is a client of this API.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..adapters.base import Account, ExecutionAdapter
from ..adapters.connections import Connection
from ..adapters.files import read_file
from ..core.catalog import Collection, public
from ..core.supply import chains
from ..core.usage import Usage
from ..core.workflow import Step
from ..errors import Conflict, Invalid, NotFound, StoreError
from ..models import (
    SELECTABLE_FIELDS,
    SELLER_MEASURED,
    Audience,
    Booking,
    BookingState,
    Buyer,
    ChangeRequest,
    CustomRequest,
    Decline,
    Delta,
    IssueTo,
    LineItem,
    Offer,
    OrderChange,
    PolicyRule,
    Principal,
    Promotion,
    Proposal,
    Route,
    Selectable,
    Stage,
    TemplateInput,
    seller_declared,
)
from ..modules import Activation, CreativeRules
from ..passport import Access, b64url, still_matches, thumbprint
from ..registry import suggest_buyer
from ..store import ProposalStore
from .buyer import booking_view
from .deps import get_store, operator

router = APIRouter(prefix="/admin/v1", tags=["admin"], dependencies=[Depends(operator)])


class ReasonIn(BaseModel):
    reason: str | None = None


def actor(who: Principal) -> str:
    return f"operator:{who.id}"


# --- overview ----------------------------------------------------------------


@router.get("/overview")
def overview(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    proposals = store.book.proposals()
    bookings = store.book.bookings()
    by_stage: dict[str, int] = {}
    for p in proposals:
        by_stage[p.stage.value] = by_stage.get(p.stage.value, 0) + 1
    booked = [b for b in bookings if b.state == BookingState.BOOKED]
    return {
        "store": store.info(),
        "templates": len(store.book.templates()),
        "proposals": len(proposals),
        "by_stage": by_stage,
        "booked_value": round(sum(b.total for b in booked), 2),
        "booked_count": len(booked),
        "pending_approvals": sum(
            1 for b in bookings if b.state == BookingState.PENDING_APPROVAL or _asked(b) is not None
        ),
        "open_problems": sum(1 for b in bookings for i in b.issues if i.state != "resolved"),
        "stuck_bookings": sum(1 for b in bookings if _stuck(store, b)),
        "open_requests": sum(
            1 for r in store.distribution.requests() if store.distribution.turn(r) == "seller"
        ),
        "pending_buyers": sum(1 for b in store.identity.buyers() if b.status == "pending"),
    }


@router.get("/inventory")
async def inventory(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    """Inventory a template can be built from: each connected ad server's units for the channels it
    books (tagged `attributes.connection_id`), or the .env adapter's when none is connected."""
    return {
        "adapter": store.execution.label if store.execution.configured() else store.info()["execution_label"],
        "units": [u.model_dump() for u in await store.execution.source()],
    }


# --- ad server connections --------------------------------------------------------


class ConnectionIn(BaseModel):
    name: str = Field(min_length=1)
    type: str
    channels: list[str] = Field(default_factory=list)
    default: bool = False
    every_order: bool = False
    active: bool = True
    config: dict[str, str] = Field(default_factory=dict)


def _in_use(store: ProposalStore, connection_id: str) -> bool:
    return any(
        connection_id in {*(bl.connection_id for bl in b.lines), *(s.connection_id for s in b.steps)}
        for b in store.book.bookings()
    )


def _has_audiences(store: ProposalStore, conn: Connection) -> bool:
    """Whether the publisher's audiences can be read from this system."""
    try:
        adapter = store.connections.adapter(conn)
    except (StoreError, ValueError):  # not set up yet
        return False
    return type(adapter).audiences is not ExecutionAdapter.audiences


@router.get("/connections")
def list_connections(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    info = store.info()
    fallback = store.settings.execution_label or store.execution.fallback.label
    return {
        "connections": [
            {
                **store.connections.view(c),
                "in_use": _in_use(store, c.connection_id),
                "audiences": _has_audiences(store, c),
            }
            for c in store.connections.list()
        ],
        "types": store.connections.types_view(),
        "fallback": {"name": store.execution.fallback.name, "label": fallback},
        "execution_label": info["execution_label"],
    }


@router.put("/connections/{connection_id}")
def save_connection(
    connection_id: str, body: ConnectionIn, store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    conn = Connection.model_validate({**body.model_dump(), "connection_id": connection_id})
    return store.connections.view(store.connections.save(conn))


@router.delete("/connections/{connection_id}")
def delete_connection(connection_id: str, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    store.connections.delete(connection_id, in_use=_in_use(store, connection_id))
    return {"deleted": connection_id}


@router.post("/connections/{connection_id}/test")
async def test_connection(connection_id: str, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    """Reach the system and read its inventory, without booking anything."""
    conn = store.connections.get(connection_id)
    try:
        units = await store.connections.adapter(conn).source()
    except Exception as exc:  # noqa: BLE001 - report any failure to the person testing
        message = exc.message if isinstance(exc, StoreError) else str(exc) or type(exc).__name__
        return {"ok": False, "error": message}
    channels = sorted({u.channel for u in units})
    return {
        "ok": True,
        "units": len(units),
        "channels": channels,
        "mode": store.connections.view(conn)["mode"],
    }


@router.get("/connections/{connection_id}/audiences")
async def system_audiences(connection_id: str, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    """The publisher's audiences in this system, as catalog entries. Nothing is saved. `activation` is how
    a line targets one there, and buyers never see it."""
    conn = store.connections.get(connection_id)
    found = await store.connections.adapter(conn).audiences()
    entries = [
        {
            "id": f"{conn.type}:{s.ref}",
            "name": s.name,
            "provenance": "first_party",
            **({"addressable_scale": s.size} if s.size else {}),
            "activation": {"route": "ad_server", "ref": s.ref, "name": s.name},
        }
        for s in found
    ]
    return {"origin": conn.name, "entries": entries}


# --- workflow --------------------------------------------------------------------


class WorkflowIn(BaseModel):
    steps: list[Step]


def _workflow_view(store: ProposalStore) -> dict[str, Any]:
    listed = list_connections(store)
    return {
        "steps": [
            {**s.model_dump(mode="json"), "label": store.workflow.label(s)} for s in store.workflow.steps()
        ],
        "connections": listed["connections"],
        "types": listed["types"],
    }


@router.get("/workflow")
def get_workflow(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    """What happens when a buyer accepts: approvals and systems, in order."""
    return _workflow_view(store)


@router.put("/workflow")
def save_workflow(body: WorkflowIn, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    """Replace the steps. Orders already under way keep the steps they started with."""
    store.workflow.save(body.steps)
    return _workflow_view(store)


# --- line items ----------------------------------------------------------------


async def line_views(store: ProposalStore, line_ids: list[str]) -> list[dict[str, Any]]:
    """Line items with their price, stock, the proposals that hold them and who has been sent one."""
    book, usage, holders = store.book, Usage(store.book), store.book.holders()
    aliases, sent = book.library.aliases(), {}
    for p in book.proposals():
        if p.stage in (Stage.DECLINED, Stage.WITHDRAWN, Stage.EXPIRED, Stage.FAILED):
            continue
        copy = {
            "proposal_id": p.proposal_id,
            "template_id": p.template_id,
            "audience": p.audience.model_dump(mode="json"),
            "audience_name": audience_name(store, p.audience),
            "stage": p.stage.value,
            "changed": await store.distribution.changed(p),
        }
        for li in p.line_items:
            if li.line_item_id not in p.withdrawn_lines:
                line_id = aliases.get(f"{p.template_id}/{li.line_item_id}", li.line_item_id)
                sent.setdefault(line_id, []).append(copy)
    out = []
    for line_id in line_ids:
        record, line = book.library.record(line_id), book.library.get(line_id)
        out.append(
            {
                **line.model_dump(mode="json"),
                "version": record["version"],
                "retired": record["retired"],
                "updated_at": record["updated_at"],
                "stock": usage.capacity("", line),
                "remaining_units": usage.remaining("", line),
                "proposals": holders.get(line_id, []),
                "sent": sent.get(line_id, []),
                "rate_card": book.library.rate_card(line_id),
            }
        )
    return out


@router.get("/line-items")
async def list_line_items(
    include_retired: bool = False, store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    ids = [r["line_item_id"] for r in store.book.library.records(include_retired)]
    return {"line_items": await line_views(store, ids)}


@router.post("/line-items", status_code=201)
async def add_line_item(
    body: LineItem, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    line = LineItem.model_validate(seller_declared(body.model_dump(mode="json")))
    if line.measurement is None:
        line = line.model_copy(update={"measurement": Selectable.model_validate(SELLER_MEASURED)})
    return (await line_views(store, [store.book.library.create(line, actor(who))]))[0]


@router.get("/line-items/{line_item_id}")
async def get_line_item(line_item_id: str, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    return (await line_views(store, [line_item_id]))[0]


@router.put("/line-items/{line_item_id}")
async def revise_line_item(
    line_item_id: str,
    body: LineItem,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    line = LineItem.model_validate(seller_declared(body.model_dump(mode="json")))
    store.book.library.revise(line_item_id, line, actor(who))
    return (await line_views(store, [line_item_id]))[0]


class ListPrice(BaseModel):
    gross_rate: float = Field(ge=0)
    min_rate: float | None = Field(default=None, ge=0, description="The floor. None: no discount.")


class PriceIn(BaseModel):
    year: int | None = Field(
        default=None,
        ge=2000,
        le=2100,
        description="The year these prices are for, and later ones without their own. None: now's.",
    )
    pricing: dict[str, ListPrice] = Field(default_factory=dict, description="By pricing_id.")
    options: dict[str, dict[str, Delta | None]] = Field(
        default_factory=dict, description="By field, what each of the line's own options adds."
    )


@router.put("/line-items/{line_item_id}/price")
async def price_line_item(
    line_item_id: str,
    body: PriceIn,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    sent = body.model_dump(exclude_none=False)
    options = {
        f: {k: {x: y for x, y in d.items() if y is not None} if d else None for k, d in o.items()}
        for f, o in sent["options"].items()
    }
    store.book.library.reprice(line_item_id, sent["pricing"], actor(who), options, body.year)
    return (await line_views(store, [line_item_id]))[0]


class CopyIn(BaseModel):
    name: str | None = Field(default=None, max_length=120)


@router.post("/line-items/{line_item_id}/duplicate", status_code=201)
async def duplicate_line_item(
    line_item_id: str,
    body: CopyIn | None = None,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    made = store.book.library.duplicate(line_item_id, actor(who), body.name if body else None)
    return (await line_views(store, [made]))[0]


@router.post("/line-items/{line_item_id}/retire")
async def retire_line_item(
    line_item_id: str, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    store.book.retire_line(line_item_id, actor(who))
    return (await line_views(store, [line_item_id]))[0]


@router.post("/line-items/{line_item_id}/restore")
async def restore_line_item(
    line_item_id: str, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    store.book.library.set_retired(line_item_id, False, actor(who))
    return (await line_views(store, [line_item_id]))[0]


# --- templates: proposals that have not been sent ---------------------------------


class TemplateIn(BaseModel):
    """A proposal to save without sending it. The other fields are TemplateInput's."""

    model_config = ConfigDict(extra="allow")

    name: str
    description: str
    line_items: list[str | dict[str, Any]] = Field(
        description="Line items by id. A line given in full becomes a new line item."
    )


def read_template(
    store: ProposalStore, body: TemplateIn, template_id: str | None = None
) -> tuple[TemplateInput, dict[str, str]]:
    filled, refs = store.book.compose(body.model_dump(), template_id)
    try:
        data = TemplateInput.model_validate(filled)
    except ValidationError as exc:
        raise RequestValidationError([{**e, "loc": ("body", *e["loc"])} for e in exc.errors()]) from exc
    if template_id and "price_access" not in (body.model_extra or {}):  # never opened up by leaving it out
        data = data.model_copy(update={"price_access": store.book.price_access(template_id)})
    if data.price_access != "open" and not store.passports.on:
        raise Invalid("this store doesn't take Buyer Passports, so nobody could reach the price")
    return data, refs


def template_view(
    store: ProposalStore,
    template: Any,
    usage: Usage | None = None,
    copies: list[Proposal] | None = None,
) -> dict[str, Any]:
    """A list passes `usage` and each template's `copies`, so it reads the store once and not per template."""
    usage = usage or Usage(store.book)
    body = template.model_dump(mode="json")
    if copies is None:
        copies = store.book.proposals(template_id=template.template_id)
    body["issued"] = len(copies)
    body["booked"] = sum(1 for p in copies if p.stage in (Stage.BOOKED, Stage.LIVE))
    for line in body["line_items"]:
        source = next(li for li in template.line_items if li.line_item_id == line["line_item_id"])
        line["remaining_units"] = usage.remaining(template.template_id, source)
        line["library_id"] = store.book.library.key(template.template_id, line["line_item_id"])
    return body


@router.get("/templates")
def list_templates(
    include_retired: bool = False, store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    usage = Usage(store.book)
    copies: dict[str, list[Proposal]] = {}
    for p in store.book.proposals():
        copies.setdefault(p.template_id, []).append(p)
    templates = store.book.templates(include_retired)
    return {"templates": [template_view(store, t, usage, copies.get(t.template_id, [])) for t in templates]}


@router.post("/templates", status_code=201)
async def shelve(
    body: TemplateIn, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    data, refs = read_template(store, body)
    template = await store.book.shelve(data, actor(who), refs)
    await store.distribution.offer_new(template, actor(who))
    return template_view(store, template)


@router.get("/templates/{template_id}")
def get_template(template_id: str, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    return template_view(store, store.book.template(template_id))


@router.put("/templates/{template_id}")
async def revise(
    template_id: str,
    body: TemplateIn,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    before = store.book.template(template_id)
    data, refs = read_template(store, body, template_id)
    template = await store.book.revise_template(template_id, data, actor(who), refs)
    problems = []
    if (before.price_access == "open") != (template.price_access == "open"):
        problems = await store.distribution.relist(template_id, actor(who))
    await store.distribution.offer_new(template, actor(who))  # one that couldn't go before may go now
    return {**template_view(store, template), "problems": problems}


@router.post("/templates/{template_id}/retire")
def retire(
    template_id: str, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    return template_view(store, store.book.retire(template_id, actor(who)))


class IssueIn(BaseModel):
    audiences: list[IssueTo] = Field(min_length=1)
    line_item_ids: list[str] | None = None
    valid_until: datetime | None = None


@router.post("/templates/{template_id}/issue", status_code=201)
async def issue(
    template_id: str,
    body: IssueIn,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    issued = await store.distribution.issue(
        template_id, body.audiences, actor(who), body.line_item_ids, body.valid_until
    )
    return {"proposals": [proposal_view(store, p) for p in issued]}


# --- proposals -----------------------------------------------------------------


def proposal_view(
    store: ProposalStore, p: Proposal, detail: bool = False, usage: Usage | None = None
) -> dict[str, Any]:
    body = p.model_dump(mode="json")
    body["status"] = p.status
    body["audience_name"] = audience_name(store, p.audience)
    body["holds"] = [h.model_dump(mode="json") for h in store.book.holds(proposal_id=p.proposal_id)]
    body["line_status"] = {
        li["line_item_id"]: li["status"] for li in store.distribution.render(p, usage=usage)["line_items"]
    }
    body["booking"] = None
    if p.booking_id:
        body["booking"] = store.book.booking(p.booking_id).model_dump(mode="json")
    if detail:
        body["signed"] = signed_view(store, p.booking_id) if p.booking_id else None
        body["win_loss"] = store.book.win_loss(p.proposal_id)
        body["events"] = [e.model_dump(mode="json") for e in store.book.events(p.proposal_id)]
        body["wire"] = store.distribution.as_listed(p, store.distribution.render(p))
        body["via_name"] = audience_name(store, Audience(kind="route", id=p.via)) if p.via else None
    return body


def signed_view(store: ProposalStore, booking_id: str) -> dict[str, Any] | None:
    """Who signed the order, and whether the kept message still matches. Never the message: it holds the
    buyer's proof."""
    kept = store.book.signed(booking_id)
    if kept is None:
        return None
    said = {k: kept.get(k) for k in ("buyer", "client", "level", "confirmed_by", "approved_by", "at")}
    return {**said, "matches": still_matches(kept)}


def audience_name(store: ProposalStore, audience: Audience) -> str:
    try:
        if audience.kind == "buyer":
            return store.identity.buyer(audience.id).name
        return store.distribution.route(audience.id).name
    except NotFound:
        return audience.id


@router.get("/proposals")
async def list_proposals(
    stage: Stage | None = None, template_id: str | None = None, store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    items = store.book.proposals(template_id=template_id, stage=stage)
    items.sort(key=lambda p: p.updated_at, reverse=True)
    usage = Usage(store.book)
    return {
        "proposals": [
            {**proposal_view(store, p, usage=usage), "changed": await store.distribution.changed(p)}
            for p in items
        ]
    }


@router.get("/proposals/{proposal_id}")
async def get_proposal(proposal_id: str, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    p = store.book.proposal(proposal_id)
    return {**proposal_view(store, p, detail=True), "changed": await store.distribution.changed(p)}


@router.post("/proposals/{proposal_id}/update")
async def update_proposal(
    proposal_id: str, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    p = await store.distribution.update(proposal_id, actor(who))
    return {**proposal_view(store, p, detail=True), "changed": False}


@router.post("/proposals/{proposal_id}/promote", status_code=201)
async def promote(
    proposal_id: str,
    body: Promotion | None = None,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """Put a custom proposal on the shelf as a new template."""
    template = await store.book.promote(proposal_id, actor(who), body)
    await store.distribution.offer_new(template, actor(who))
    return template_view(store, template)


@router.get("/price-looks")
def price_looks(
    proposal_id: str | None = None,
    buyer_id: str | None = None,
    route_id: str | None = None,
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    return {"looks": store.distribution.price_looks(proposal_id, buyer_id, route_id)}


@router.get("/promotion-candidates")
def promotion_candidates(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    """Custom proposals that sold, biggest first."""
    return {"candidates": store.book.promotion_candidates()}


@router.post("/proposals/{proposal_id}/withdraw")
async def withdraw(
    proposal_id: str, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    return proposal_view(store, await store.distribution.withdraw(proposal_id, actor(who)))


@router.post("/proposals/{proposal_id}/lines/{line_item_id}/withdraw")
async def withdraw_line(
    proposal_id: str,
    line_item_id: str,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    return proposal_view(store, await store.distribution.withdraw_line(proposal_id, line_item_id, actor(who)))


@router.get("/holds")
def list_holds(proposal_id: str | None = None, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    items = sorted(store.book.holds(proposal_id=proposal_id), key=lambda h: h.requested_at, reverse=True)
    return {"holds": [h.model_dump(mode="json") for h in items]}


@router.post("/holds/{hold_id}/release")
def release_hold(
    hold_id: str,
    body: ReasonIn | None = None,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    hold = store.book.hold(hold_id)
    released = store.gateway.release_holds(
        hold.proposal_id,
        actor(who),
        (body.reason if body else None) or "released by seller",
        hold_id=hold_id,
    )
    return {"released": [h.model_dump(mode="json") for h in released]}


# --- bookings and approvals ---------------------------------------------------------


def _stuck(store: ProposalStore, b: Booking) -> bool:
    """Whether a system refused it and someone has to try again: it failed and nothing came after it, or
    it is booked and a CRM or OMS has no record of it."""
    if b.state == BookingState.FAILED:
        p = store.book.proposal(b.proposal_id)
        return p.stage == Stage.FAILED and p.booking_id == b.booking_id
    if any(c.unfinished or c.by_hand for c in b.changes) or any(u.error for u in b.unfinished):
        return True
    return b.state == BookingState.BOOKED and bool(b.unrecorded())


def _asked(b: Booking) -> OrderChange | None:
    """The change the buyer asked for that waits for an answer."""
    mine = (c for c in b.changes if c.state == "waiting" and not c.asked_by.startswith("operator:"))
    return next(mine, None)


def booking_admin_view(store: ProposalStore, b: Booking) -> dict[str, Any]:
    body = b.model_dump(mode="json")
    p = store.book.proposal(b.proposal_id)
    body["proposal_name"] = p.name
    body["audience_name"] = audience_name(store, p.audience)
    body["stuck"] = _stuck(store, b)
    body["placed"] = b.placed()
    body["signed"] = signed_view(store, b.booking_id)
    body["line_names"] = {li.line_item_id: li.name for li in p.line_items}
    return body


@router.get("/bookings")
def list_bookings(
    state: BookingState | None = None, store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    items = sorted(store.book.bookings(state), key=lambda b: b.created_at, reverse=True)
    return {"bookings": [booking_admin_view(store, b) for b in items]}


class ApproveIn(BaseModel):
    step_id: str | None = Field(
        default=None, description="The approval being given; refused if already given."
    )


@router.post("/bookings/{booking_id}/approve")
async def approve(
    booking_id: str,
    body: ApproveIn | None = None,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    return booking_admin_view(
        store, await store.gateway.approve(booking_id, actor(who), body.step_id if body else None)
    )


@router.post("/bookings/{booking_id}/retry")
async def retry(
    booking_id: str, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    return booking_admin_view(store, await store.gateway.retry(booking_id, actor(who)))


@router.post("/bookings/{booking_id}/reject")
async def reject(
    booking_id: str,
    body: ReasonIn | None = None,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """Turn down an order that waits for approval, or cancel one that failed part way."""
    reason = body.reason if body else None
    if store.book.booking(booking_id).state == BookingState.FAILED:
        return booking_admin_view(store, await store.changes.undo(booking_id, actor(who), reason))
    return booking_admin_view(store, await store.gateway.reject(booking_id, actor(who), reason))


@router.post("/bookings/{booking_id}/changes")
async def change_order(
    booking_id: str,
    body: ChangeRequest,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    return booking_admin_view(store, await store.changes.make(booking_id, actor(who), body))


class ChangeAnswer(BaseModel):
    answer: Literal["approve", "decline", "retry", "done"] = Field(
        description="`retry` sends it again to systems that refused it; `done`: a person made it there."
    )
    note: str | None = Field(default=None, description="With `decline`: why, for the buyer.")


@router.post("/bookings/{booking_id}/changes/{change_id}")
async def answer_change(
    booking_id: str,
    change_id: str,
    body: ChangeAnswer,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    changes = store.changes
    if body.answer == "approve":
        booking = await changes.approve(booking_id, change_id, actor(who))
    elif body.answer == "decline":
        booking = changes.decline(booking_id, change_id, actor(who), body.note)
    elif body.answer == "retry":
        booking = await changes.retry(booking_id, change_id)
    else:
        booking = changes.done_by_hand(booking_id, change_id, actor(who))
    return booking_admin_view(store, booking)


class ProblemAnswer(BaseModel):
    answer: Literal["seen", "resolved"]
    note: str | None = Field(default=None, max_length=4000, description="For the buyer; `resolved` needs it.")


@router.post("/bookings/{booking_id}/problems/{issue_id}")
def answer_problem(
    booking_id: str,
    issue_id: str,
    body: ProblemAnswer,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """Tell the buyer its problem was seen, or what was done about it."""
    done = body.answer == "resolved"
    return booking_admin_view(store, store.issues.answer(booking_id, issue_id, actor(who), done, body.note))


@router.get("/bookings/{booking_id}/deals")
async def check_deals(booking_id: str, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    """Ask each system that has the order's deals how they stand. Systems that cannot say are left out."""
    return {"systems": await store.gateway.deals(booking_id)}


@router.get("/bookings/{booking_id}/files/{file_id}")
def order_file(booking_id: str, file_id: str, store: ProposalStore = Depends(get_store)) -> JSONResponse:
    """A file one of the workflow's steps wrote for this order."""
    booking = store.book.booking(booking_id)
    refs = [r for s in booking.steps for r in s.external_references if r.get("role") == "file"]
    if file_id not in {r["id"] for r in refs}:
        raise NotFound(f"no file {file_id} on this order")
    body = read_file(store.storage, file_id)
    headers = {"content-disposition": f'attachment; filename="{body["name"]}"'}
    return JSONResponse(body["content"], headers=headers)


class ReviewIn(BaseModel):
    decision: Literal["approve", "reject"]
    note: str | None = None


@router.post("/bookings/{booking_id}/assets/{asset_id}/review")
async def review_asset(
    booking_id: str,
    asset_id: str,
    body: ReviewIn,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    booking = await store.gateway.review_asset(
        booking_id, asset_id, body.decision == "approve", actor(who), body.note
    )
    return booking_admin_view(store, booking)


# --- reports ---------------------------------------------------------------------


def _report_filters(
    template_id: str | None = None,
    buyer_id: str | None = None,
    connection_id: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict[str, Any]:
    return {
        "template_id": template_id,
        "buyer_id": buyer_id,
        "connection_id": connection_id,
        "date_from": date_from,
        "date_to": date_to,
    }


@router.get("/reports")
def reports(
    filters: dict[str, Any] = Depends(_report_filters), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    """Every booked line: booked, delivered, pacing, clicks and revenue. `connection_id=` (empty)
    picks lines booked through the .env system."""
    return store.reports.rows(**filters)


@router.get("/reports.csv")
def reports_csv(
    filters: dict[str, Any] = Depends(_report_filters), store: ProposalStore = Depends(get_store)
) -> Response:
    return Response(
        store.reports.csv(**filters),
        media_type="text/csv",
        headers={"content-disposition": 'attachment; filename="delivery-report.csv"'},
    )


@router.post("/reports/refresh")
async def refresh_reports(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    """Ask every ad server for its latest delivery and daily report."""
    return await store.reports.refresh()


@router.get("/reports/{booking_id}/daily")
def report_daily(booking_id: str, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    return store.reports.daily(booking_id)


@router.post("/bookings/{booking_id}/refresh")
async def refresh(booking_id: str, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    booking = await store.gateway.refresh(booking_id)
    return booking_view(booking, chains(store, booking))


# --- custom requests -------------------------------------------------------------


def request_view(store: ProposalStore, r: CustomRequest) -> dict[str, Any]:
    """`turn` says whose move it is; `replaces` is the version an answer sent now would replace."""
    buyer = store.identity.buyer(r.buyer_id)
    party = buyer.advertiser_parties.get(store.distribution.client_of(r) or "")
    live = store.distribution.live(r)
    return {
        **r.model_dump(mode="json"),
        "buyer_name": buyer.name,
        "client": party.legal_name if party else r.acting_for or r.client_domain,
        "clients": {a: buyer.advertiser_parties[a].legal_name for a in buyer.advertiser_parties},
        "turn": store.distribution.turn(r),
        "replaces": live.version if live else None,
    }


@router.get("/requests")
def list_requests(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    found = sorted(store.distribution.requests(), key=lambda r: r.messages[-1].at, reverse=True)
    return {"requests": [request_view(store, r) for r in found]}


@router.get("/requests/{request_id}")
def get_request(request_id: str, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    return request_view(store, store.distribution.request(request_id))


@router.get("/requests/{request_id}/lines")
async def request_lines(
    request_id: str,
    advertiser: str | None = None,
    flight_start: date | None = None,
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """Every line item on sale, at this buyer's own rate, to build its proposal from."""
    return {"line_items": await store.distribution.lines_for(request_id, advertiser, flight_start)}


class AskIn(BaseModel):
    message: str = Field(min_length=1, max_length=5000)


@router.post("/requests/{request_id}/ask")
def ask(
    request_id: str,
    body: AskIn,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    return request_view(store, store.distribution.ask(request_id, body.message, actor(who)))


@router.post("/requests/{request_id}/send", status_code=201)
async def send(
    request_id: str,
    body: Offer,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """Send a proposal made of line items from anywhere in the book, or the next version of one sent."""
    return proposal_view(store, await store.distribution.send(request_id, body, actor(who)))


class AnswerIn(BaseModel):
    template_id: str
    line_item_ids: list[str] | None = None
    rates: dict[str, float] | None = None


@router.post("/requests/{request_id}/answer", status_code=201)
async def answer(
    request_id: str,
    body: AnswerIn,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    p = await store.distribution.answer(
        request_id, body.template_id, actor(who), body.line_item_ids, body.rates
    )
    return proposal_view(store, p)


@router.post("/requests/{request_id}/issue-suggestion", status_code=201)
async def issue_suggestion(
    request_id: str, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    """Issue the agent's suggestion as it stands. To change it, use /answer with your edits."""
    return proposal_view(store, await store.distribution.issue_suggestion(request_id, actor(who)))


@router.post("/requests/{request_id}/redraft")
async def redraft(request_id: str, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    """Ask the agent again, e.g. after the shelf changed."""
    if not store.distribution.agent:
        raise Conflict("no agent is installed")
    return request_view(store, await store.distribution.run_agent(request_id))


class ShowPriceIn(BaseModel):
    note: str | None = Field(default=None, max_length=5000)


@router.post("/requests/{request_id}/show-price")
def show_price(
    request_id: str,
    body: ShowPriceIn | None = None,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """Yes to a buyer that asked to see a price."""
    note = body.note if body else None
    return request_view(store, store.distribution.show_price(request_id, actor(who), note))


@router.post("/requests/{request_id}/close")
async def close_request(
    request_id: str,
    body: Decline | None = None,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """Turn a request down, with a reason the buyer reads."""
    reason = body.reason if body else None
    return request_view(store, await store.distribution.close_request(request_id, actor(who), reason))


class AgentModeIn(BaseModel):
    mode: Literal["off", "suggest", "issue"]


class RegistryCode(BaseModel):
    challenge: str = Field(max_length=1000)


@router.get("/passport")
def passport_settings(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    """Buyer Passport: what each kind of proof unlocks here, and whether people can sign in."""
    people, checks = store.signin, store.passports
    out: dict[str, Any] = {"on": checks.on, "issuer": checks.issuer or None, "access": checks.access()}
    out["sign_in"] = {"on": people.on}
    if people.on:
        x = b64url(people.key().public_key().public_bytes_raw())
        out["sign_in"] |= {
            "missing": people.problem(),
            "address": f"{people.url}/mcp",
            "domain": people.seller or None,
            "public_key": x,
            "key_id": thumbprint(x),
        }
    return out


@router.get("/passport/listing")
async def registry_listing(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    """Whether buyers can find this store in the Agent Registry, and at the right address."""
    people = store.signin
    if not people.on or not people.seller:
        raise Conflict("sign-in isn't set up")
    at = await store.passports.listed_at(people.seller)
    mine = f"{people.url}/mcp"
    return {
        "state": "not_listed" if at is None else "listed" if at == mine else "other_address",
        "address": at,
    }


@router.put("/passport")
def set_passport_access(
    body: Access, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    store.passports.set_access(body)
    store.book.log("store", "passport.access", actor(who), body.model_dump())
    return passport_settings(store)


@router.post("/passport/signature")
def sign_registry_code(
    body: RegistryCode, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, str]:
    """Answers the Agent Registry's code with this store's key, to register the store there."""
    if not store.signin.on:
        raise Conflict("sign-in is off")
    signature = store.signin.sign_code(body.challenge.strip())
    store.book.log("store", "passport.registering", actor(who), {})
    return {"signature": signature}


@router.put("/agent-mode")
def set_agent_mode(
    body: AgentModeIn, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    """Who answers requests: off, a person; suggest, the agent, and a person says yes; issue, the agent."""
    store.set_agent_mode(body.mode)
    store.book.log("store", "agent.mode", actor(who), {"mode": body.mode})
    return store.info()


class CounterLimitIn(BaseModel):
    most_off: float | None = Field(ge=0, le=100, description="Percent. None: down to the floor.")


@router.put("/counter-limit")
def set_counter_limit(
    body: CounterLimitIn, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    """The most any counteroffer may take off the price a proposal was sent with."""
    store.set_counter_limit(body.most_off)
    store.book.log("store", "counters.limit", actor(who), {"most_off": body.most_off})
    return store.info()


# --- partners: buyers, routes, accounts, keys ------------------------------------------


@router.get("/buyers")
async def list_buyers(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    out = []
    for b in store.identity.buyers():
        body = b.model_dump(mode="json")
        account = await store.accounts.account(b)
        body["account"] = account.model_dump() if account else None
        body["passports"] = store.identity.passports(b.buyer_id)
        body["prices_unlocked"] = store.distribution.prices_unlocked(b.buyer_id)
        out.append(body)
    return {"buyers": out}


@router.put("/buyers/{buyer_id}")
def save_buyer(buyer_id: str, body: Buyer, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    # The registry evidence is the store's own record of what the registry said: a client cannot set
    # it here, and saving the buyer keeps it. Link or re-check below to change it. `sees` sends proposals,
    # so it has a route of its own too.
    try:
        saved = store.identity.buyer(buyer_id)
        kept = {"registry": saved.registry, "sees": saved.sees}
    except NotFound:
        kept = {"registry": None, "sees": "picked"}
    buyer = body.model_copy(update={"buyer_id": buyer_id, **kept})
    return store.identity.save_buyer(buyer).model_dump(mode="json")


class SeesIn(BaseModel):
    sees: Literal["picked", "all"] = "picked"
    advertiser: str | None = Field(
        default=None, description="Which of the buyer's clients. Needed when it has more than one."
    )
    send: list[str] = Field(default_factory=list, description="Templates to send it, by id.")
    take_back: list[str] = Field(default_factory=list, description="Templates to withdraw its open copy of.")


@router.put("/buyers/{buyer_id}/sees")
async def set_sees(
    buyer_id: str, body: SeesIn, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    return await store.distribution.set_sees(
        buyer_id, body.sees, actor(who), body.send, body.take_back, body.advertiser
    )


class LinkIn(BaseModel):
    agent_id: int


@router.post("/buyers/{buyer_id}/registry")
async def link_buyer(
    buyer_id: str,
    body: LinkIn,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """Link a buyer to its Agent Registry entry and keep what the registry says about it."""
    buyer = store.identity.buyer(buyer_id)
    link = await store.registry.link(body.agent_id)
    saved = store.identity.save_buyer(buyer.model_copy(update={"registry": link}))
    store.book.log(
        buyer_id,
        "buyer.registry_linked",
        actor(who),
        {"agent_id": link.agent_id, "domain": link.primary_domain, "domain_verified": link.domain_verified},
    )
    return saved.model_dump(mode="json")


@router.post("/buyers/{buyer_id}/registry/recheck")
async def recheck_buyer(
    buyer_id: str, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    """Read the linked entry again. If it is gone, the buyer keeps the last evidence, marked not
    found; nothing about the buyer's access changes on its own."""
    buyer = store.identity.buyer(buyer_id)
    if buyer.registry is None:
        raise Conflict(f"{buyer.name} is not linked to an Agent Registry entry")
    before = buyer.registry
    await store.registry.agents(refresh=True)
    try:
        link = await store.registry.link(before.agent_id)
    except NotFound:
        link = before.model_copy(update={"found": False, "checked_at": store.clock()})
    watched = ("agent_name", "legal_name", "primary_domain", "domain_verified", "gpp_id", "category")
    changed = [f for f in watched if getattr(before, f) != getattr(link, f)]
    saved = store.identity.save_buyer(buyer.model_copy(update={"registry": link}))
    store.book.log(buyer_id, "buyer.registry_checked", actor(who), {"found": link.found, "changed": changed})
    return {"buyer": saved.model_dump(mode="json"), "changed": changed, "found": link.found}


@router.delete("/buyers/{buyer_id}/registry")
def unlink_buyer(
    buyer_id: str, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    buyer = store.identity.buyer(buyer_id)
    saved = store.identity.save_buyer(buyer.model_copy(update={"registry": None}))
    store.book.log(buyer_id, "buyer.registry_unlinked", actor(who), {})
    return saved.model_dump(mode="json")


# --- Agent Registry -------------------------------------------------------------------


class RegistryIn(BaseModel):
    mode: Literal["off", "sandbox", "temporary", "permanent"]
    url: str | None = None
    token: str | None = Field(
        default=None, description="Permanent mode. Blank or masked keeps the saved one."
    )
    fallback: bool = True


@router.get("/registry")
def registry_settings(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    return store.registry.view()


@router.put("/registry")
def save_registry(body: RegistryIn, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    store.registry.save(body.mode, body.url, body.token, body.fallback)
    return store.registry.view()


@router.post("/registry/test")
async def test_registry(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    """Read the whole list again, now, and say how it went."""
    return await store.registry.test()


@router.get("/registry/agents")
async def registry_agents(
    q: str = "", side: Literal["buyer", "all"] = "buyer", store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    """Agents to choose from when adding a buyer: buy-side ones by default, matched on name, domain
    or legal name. Each says which buyer, if any, is already linked to it or uses its domain."""
    found = await store.registry.search(q, side)
    buyers = store.identity.buyers()
    out = []
    for a in found["agents"]:
        linked = next((b.buyer_id for b in buyers if b.registry and b.registry.agent_id == a.id), None)
        same = next((b.buyer_id for b in buyers if b.domain and b.domain.lower() == a.primary_domain), None)
        out.append({**a.model_dump(), "buy_side": a.buy_side, "linked_buyer": linked, "domain_buyer": same})
    return {"agents": out, "total": found["total"], "mode_used": found["mode_used"]}


@router.get("/registry/agents/{agent_id}")
async def registry_agent(agent_id: int, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    """One entry, and the buyer the Add buyer form starts from."""
    agent = await store.registry.agent(agent_id)
    return {"agent": {**agent.model_dump(), "buy_side": agent.buy_side}, "suggested": suggest_buyer(agent)}


class ApproveBuyerIn(BaseModel):
    discount: float | None = Field(default=None, ge=0, lt=100, description="Percent off the rate card.")


@router.post("/buyers/{buyer_id}/approve")
def approve_buyer(
    buyer_id: str,
    body: ApproveBuyerIn | None = None,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    buyer = store.distribution.approve_buyer(buyer_id, actor(who), body.discount if body else None)
    return {"buyer": buyer.model_dump(mode="json")}


@router.put("/accounts/{account_ref}")
def save_account(
    account_ref: str, body: Account, store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    if not hasattr(store.accounts, "set"):
        raise NotFound("accounts come from an external system; edit them there")
    store.accounts.set(account_ref, body)  # type: ignore[attr-defined]
    return body.model_dump()


@router.get("/routes")
def list_routes(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    """The marketplaces connected here, and the ones an installed adapter can reach."""
    return {
        "routes": [r.model_dump() for r in store.distribution.routes()],
        "adapters": sorted(store.demand),
        "marketplaces": [
            {"adapter": name, "key": m.key, "label": m.label, "base_url": m.base_url, "domain": m.domain}
            for name, adapter in sorted(store.demand.items())
            for m in adapter.marketplaces
        ],
        "lists": True,  # tells the shared console that this store has PUT …/lists
        "passports": store.passports.on,
    }


@router.put("/routes/{route_id}")
def save_route(route_id: str, body: Route, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    if body.needs_passport and not store.passports.on:
        raise Invalid("this store doesn't take Buyer Passports, so nobody could buy")
    return store.distribution.save_route(body.model_copy(update={"route_id": route_id})).model_dump()


class ListsIn(BaseModel):
    send: list[str] = Field(default_factory=list, description="Templates to list, by id.")
    take_back: list[str] = Field(default_factory=list, description="Templates to take off.")


@router.put("/routes/{route_id}/lists")
async def set_lists(
    route_id: str,
    body: ListsIn,
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    return await store.distribution.set_lists(route_id, actor(who), body.send, body.take_back)


@router.get("/seller-files")
async def seller_files(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    """What ads.txt and sellers.json said about this seller when they were last read."""
    return await store.files.overview()


@router.post("/seller-files/check")
async def check_seller_files(
    again: bool = False, store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    """Read the files that are due, or all of them with `again`."""
    return await store.files.overview(read=True, again=again)


class KeyIn(BaseModel):
    kind: str = Field(pattern="^(operator|route)$")
    subject: str
    label: str | None = None


@router.get("/keys")
def list_keys(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    return {"keys": store.storage.list_keys()}


@router.post("/keys", status_code=201)
def mint_key(body: KeyIn, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    if body.kind == "route":
        store.distribution.route(body.subject)
    return {"api_key": store.identity.mint_key(body.kind, body.subject, body.label), "shown_once": True}


@router.post("/keys/{key_prefix}/revoke")
def revoke_key(key_prefix: str, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    if not store.identity.revoke_key(key_prefix):
        raise NotFound(f"no active key starting {key_prefix}")
    return {"revoked": key_prefix}


# --- pricing and policy ------------------------------------------------------------


@router.get("/policies")
def list_policies(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    return {"policies": [p.model_dump() for p in store.gateway.policies()]}


@router.put("/policies/{rule_id}")
def save_policy(rule_id: str, body: PolicyRule, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    return store.gateway.save_policy(body.model_copy(update={"rule_id": rule_id})).model_dump()


@router.delete("/policies/{rule_id}")
def delete_policy(rule_id: str, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    if not store.gateway.remove_policy(rule_id):
        raise NotFound(f"no policy {rule_id}")
    return {"deleted": rule_id}


# --- modules ------------------------------------------------------------------------


def installed(store: ProposalStore, name: str) -> Any:
    module = store.module(name)
    if module is None:
        raise NotFound(f"the {name} module is not installed")
    return module


@router.post("/bookings/{booking_id}/retarget")
async def retarget(
    booking_id: str, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    """Recompute audience activations (e.g. after mapping a segment) and push them to the ad server."""
    return booking_admin_view(store, await store.gateway.retarget(booking_id, actor(who)))


@router.get("/audiences")
def audience_map(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    module = installed(store, "audiences")
    return {
        "map": [{"segment_id": k, **v.model_dump()} for k, v in sorted(module.mapping().items())],
        "clean_room_providers": list(module.clean_room.providers),
    }


@router.put("/audiences/{segment_id}")
def map_audience(
    segment_id: str, body: Activation, store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    return {"segment_id": segment_id, **installed(store, "audiences").set(segment_id, body).model_dump()}


@router.delete("/audiences/{segment_id}")
def unmap_audience(segment_id: str, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    if not installed(store, "audiences").remove(segment_id):
        raise NotFound(f"{segment_id} is not mapped")
    return {"deleted": segment_id}


@router.get("/creatives/specs")
def creative_specs(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    return {"specs": installed(store, "creatives").specs()}


@router.put("/creatives/specs/{format_ref:path}")
def set_creative_spec(
    format_ref: str, body: dict[str, Any], store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    return {"format_ref": format_ref, "spec": installed(store, "creatives").set_spec(format_ref, body)}


@router.get("/creatives/rules")
def creative_rules(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    return installed(store, "creatives").rules().model_dump()


@router.put("/creatives/rules")
def set_creative_rules(body: CreativeRules, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    return installed(store, "creatives").set_rules(body).model_dump()


# --- catalog (spec §2.2) -------------------------------------------------------------


class EntryIn(BaseModel):
    collection: str = Field(description="audiences, or a full namespace/collection.")
    entry_id: str
    value: dict[str, Any]
    price: Delta | None = Field(default=None, description="What picking it adds to a line's rate.")
    namespace: str | None = None


class CollectionIn(BaseModel):
    collection: str = Field(description="audiences, or a full namespace/collection.")
    entries: list[dict[str, Any]] = Field(min_length=1)
    pricing: dict[str, Delta] = Field(default_factory=dict)
    namespace: str | None = None
    origin: str | None = Field(default=None, max_length=120, description="Where the entries come from.")
    move_lines: bool = Field(
        default=False,
        description="Point the line items on the newest version at this one, keeping the prices of the "
        "entries it still has.",
    )


def collection_view(store: ProposalStore, c: Collection) -> dict[str, Any]:
    """A collection without its entries, and the line items whose options come from it."""
    library = store.book.library
    used = [
        {
            "line_item_id": li.line_item_id,
            "name": li.name,
            "channel": li.channel,
            "field": field,
            "version": sel.available_from.version,
        }
        for li in (library.get(r["line_item_id"]) for r in library.records())
        for field in SELECTABLE_FIELDS
        if (sel := li.selectable(field)) and sel.available_from and sel.available_from.catalog == c.catalog
    ]
    return {
        **c.source,
        "origin": store.book.catalog.origin(c.catalog),
        "count": len(c.entries),
        "versions": [v.version for v in store.book.catalog.versions(c.catalog)],
        "created_at": c.created_at.isoformat(),
        "used_by": used,
    }


def newest(store: ProposalStore, catalog: str) -> Collection | None:
    try:
        return store.book.catalog.get(catalog)
    except NotFound:
        return None


@router.get("/catalog")
def list_catalog(store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    catalog = store.book.catalog
    return {
        "namespace": catalog.namespace,
        "collections": [collection_view(store, c) for c in catalog.collections()],
    }


@router.post("/catalog", status_code=201)
def add_catalog_entry(body: EntryIn, store: ProposalStore = Depends(get_store)) -> dict[str, Any]:
    """Adds or replaces one entry, as the collection's next version."""
    price = body.price.model_dump(exclude_none=True) if body.price else None
    made = store.book.catalog.put(body.collection, body.entry_id, body.value, price, body.namespace)
    return collection_view(store, made)


@router.post("/catalog/collections", status_code=201)
def publish_collection(
    body: CollectionIn, who: Principal = Depends(operator), store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    """Publishes a whole collection as its next version. Lines keep the version they pin, unless
    `move_lines`; sent proposals always do."""
    catalog = store.book.catalog
    pricing = {k: d.model_dump(exclude_none=True) for k, d in body.pricing.items()}
    was = newest(store, catalog.name(body.collection, body.namespace))
    with store.storage.transaction():
        if body.move_lines and was:
            ids = {e.get("id") for e in body.entries}
            kept = {k: d.model_dump(exclude_none=True) for k, d in was.pricing.items() if k in ids}
            pricing = kept | pricing
        made = catalog.publish(body.collection, body.entries, pricing, body.namespace)
        if body.origin:
            catalog.set_origin(made.catalog, body.origin)
        if body.move_lines and was:
            store.book.library.move_catalog(made.catalog, was.version, made.version, actor(who))
    return collection_view(store, made)


class OriginIn(BaseModel):
    origin: str | None = Field(default=None, max_length=120)


@router.put("/catalog/{namespace}/{collection}/origin")
def set_catalog_origin(
    namespace: str, collection: str, body: OriginIn, store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    store.book.catalog.set_origin(f"{namespace}/{collection}", body.origin)
    return collection_view(store, store.book.catalog.get(f"{namespace}/{collection}"))


@router.put("/catalog/{namespace}/{collection}/prices")
def price_catalog(
    namespace: str,
    collection: str,
    body: dict[str, Delta | None],
    who: Principal = Depends(operator),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """What picking an entry adds to the rate. It is the catalog's next version, so sent proposals keep
    their price, and the line items on the newest version move to it."""
    catalog = store.book.catalog
    was = catalog.get(f"{namespace}/{collection}")
    with store.storage.transaction():
        made = catalog.reprice(
            was.catalog, {k: d.model_dump(exclude_none=True) if d else None for k, d in body.items()}
        )
        store.book.library.move_catalog(made.catalog, was.version, made.version, actor(who))
    return collection_view(store, made)


@router.get("/catalog/{namespace}/{collection}")
def get_collection(
    namespace: str,
    collection: str,
    version: int | None = None,
    q: str | None = None,
    taxonomy_id: str | None = None,
    provenance: str | None = None,
    min_scale: int | None = None,
    reader: str | None = None,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=200),
    store: ProposalStore = Depends(get_store),
) -> dict[str, Any]:
    """`reader`: a buyer or route id, to see the entries and prices it would."""
    catalog = store.book.catalog
    found = catalog.get(f"{namespace}/{collection}", version)
    page, matches = catalog.search(found, q, taxonomy_id, provenance, min_scale, offset, limit, reader)
    pricing = {e["id"]: d.model_dump(exclude_none=True) for e in page if (d := found.price(e, reader))}
    if reader:
        page = [public(e) for e in page]
    return {**collection_view(store, found), "matches": matches, "entries": page, "pricing": pricing}


# --- audit ------------------------------------------------------------------


@router.get("/events")
def list_events(
    subject: str | None = None, limit: int = 200, store: ProposalStore = Depends(get_store)
) -> dict[str, Any]:
    return {"events": [e.model_dump(mode="json") for e in store.book.events(subject, min(limit, 1000))]}
