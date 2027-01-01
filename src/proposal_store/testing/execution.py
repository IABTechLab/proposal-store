"""Conformance test for execution adapters: the systems that book and serve (ad servers, OMSs,
OOH and linear booking).
Vendors run it against a sandbox of their system:

    problems = await check_execution_adapter(MyAdapter(...))
    assert not problems, problems

It checks the required verbs (source, book, status) and, when the adapter offers them, the optional
ones (hold, traffic, update_targeting):

* source() lists inventory with unique ids;
* book() returns one ref per line, keeps the store's deal ids, gives references for reconciliation,
  and returns the same refs, not a second order, when called again with the same idempotency key;
* hold(), if offered, does the same for holds;
* traffic(), if offered, returns the ad server's id per asset and never creates a creative twice;
* update_targeting(), if offered, accepts new targeting for booked lines;
* status() reports every booked line;
* a verb that fails raises AdapterError (or NotSupported for an optional verb), which the store
  turns into a clear error instead of a crash.
"""

from __future__ import annotations

from collections.abc import Awaitable
from datetime import date, timedelta
from typing import Any, TypeVar

from ..adapters.base import BookLine, BookRequest, ExecutionAdapter, NotSupported
from ..errors import AdapterError
from ..models import BookedLine, Booking, BookingState, Commitment, new_id
from .harness import describe

T = TypeVar("T")


class _Failed(Exception):
    pass


async def check_execution_adapter(adapter: ExecutionAdapter) -> list[str]:
    problems: list[str] = []

    async def call(verb: str, aw: Awaitable[T], optional: bool = False) -> T:
        try:
            return await aw
        except NotSupported:
            if optional:
                raise
            problems.append(f"{verb}() is required but raised NotSupported")
        except AdapterError as exc:
            problems.append(f"{verb}() failed on the sandbox: {exc.message}")
        except Exception as exc:
            problems.append(f"{verb}() raised {describe(exc)}; failures must raise AdapterError")
        raise _Failed

    try:
        units = await call("source", adapter.source())
    except _Failed:
        return problems
    if not units:
        return ["source() returned no inventory"]
    if len({u.id for u in units}) != len(units):
        problems.append("source() returned duplicate inventory ids")
    unit = units[0]

    key = new_id("conformance")
    start = date.today() + timedelta(days=7)
    request = BookRequest(
        idempotency_key=key,
        correlation_id=f"conformance/{key}",
        proposal_id="prop_conformance",
        buyer_id="buyer_conformance",
        buyer_name="Conformance Buyer",
        buyer_seats=["conformance-seat"],
        advertiser="conformance-advertiser",
        flight_start=start,
        flight_end=start + timedelta(days=13),
        lines=[
            BookLine(
                line_item_id="li-1",
                name="Conformance line",
                channel=unit.channel,
                deal_id="OP-CONFORMANCE-1",
                mechanism="programmatic_guaranteed",
                cost_method="CPM",
                agreed_rate=10.0,
                currency="USD",
                units=1000,
                amount=10.0,
                inventory_refs=[unit.id],
            )
        ],
    )

    try:  # hold is optional; if offered, a retry must not hold twice
        held_request = request.model_copy(update={"idempotency_key": f"{key}-hold"})
        until = start - timedelta(days=1)
        held = await call("hold", adapter.hold(held_request, until), optional=True)
        if [r.line_item_id for r in held] != ["li-1"]:
            problems.append("hold() should return one ref per line")
        again = await call("hold", adapter.hold(held_request, until), optional=True)
        if [r.model_dump() for r in again] != [r.model_dump() for r in held]:
            problems.append("hold() with the same idempotency_key held twice; it must return the original")
    except (NotSupported, _Failed):
        pass

    try:
        first = await call("book", adapter.book(request))
    except _Failed:
        return problems
    if [r.line_item_id for r in first] != ["li-1"]:
        problems.append(f"book() should return one ref per line, got {[r.line_item_id for r in first]}")
    if any(r.deal_id != "OP-CONFORMANCE-1" for r in first):
        problems.append("book() must keep the deal id the store minted")
    if not all(r.external_references for r in first):
        problems.append("book() should return external_references for reconciliation")

    try:
        second = await call("book", adapter.book(request))
        if [r.model_dump() for r in second] != [r.model_dump() for r in first]:
            problems.append(
                "book() with the same idempotency_key created something new; it must return the original"
            )
    except _Failed:
        pass

    booking = Booking(
        booking_id="bkg_conformance",
        proposal_id="prop_conformance",
        template_id="tpl_conformance",
        buyer_id="buyer_conformance",
        idempotency_key=key,
        state=BookingState.BOOKED,
        commitment=Commitment(
            amount=10.0, flight_start=request.flight_start, flight_end=request.flight_end, idempotency_key=key
        ),
        lines=[  # as the gateway saves it: with what book() returned for the line
            BookedLine(
                line_item_id="li-1",
                amount=10.0,
                units=1000,
                agreed_rate=10.0,
                deal_id="OP-CONFORMANCE-1",
                external_references=first[0].external_references if first else [],
                connection_id=first[0].connection_id if first else None,
            )
        ],
        total=10.0,
        correlation_id=request.correlation_id,
    )
    try:  # traffic is optional; if offered, a retry must not create a second creative
        creative: dict[str, Any] = {
            "line_item_id": "li-1",
            "asset_id": f"{key}-a1",
            "format_ref": "display/300x250",
            "url_or_tag": "https://cdn.example/a1.html",
        }
        first_refs = await call("traffic", adapter.traffic(booking, [creative]), optional=True)
        if set(first_refs) != {creative["asset_id"]}:
            problems.append("traffic() should return the ad server's id for each asset")
        if await call("traffic", adapter.traffic(booking, [creative]), optional=True) != first_refs:
            problems.append("traffic() with the same asset_id created a second creative")
    except (NotSupported, _Failed):
        pass

    try:  # update_targeting is optional
        await call(
            "update_targeting",
            adapter.update_targeting(booking, {"li-1": {"geo": {"allowed": ["US"]}}}),
            optional=True,
        )
    except (NotSupported, _Failed):
        pass

    try:
        statuses = await call("status", adapter.status(booking))
        if [s.line_item_id for s in statuses] != ["li-1"]:
            problems.append("status() should report every booked line")
    except _Failed:
        pass
    return problems
