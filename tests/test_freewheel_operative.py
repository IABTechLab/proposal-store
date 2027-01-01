"""FreeWheel (programmatic deals in Streaming Hub) and Operative (sales orders in Operative.One):
each set up once as a connection, then booked into by channel like any other ad server."""

from __future__ import annotations

from datetime import date

import httpx
import pytest
from conftest import add_parties, give_seats, make_store
from test_api_e2e import BASE, mint_operator_key
from test_connections import accept, conn

from proposal_store.adapters import (
    BookLine,
    BookRequest,
    FreeWheelAdapter,
    OperativeAdapter,
    SandboxFreeWheelTransport,
    SandboxGamTransport,
    SandboxOperativeTransport,
)
from proposal_store.api import create_app
from proposal_store.errors import AdapterError
from proposal_store.models import BookingState
from proposal_store.testing import check_execution_adapter


@pytest.fixture
def store(clock, gam, deals):
    s = make_store(clock, gam, deals)
    add_parties(s)
    give_seats(s)
    return s


def request(key: str = "key-1", **line) -> BookRequest:
    base = {
        "line_item_id": "vid",
        "name": "Video",
        "channel": "video",
        "deal_id": "OP-DEAL-1",
        "mechanism": "programmatic_guaranteed",
        "cost_method": "CPM",
        "agreed_rate": 40.0,
        "currency": "USD",
        "units": 100_000,
        "amount": 4_000.0,
        "inventory_refs": ["au-markets-video"],
        "targeting": {"frequency_cap": {"max": 3, "period": "day"}},
    }
    return BookRequest(
        idempotency_key=key,
        correlation_id=f"c/{key}",
        proposal_id="prop_1",
        buyer_id="buyer_alpha",
        buyer_name="Alpha Agency",
        buyer_seats=["alpha-1"],
        advertiser="Volt Motors",
        flight_start=date(2026, 12, 1),
        flight_end=date(2026, 12, 10),
        lines=[BookLine(**{**base, **line})],
    )


# --- FreeWheel -----------------------------------------------------------------


async def test_freewheel_conforms(clock):
    assert await check_execution_adapter(FreeWheelAdapter(SandboxFreeWheelTransport(clock=clock))) == []


async def test_freewheel_books_one_deal_per_line_by_its_deal_id(clock):
    fw = SandboxFreeWheelTransport(clock=clock)
    adapter = FreeWheelAdapter(fw, "net-42")
    [ref] = await adapter.book(request())
    [deal] = fw.deals.values()
    assert deal["deal_id"] == "OP-DEAL-1" and deal["deal_type"] == "programmatic_guaranteed"
    assert (deal["fixed_price"], deal["impressions_goal"], deal["inventory_ids"]) == (
        40.0,
        100_000,
        ["au-markets-video"],
    )
    assert deal["targeting"] == {"frequency_cap": {"max": 3, "period": "day"}}
    assert ref.external_references == [
        {"system": "freewheel", "namespace": "net-42", "id": str(deal["id"]), "role": "deal"}
    ]
    assert await adapter.book(request()) == [ref]  # a retry finds the deal, books nothing new
    assert len(fw.deals) == 1


async def test_freewheel_prices_a_private_auction_as_a_floor(clock):
    fw = SandboxFreeWheelTransport(clock=clock)
    await FreeWheelAdapter(fw).book(request(mechanism="private_auction"))
    [deal] = fw.deals.values()
    assert (
        deal["deal_type"] == "private_auction" and deal["floor_price"] == 40.0 and "fixed_price" not in deal
    )


@pytest.mark.parametrize(
    ("line", "error"),
    [
        ({"mechanism": "direct_io"}, "bought as direct io"),
        ({"cost_method": "CPCV"}, "priced CPCV"),
        ({"inventory_refs": ["au-home-top"]}, "no FreeWheel inventory"),
    ],
)
async def test_freewheel_refuses_what_it_cannot_book_before_booking_anything(clock, line, error):
    fw = SandboxFreeWheelTransport(clock=clock)
    with pytest.raises(AdapterError, match=error):
        await FreeWheelAdapter(fw).book(request(**line))
    assert fw.deals == {}


