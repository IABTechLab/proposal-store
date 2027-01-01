"""The OpenDirect OMS execution adapter: bookings follow the publisher's order workflow."""

from __future__ import annotations

from datetime import date

import pytest
from conftest import SEED, add_parties, buyer, template_input, to

from proposal_store import ProposalStore, Settings
from proposal_store.adapters import (
    BookLine,
    BookRequest,
    DealsApiAdapter,
    OpenDirectAdapter,
    SandboxOpenDirectTransport,
)
from proposal_store.errors import AdapterError
from proposal_store.models import Commitment, SupplyRequest
from proposal_store.testing import check_execution_adapter


def commit(key: str, amount: float, lines: list[str]) -> Commitment:
    return Commitment(
        amount=amount,
        flight_start="2026-12-01",
        flight_end="2026-12-31",
        idempotency_key=key,
        line_item_ids=lines,
    )


@pytest.fixture
def oms(clock) -> SandboxOpenDirectTransport:
    return SandboxOpenDirectTransport(clock=clock)


@pytest.fixture
def store(clock, oms) -> ProposalStore:
    settings = Settings(db_path=":memory:", modules="", seller_id="reg:harbor", approval_threshold=None)
    s = ProposalStore.create(
        settings,
        execution=OpenDirectAdapter(oms, "reg:harbor"),
        demand={"deals_api": DealsApiAdapter()},
        clock=clock,
    )
    add_parties(s)
    return s


async def booked(store, key="od-booking-1", lines=("disp", "vid")):
    t = await store.book.shelve(template_input(), "operator:test")
    [p] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
    booking = await store.gateway.accept(p, buyer(acting_for="volt"), commit(key, 60_000, list(lines)))
    return store.book.proposal(p.proposal_id), booking


async def test_it_conforms():
    assert await check_execution_adapter(OpenDirectAdapter(SandboxOpenDirectTransport())) == []


async def test_a_booking_becomes_an_opendirect_account_order_and_booked_lines(store, oms):
    _, booking = await booked(store)
    assert booking.state == "booked"
    [account] = oms.accounts.values()
    assert (account["buyerid"], account["advertiserid"]) == ("alpha", "volt")
    [order] = oms.orders.values()
    assert order["accountid"] == account["id"] and order["publisherid"] == "reg:harbor"
    assert (order["currency"], order["budget"], order["startdate"], order["enddate"]) == (
        "USD",
        60_000,
        "2026-12-01T00:00:00Z",
        "2026-12-31T00:00:00Z",
    )
    assert order["ext"]["openproposal"]["idempotency_key"] == "od-booking-1"
    lines = {li["ext"]["openproposal"]["line_item_id"]: li for li in oms.lines_by_id.values()}
    for bl in booking.lines:
        li = lines[bl.line_item_id]
        assert li["bookingstatus"] == "Booked" and li["ratetype"] == "CPM"
        assert li["qty"] == bl.units and li["rate"] == bl.agreed_rate
        assert li["pmp"]["deals"][0]["id"] == bl.deal_id  # the store's deal id is the line's PMP deal
    assert lines["disp"]["productid"] == "au-article-mrec" and lines["vid"]["productid"] == "au-markets-video"
    refs = {r["role"]: r["id"] for r in booking.lines[0].external_references}
    assert refs["order"] == order["id"] and refs["line"] == lines["disp"]["id"]


async def test_a_retried_book_finds_the_first_order(store, oms):
    _, booking = await booked(store)
    adapter = store.execution.fallback  # the OMS adapter itself, not the router over it
    request = BookRequest(
        idempotency_key=booking.idempotency_key,
        correlation_id="retry",
        proposal_id=booking.proposal_id,
        buyer_id="alpha",
        buyer_name="Agency Alpha",
        flight_start=date(2026, 12, 1),
        flight_end=date(2026, 12, 31),
        lines=[],
    )
    again = await adapter.book(request)
    assert len(oms.orders) == 1 and {r.deal_id for r in again} == {bl.deal_id for bl in booking.lines}


