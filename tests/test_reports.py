"""Delivery reports across bookings: booked vs delivered, pacing, clicks and revenue, from each ad
server's own report where it has one and its delivery status where it does not."""

from __future__ import annotations

from datetime import date

import httpx
import pytest
from conftest import add_parties, buyer, give_seats, make_store, template_input, to
from test_api_e2e import BASE, mint_operator_key
from test_connections import conn

from proposal_store.adapters import SandboxGamTransport
from proposal_store.api import create_app
from proposal_store.errors import AdapterError
from proposal_store.models import BookingState, Commitment


@pytest.fixture
def store(clock, gam, deals):
    s = make_store(clock, gam, deals)
    add_parties(s)
    give_seats(s)
    return s


async def book(store, key="booking-1", name="Markets package", who="alpha"):
    t = await store.book.shelve(template_input(name=name), "operator:test")
    [p] = await store.distribution.issue(t.template_id, [to("buyer", who)], "operator:test")
    commitment = Commitment(
        amount=60_000,
        flight_start="2026-12-01",
        flight_end="2026-12-31",
        idempotency_key=key,
        line_item_ids=["disp", "vid"],
    )
    booking = await store.gateway.accept(
        p, buyer(who, acting_for="volt" if who == "alpha" else None), commitment
    )
    assert booking.state == BookingState.BOOKED, booking.error
    return booking


def by_line(report):
    return {r["line_item_id"]: r for r in report["rows"]}


async def test_before_the_flight_every_line_is_not_started(store):
    await book(store)
    report = store.reports.rows()
    assert [r["status"] for r in report["rows"]] == ["not started", "not started"]
    assert report["totals"]["delivered"] == 0 and report["totals"]["pacing"] is None
    assert report["fetched_at"] is None  # nobody asked the ad servers yet