async def test_freewheel_delivery_follows_the_flight(clock, store):
    store.connections.save(conn("harbor-fw", "Harbor FreeWheel", "freewheel", ["video"]))
    _, booking = await accept(store)
    vid = lambda statuses: next(s for s in statuses if s.line_item_id == "vid")  # noqa: E731
    assert vid(await store.execution.status(booking)).state == "ready"
    clock.set("2026-12-16T12:00:00+00:00")
    mid = vid(await store.execution.status(booking))
    assert mid.state == "delivering" and 0 < mid.delivered_units
    clock.set("2027-01-05T12:00:00+00:00")
    assert vid(await store.execution.status(booking)).state == "completed"


# --- Operative -----------------------------------------------------------------


async def test_operative_conforms(clock):
    assert await check_execution_adapter(OperativeAdapter(SandboxOperativeTransport(clock=clock))) == []


async def test_operative_books_a_sales_order_with_a_line_per_proposal_line(clock):
    op = SandboxOperativeTransport(clock=clock)
    adapter = OperativeAdapter(op, "harbor")
    [ref] = await adapter.book(request(cost_method="FLAT"))
    [order] = op.orders.values()
    [line] = op.lines.values()
    [account] = op.accounts.values()
    assert (order["external_id"], order["status"], order["advertiser_id"]) == (
        "key-1",
        "Booked",
        account["id"],
    )
    assert account["name"] == "Volt Motors"
    assert (line["product_id"], line["cost_type"], line["deal_id"], line["status"]) == (
        "au-markets-video",
        "Flat Fee",
        "OP-DEAL-1",
        "Booked",
    )
    assert [r["role"] for r in ref.external_references] == ["sales_order", "line_item"]
    assert await adapter.book(request(cost_method="FLAT")) == [ref]
    assert len(op.orders) == 1 and len(op.lines) == 1
    # a second booking for the same advertiser reuses its account
    await adapter.book(request("key-2", deal_id="OP-DEAL-2"))
    assert len(op.accounts) == 1 and len(op.orders) == 2


async def test_operative_hold_reserves_until_the_date(clock):
    op = SandboxOperativeTransport(clock=clock)
    await OperativeAdapter(op).hold(request(), date(2026, 11, 30))
    [order] = op.orders.values()
    assert (order["status"], order["reservation_expires"]) == ("Reserved", "2026-11-30")
    assert [li["status"] for li in op.lines.values()] == ["Reserved"]


async def test_operative_refuses_unknown_products_before_creating_anything(clock):
    op = SandboxOperativeTransport(clock=clock)
    with pytest.raises(AdapterError, match="no Operative product"):
        await OperativeAdapter(op).book(request(inventory_refs=["nope"]))
    assert op.orders == {} and op.accounts == {}


async def test_one_operative_connection_takes_every_channel_in_one_sales_order(store, clock):
    store.connections.save(conn("harbor-op", "Harbor Operative", "operative", [], default=True))
    _, booking = await accept(store)
    assert booking.state == BookingState.BOOKED, booking.error
    assert booking.booked_in == "Harbor Operative"
    op = SandboxOperativeTransport(storage=store.storage, state_key="harbor-op", clock=clock)
    [order] = op.orders.values()
    assert order["external_id"] == "booking-1:harbor-op"
    assert sorted(li["external_id"] for li in op.lines.values()) == ["disp", "vid"]
    await store.execution.update_targeting(booking, {"vid": {"device": ["ctv"]}})
    op = SandboxOperativeTransport(storage=store.storage, state_key="harbor-op", clock=clock)  # as saved now
    assert next(li for li in op.lines.values() if li["external_id"] == "vid")["targeting"] == {
        "devices": ["ctv"]
    }


# --- together ------------------------------------------------------------------