async def test_lines_go_in_flight_and_deliver_with_the_clock(store, oms, clock):
    _, booking = await booked(store, lines=("disp",))
    assert [s.state for s in await store.execution.status(booking)] == ["ready"]
    clock.set("2026-12-16T12:00:00+00:00")
    refreshed = await store.gateway.refresh(booking.booking_id)
    [s] = await store.execution.status(booking)
    assert s.state == "delivering" and 0 < s.delivered_units < booking.lines[0].units
    assert refreshed.lines[0].delivered_units == s.delivered_units
    clock.set("2027-01-05T12:00:00+00:00")
    [s] = await store.execution.status(booking)
    assert s.state == "completed" and s.delivered_units == booking.lines[0].units


async def test_approved_creative_becomes_a_creative_assigned_to_its_line(store, oms):
    p, booking = await booked(store, lines=("disp",))
    asset = {"asset_id": "a1", "format_ref": "display/300x250", "url_or_tag": "https://cdn.example/a1.html"}
    await store.gateway.supply(
        p, buyer(acting_for="volt"), SupplyRequest(lines={"disp": {"assets": [asset]}})
    )
    b = await store.gateway.review_asset(booking.booking_id, "a1", True, "operator:traffic")
    assert b.lines[0].assets[0].trafficked_at is not None
    [creative] = oms.creatives.values()
    assert creative["creativeasset"]["adm"] == "https://cdn.example/a1.html"
    [assignment] = oms.assignments
    [line] = oms.lines_by_id.values()
    assert (assignment["creativeid"], assignment["placementid"]) == (creative["id"], line["id"])
    assert b.lines[0].assets[0].ad_server_ref == creative["id"]


async def test_pushed_targeting_reaches_the_line(store, oms):
    _, booking = await booked(store, lines=("disp",))
    await store.execution.update_targeting(
        booking, {"disp": {"geo": ["US-NY"], "frequency_cap": {"max": 3, "period": "day"}}}
    )
    [line] = oms.lines_by_id.values()
    assert line["targeting"] == {"geo": ["US-NY"], "frequencycount": 3, "frequencyinterval": "Day"}


async def test_holds_are_opendirect_reservations(oms):
    adapter = OpenDirectAdapter(oms)
    request = BookRequest(
        idempotency_key="hold-1",
        correlation_id="c",
        proposal_id="p",
        buyer_id="alpha",
        buyer_name="Agency Alpha",
        flight_start=date(2026, 12, 1),
        flight_end=date(2026, 12, 31),
        lines=[_line("disp", "au-article-mrec")],
    )
    [ref] = await adapter.hold(request, date(2026, 11, 30))
    [line] = oms.lines_by_id.values()
    assert line["bookingstatus"] == "Reserved" and line["reservedexpirydate"] == "2026-11-30T23:59:59Z"
    assert ref.deal_id == "OP-1"


async def test_what_opendirect_cannot_book_is_refused_clearly(oms):
    adapter = OpenDirectAdapter(oms)
    base = dict(
        correlation_id="c",
        proposal_id="p",
        buyer_id="alpha",
        buyer_name="A",
        flight_start=date(2026, 12, 1),
        flight_end=date(2026, 12, 31),
    )
    with pytest.raises(AdapterError, match="priced CPCV"):
        await adapter.book(
            BookRequest(idempotency_key="k1", lines=[_line("v", "au-markets-video", "CPCV")], **base)
        )
    with pytest.raises(AdapterError, match="no OMS product"):
        await adapter.book(BookRequest(idempotency_key="k2", lines=[_line("x", "au-nowhere")], **base))
    assert oms.orders == {}  # nothing half-made