async def test_mid_flight_the_gam_report_gives_clicks_and_revenue(store, clock):
    booking = await book(store)
    clock.set("2026-12-16T12:00:00+00:00")
    run = await store.reports.refresh()
    assert run["errors"] == [] and run["bookings"] == 1
    rows = by_line(store.reports.rows())
    disp = rows["disp"]
    assert (disp["source"], disp["revenue_estimated"]) == ("report", False)
    per_day = disp["units"] // 31
    assert disp["delivered"] == per_day * 16
    assert disp["clicks"] == (per_day // 1000) * 16
    assert disp["revenue"] == pytest.approx(round(per_day * disp["rate"] / 1000, 2) * 16, abs=0.05)
    assert disp["expected"] == round(disp["units"] * 16 / 31) and disp["status"] == "on pace"
    assert disp["order_ref"] and disp["line_ref"] and disp["template_name"] == "Markets package"
    assert disp["buyer_name"] == "Agency Alpha"
    daily = store.reports.daily(booking.booking_id)
    assert daily["has_report"] and len([d for d in daily["days"] if d["line_item_id"] == "disp"]) == 16
    assert daily["days"][0]["date"] == "2026-12-01"


async def test_a_system_without_a_report_shows_its_delivered_units_and_an_estimate(store, clock):
    store.connections.save(conn("harbor-gam", "Harbor GAM", "gam", ["display"], default=True))
    store.connections.save(conn("harbor-fw", "Harbor FreeWheel", "freewheel", ["video"]))
    await book(store)
    clock.set("2026-12-16T12:00:00+00:00")
    await store.reports.refresh()
    rows = by_line(store.reports.rows())
    assert (rows["disp"]["source"], rows["disp"]["booked_in"]) == ("report", "Harbor GAM")
    vid = rows["vid"]
    assert (vid["source"], vid["booked_in"], vid["clicks"]) == ("status", "Harbor FreeWheel", None)
    assert vid["delivered"] > 0 and vid["revenue_estimated"] is True
    assert vid["revenue"] == round(vid["delivered"] * vid["rate"] / 1000, 2)
    assert store.reports.rows()["totals"]["revenue_estimated"] is True


async def test_one_ad_server_failing_does_not_stop_the_others(store, clock, monkeypatch):
    store.connections.save(conn("harbor-gam", "Harbor GAM", "gam", ["display"], default=True))
    store.connections.save(conn("harbor-op", "Harbor Operative", "operative", ["video"]))
    await book(store)
    clock.set("2026-12-16T12:00:00+00:00")

    async def down(self, order_ids, start, end):
        raise AdapterError("report service unavailable")

    monkeypatch.setattr(SandboxGamTransport, "report", down)
    run = await store.reports.refresh()
    assert run["errors"] == ["Harbor GAM: report service unavailable"]
    rows = by_line(store.reports.rows())
    assert rows["disp"]["source"] == "status" and rows["disp"]["delivered"] > 0  # status still refreshed
    assert rows["vid"]["delivered"] > 0
    assert store.reports.rows()["errors"] == run["errors"]


async def test_after_the_flight_lines_are_completed(store, clock):
    await book(store)
    clock.set("2027-01-05T12:00:00+00:00")
    await store.reports.refresh()
    statuses = {r["status"] for r in store.reports.rows()["rows"]}
    assert statuses <= {"completed", "under-delivered"}
    disp = by_line(store.reports.rows())["disp"]
    assert disp["status"] == ("completed" if disp["delivered"] >= 0.98 * disp["units"] else "under-delivered")


async def test_filters_pick_template_buyer_ad_server_and_dates(store, clock):
    store.connections.save(conn("harbor-gam", "Harbor GAM", "gam", ["display"], default=True))
    store.connections.save(conn("harbor-fw", "Harbor FreeWheel", "freewheel", ["video"]))
    first = await book(store, "booking-1", "Markets package", "alpha")
    second = await book(store, "booking-2", "Sports package", "beta")
    clock.set("2026-12-16T12:00:00+00:00")
    await store.reports.refresh()
    report = store.reports.rows()
    assert report["totals"]["bookings"] == 2 and report["totals"]["lines"] == 4
    assert {f["name"] for f in report["filters"]["templates"]} == {"Markets package", "Sports package"}
    assert {f["name"] for f in report["filters"]["buyers"]} == {"Agency Alpha", "Beta Agency"}
    assert {f["id"] for f in report["filters"]["ad_servers"]} == {"harbor-gam", "harbor-fw"}
    only = store.reports.rows(template_id=second.template_id)["rows"]
    assert {r["booking_id"] for r in only} == {second.booking_id}
    assert {r["booking_id"] for r in store.reports.rows(buyer_id="alpha")["rows"]} == {first.booking_id}
    in_freewheel = store.reports.rows(connection_id="harbor-fw")["rows"]
    assert [r["line_item_id"] for r in in_freewheel] == ["vid", "vid"]  # each booking's video line
    week = store.reports.rows(date_from=date(2026, 12, 1), date_to=date(2026, 12, 7))
    disp = next(r for r in week["rows"] if r["line_item_id"] == "disp")
    assert disp["clicks"] == (disp["units"] // 31 // 1000) * 7  # only that week's days
    assert store.reports.rows(date_from=date(2027, 2, 1))["rows"] == []


async def test_gam_orders_carry_the_template_name(store):
    await book(store)
    [order] = store.gateway.execution.fallback.transport.orders.values()
    assert order["name"].startswith("OpenProposal · Markets package · Agency Alpha · prop_")


async def test_reports_over_http(tmp_path, clock, gam, deals):
    db = str(tmp_path / "store.db")
    store = make_store(clock, gam, deals, db=db)
    add_parties(store)
    admin = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(store)),
        base_url=BASE,
        headers={"authorization": f"Bearer {mint_operator_key(db)}"},
    )
    booking = await book(store)
    clock.set("2026-12-16T12:00:00+00:00")
    r = await admin.post("/admin/v1/reports/refresh")
    assert r.status_code == 200 and r.json()["errors"] == []
    r = await admin.get("/admin/v1/reports", params={"template_id": booking.template_id})
    assert r.status_code == 200 and r.json()["totals"]["lines"] == 2
    r = await admin.get("/admin/v1/reports.csv")
    assert r.headers["content-type"].startswith("text/csv")
    header, *lines = r.text.strip().split("\n")
    assert header.startswith("booking_id,proposal_id,proposal_name,template_name") and len(lines) == 2
    r = await admin.get(f"/admin/v1/reports/{booking.booking_id}/daily")
    assert r.json()["has_report"] and len(r.json()["days"]) == 32  # disp and vid, 16 days each
    assert (await admin.get("/admin/v1/reports/bkg_nope/daily")).status_code == 404