async def test_display_in_gam_video_in_freewheel(store, clock):
    store.connections.save(conn("harbor-gam", "Harbor GAM", "gam", ["display"], default=True))
    store.connections.save(conn("harbor-fw", "Harbor FreeWheel", "freewheel", ["video", "ctv"]))
    _, booking = await accept(store)
    assert booking.state == BookingState.BOOKED, booking.error
    assert booking.booked_in == "Harbor GAM + Harbor FreeWheel"
    by_line = {bl.line_item_id: bl for bl in booking.lines}
    assert [r["role"] for r in by_line["vid"].external_references] == ["deal"]
    fw = SandboxFreeWheelTransport(storage=store.storage, state_key="harbor-fw", clock=clock)
    assert [d["deal_id"] for d in fw.deals.values()] == [by_line["vid"].deal_id]

    # Creative: GAM takes the display asset; the video deal's creative comes through the buyer's DSP.
    refs = await store.execution.traffic(
        booking,
        [
            {
                "line_item_id": "disp",
                "asset_id": "a1",
                "format_ref": "display/300x250",
                "url_or_tag": "https://x",
            },
            {"line_item_id": "vid", "asset_id": "a2", "format_ref": "video", "url_or_tag": "https://y"},
        ],
    )
    assert list(refs) == ["a1"]
    assert len(SandboxGamTransport(storage=store.storage, state_key="harbor-gam").creatives) == 1

    await store.execution.update_targeting(booking, {"vid": {"geo": {"allowed": ["CA"]}}})
    assert SandboxFreeWheelTransport(storage=store.storage, state_key="harbor-fw").deals[
        by_line["vid"].deal_id
    ]["targeting"] == {"geography": {"allowed": ["CA"]}}


async def test_a_retry_after_freewheel_fails_books_only_what_is_missing(store, clock, monkeypatch):
    store.connections.save(conn("harbor-gam", "Harbor GAM", "gam", ["display"], default=True))
    store.connections.save(conn("harbor-fw", "Harbor FreeWheel", "freewheel", ["video"]))

    async def down(self, deal):
        raise AdapterError("Streaming Hub is unavailable")

    monkeypatch.setattr(SandboxFreeWheelTransport, "book_deal", down)
    _, booking = await accept(store)
    assert booking.state == BookingState.FAILED
    assert "already placed in Harbor GAM" in booking.error
    monkeypatch.undo()
    booking = await store.gateway.retry(booking.booking_id, "operator:test")
    assert booking.state == BookingState.BOOKED, booking.error
    gam = SandboxGamTransport(storage=store.storage, state_key="harbor-gam")
    assert len(gam.orders) == 1  # GAM's order from the first try, not a second one


async def test_the_console_lists_freewheel_and_operative(tmp_path, clock, gam, deals):
    db = str(tmp_path / "store.db")
    store = make_store(clock, gam, deals, db=db)
    add_parties(store)
    admin = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(store)),
        base_url=BASE,
        headers={"authorization": f"Bearer {mint_operator_key(db)}"},
    )
    types = {t["key"]: t for t in (await admin.get("/admin/v1/connections")).json()["types"]}
    assert [f["key"] for f in types["freewheel"]["fields"]] == [
        "network_id",
        "client_id",
        "client_secret",
        "ad_unit_ids",
        "time_zone",
        "platform",
        "seller_account",
    ]
    assert [f["key"] for f in types["operative"]["fields"]] == ["tenant"]
    r = await admin.put(
        "/admin/v1/connections/harbor-fw",
        json={
            "name": "Harbor FreeWheel",
            "type": "freewheel",
            "channels": ["ctv"],
            "config": {"network_id": "42"},
        },
    )
    assert r.status_code == 200, r.text
    r = await admin.post("/admin/v1/connections/harbor-fw/test")
    assert r.json() == {"ok": True, "units": 2, "channels": ["ctv", "video"], "mode": "sandbox"}
    r = await admin.put(
        "/admin/v1/connections/harbor-op",
        json={"name": "Harbor Operative", "type": "operative", "config": {"password": "pw"}},
    )
    assert r.status_code == 422 and "not built yet" in r.text