async def test_the_oms_keeps_its_orders_across_a_restart(clock):
    store = ProposalStore.create(
        Settings(db_path=":memory:", execution="opendirect", approval_threshold=None), clock=clock
    )
    add_parties(store)
    _, booking = await booked(store, lines=("disp",))
    restarted = SandboxOpenDirectTransport(clock=clock, storage=store.storage)  # a new process, same database
    assert await restarted.find_order(booking.idempotency_key)


def test_settings_choose_the_execution_adapter():
    assert isinstance(
        ProposalStore.create(Settings(db_path=":memory:", execution="opendirect")).execution.fallback,
        OpenDirectAdapter,
    )
    assert ProposalStore.create(Settings(db_path=":memory:")).execution.fallback.name == "gam"
    with pytest.raises(ValueError, match="use gam or opendirect"):
        ProposalStore.create(Settings(db_path=":memory:", execution="operative"))


async def test_the_demo_seed_books_through_the_oms():
    from proposal_store.seed import load_seed

    store = ProposalStore.create(Settings(db_path=":memory:", execution="opendirect"))
    await load_seed(store, SEED)
    booked = [b for b in store.book.bookings() if b.state == "booked"]
    assert booked
    oms = store.execution.fallback.transport
    assert len(oms.orders) >= len(booked)
    keys = {b.idempotency_key for b in booked}
    ours = [
        li
        for li in oms.lines_by_id.values()
        if oms.orders[li["orderid"]]["ext"]["openproposal"]["idempotency_key"] in keys
    ]
    assert ours and all(li["bookingstatus"] == "Booked" for li in ours)


def _line(line_item_id: str, product: str, cost_method: str = "CPM") -> BookLine:
    return BookLine(
        line_item_id=line_item_id,
        name=line_item_id,
        channel="display",
        deal_id="OP-1",
        mechanism="programmatic_guaranteed",
        cost_method=cost_method,
        agreed_rate=20.0,
        currency="USD",
        units=1000,
        amount=20.0,
        inventory_refs=[product],
    )


async def test_each_booking_records_the_system_it_went_to_by_name(clock):
    from proposal_store.adapters import GamAdapter, SandboxGamTransport
    from proposal_store.api.buyer import booking_view

    async def book(settings, execution=None):
        s = ProposalStore.create(settings, execution=execution, clock=clock)
        add_parties(s)
        _, booking = await booked(s, lines=("disp",))
        return s, booking

    base = dict(db_path=":memory:", approval_threshold=None)
    s, b = await book(Settings(**base))
    assert b.booked_in == "Google Ad Manager (sandbox)" == s.info()["execution_label"]
    assert booking_view(b)["booked_in"] == "Google Ad Manager (sandbox)"  # the buyer sees it too
    _, b = await book(Settings(**base, execution="opendirect"))
    assert b.booked_in == "OpenDirect OMS (sandbox)"
    _, b = await book(Settings(**base, execution_label="Harbor's GAM network"))
    assert b.booked_in == "Harbor's GAM network"  # the publisher's own name wins

    class Live:  # stands in for a transport to the real system: not a sandbox
        def __init__(self):
            self._inner = SandboxGamTransport(clock=clock)

        def __getattr__(self, verb):
            return getattr(self._inner, verb)

    class Freewheel(GamAdapter):
        name = "freewheel"

        @property
        def label(self):
            return "FreeWheel"

    _, b = await book(Settings(**base), execution=GamAdapter(Live()))
    assert b.booked_in == "Google Ad Manager"  # not a sandbox
    _, b = await book(Settings(**base), execution=Freewheel(SandboxGamTransport(clock=clock)))
    assert b.booked_in == "FreeWheel"  # a new adapter names itself; nothing else changes

    class Plain(GamAdapter):
        name = "my_oms"
        label = property(lambda self: super(GamAdapter, self).label)  # the base default: its name

    _, b = await book(Settings(**base), execution=Plain(SandboxGamTransport(clock=clock)))
    assert b.booked_in == "my_oms"
