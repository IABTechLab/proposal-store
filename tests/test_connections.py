"""Ad server connections: set up once in the store, then each booked line goes to the system its
channel books in, and everything after (creative, targeting, delivery) follows it there."""

from __future__ import annotations

import httpx
import pytest
from conftest import add_parties, buyer, make_store, template_input, to
from test_api_e2e import BASE, mint_operator_key

from proposal_store.adapters import (
    EXECUTION_TYPES,
    BookRequest,
    Connection,
    ConnectionField,
    ExecutionType,
    GamAdapter,
    SandboxGamTransport,
    SandboxOpenDirectTransport,
)
from proposal_store.api import create_app
from proposal_store.core import wire
from proposal_store.errors import AdapterError, Conflict, Invalid, NotFound
from proposal_store.models import BookingState, Commitment
from proposal_store.testing import check_execution_adapter


def commit(key: str, amount: float = 60_000, lines: tuple[str, ...] = ("disp", "vid")) -> Commitment:
    return Commitment(
        amount=amount,
        flight_start="2026-12-01",
        flight_end="2026-12-31",
        idempotency_key=key,
        line_item_ids=list(lines),
    )


def conn(cid: str, name: str, type: str, channels: list[str], **kw) -> Connection:
    return Connection(connection_id=cid, name=name, type=type, channels=channels, **kw)


@pytest.fixture
def store(clock, gam, deals):
    s = make_store(clock, gam, deals)
    add_parties(s)
    return s


@pytest.fixture
def two(store):
    """Display books in Harbor's GAM (also the default), video in its OMS."""
    store.connections.save(conn("harbor-gam", "Harbor GAM", "gam", ["display"], default=True))
    store.connections.save(conn("harbor-oms", "Harbor OMS", "opendirect", ["video"]))
    return store


def sandbox_gam(store, cid: str) -> SandboxGamTransport:
    return SandboxGamTransport(storage=store.storage, state_key=cid)


def sandbox_oms(store, cid: str) -> SandboxOpenDirectTransport:
    return SandboxOpenDirectTransport(storage=store.storage, state_key=cid)


async def accept(store, key="booking-1", pin: dict[str, str] | None = None):
    t_in = template_input()
    if pin:
        t_in = t_in.model_copy(
            update={
                "line_items": [
                    li.model_copy(update={"execution_connection": pin.get(li.line_item_id)})
                    for li in t_in.line_items
                ]
            }
        )
    t = await store.book.shelve(t_in, "operator:test")
    [p] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
    return p, await store.gateway.accept(p, buyer(acting_for="volt"), commit(key))


async def test_with_no_connection_bookings_go_where_env_says(store, gam):
    _, booking = await accept(store)
    assert booking.state == BookingState.BOOKED
    assert {bl.connection_id for bl in booking.lines} == {None}
    assert booking.booked_in == "Google Ad Manager (sandbox)"
    assert len(gam.orders) == 1  # the fallback (.env) adapter's sandbox
    assert store.info()["connections"] == []


async def test_each_line_books_in_the_system_for_its_channel(two, gam):
    _, booking = await accept(two)
    assert booking.state == BookingState.BOOKED, booking.error
    by_line = {bl.line_item_id: bl for bl in booking.lines}
    assert (by_line["disp"].connection_id, by_line["disp"].booked_in) == ("harbor-gam", "Harbor GAM")
    assert (by_line["vid"].connection_id, by_line["vid"].booked_in) == ("harbor-oms", "Harbor OMS")
    assert booking.booked_in == "Harbor GAM + Harbor OMS"

    [order] = sandbox_gam(two, "harbor-gam").orders.values()
    assert order["externalOrderId"] == "booking-1:harbor-gam"
    assert [li["externalId"] for li in sandbox_gam(two, "harbor-gam").line_items.values()] == ["disp"]
    oms = sandbox_oms(two, "harbor-oms")
    [od_order] = oms.orders.values()
    assert od_order["ext"]["openproposal"]["idempotency_key"] == "booking-1:harbor-oms"
    assert [ln["ext"]["openproposal"]["line_item_id"] for ln in oms.lines_by_id.values()] == ["vid"]
    assert gam.orders == {}  # nothing reached the .env adapter
    refs = {r["role"] for r in by_line["vid"].external_references}
    assert "order" in refs


async def test_delivery_creative_and_targeting_go_back_to_the_system_that_booked_each_line(two):
    _, booking = await accept(two)
    statuses = await two.execution.status(booking)
    assert sorted(s.line_item_id for s in statuses) == ["disp", "vid"]

    refs = await two.execution.traffic(
        booking, [{"line_item_id": "vid", "asset_id": "a1", "format_ref": "video", "url_or_tag": "https://x"}]
    )
    assert list(refs) == ["a1"]
    assert len(sandbox_oms(two, "harbor-oms").creatives) == 1
    assert sandbox_gam(two, "harbor-gam").creatives == {}

    await two.execution.update_targeting(booking, {"disp": {"geo": ["US"]}})
    [disp] = sandbox_gam(two, "harbor-gam").line_items.values()
    assert disp["targeting"]["geoTargeting"] == {"targetedLocations": ["US"]}


async def test_each_system_is_shown_only_its_own_lines_under_its_own_key(store):
    seen: list[tuple[str, str, list[str]]] = []

    def spy(c, ctx):
        adapter = EXECUTION_TYPES["gam"].build(c, ctx)
        real = adapter.status

        async def status(booking):
            seen.append((c.connection_id, booking.idempotency_key, [bl.line_item_id for bl in booking.lines]))
            return await real(booking)

        adapter.status = status  # type: ignore[method-assign]
        return adapter

    store.connections.types = {**EXECUTION_TYPES, "spy": ExecutionType("spy", "Spy", "", spy)}
    store.connections.save(conn("one", "One", "spy", ["display"]))
    store.connections.save(conn("two", "Two", "spy", ["video"]))
    _, booking = await accept(store)
    await store.execution.status(booking)
    assert sorted(seen) == [("one", "booking-1:one", ["disp"]), ("two", "booking-1:two", ["vid"])]


async def test_a_template_line_can_be_pinned_to_a_connection(two):
    _, booking = await accept(two, pin={"disp": "harbor-oms"})
    assert {bl.connection_id for bl in booking.lines} == {"harbor-oms"}
    assert sandbox_gam(two, "harbor-gam").orders == {}


async def test_unclaimed_channels_go_to_the_default_then_to_env(store, gam):
    store.connections.save(conn("harbor-oms", "Harbor OMS", "opendirect", ["video"]))
    _, booking = await accept(store)
    assert {bl.line_item_id: bl.connection_id for bl in booking.lines} == {"disp": None, "vid": "harbor-oms"}
    assert booking.booked_in == "Google Ad Manager (sandbox) + Harbor OMS"
    assert len(gam.orders) == 1

    store.connections.save(conn("harbor-gam", "Harbor GAM", "gam", [], default=True))
    _, again = await accept(store, key="booking-2")
    assert {bl.line_item_id: bl.connection_id for bl in again.lines} == {
        "disp": "harbor-gam",
        "vid": "harbor-oms",
    }


def flaky_type(state: dict) -> ExecutionType:
    """A GAM sandbox that fails while `state["down"]` is set."""

    def build(c, ctx):
        adapter = GamAdapter(
            SandboxGamTransport(clock=ctx.clock, storage=ctx.storage, state_key=c.connection_id)
        )
        real = adapter.book

        async def book(request: BookRequest):
            if state["down"]:
                raise AdapterError("network unreachable")
            return await real(request)

        adapter.book = book  # type: ignore[method-assign]
        return adapter

    return ExecutionType("flaky", "Flaky", "Fails on demand.", build)


async def test_a_retry_after_one_system_failed_books_only_what_is_missing(store):
    state = {"down": True}
    store.connections.types = {**EXECUTION_TYPES, "flaky": flaky_type(state)}
    store.connections.save(conn("harbor-gam", "Harbor GAM", "gam", ["display"]))
    store.connections.save(conn("harbor-oms", "Harbor Flaky", "flaky", ["video"]))
    proposal, booking = await accept(store)
    assert booking.state == BookingState.FAILED
    assert booking.error.startswith("Harbor Flaky: network unreachable (already placed in Harbor GAM")
    assert len(sandbox_gam(store, "harbor-gam").orders) == 1

    still = await store.gateway.retry(booking.booking_id, "operator:test")  # still down
    assert still.state == BookingState.FAILED and len(sandbox_gam(store, "harbor-gam").orders) == 1

    state["down"] = False
    retried = await store.gateway.retry(booking.booking_id, "operator:test")
    assert retried.state == BookingState.BOOKED
    assert len(sandbox_gam(store, "harbor-gam").orders) == 1  # the first order, not a second
    assert len(sandbox_gam(store, "harbor-oms").orders) == 1
    with pytest.raises(Conflict):
        await store.gateway.retry(booking.booking_id, "operator:test")  # only a failed booking
    events = [e["kind"] for e in store.book.storage.events(proposal.proposal_id)]
    assert "booking.retried" in events


async def test_inventory_comes_from_each_system_for_the_channels_it_books(two):
    units = await two.execution.source()
    by_conn = {}
    for u in units:
        by_conn.setdefault(u.attributes.get("connection_id"), set()).add(u.channel)
    # GAM is the default, so it takes every channel the OMS does not claim.
    assert by_conn["harbor-oms"] == {"video"}
    assert "video" not in by_conn["harbor-gam"] and "display" in by_conn["harbor-gam"]
    assert None not in by_conn


async def test_the_pin_never_reaches_the_buyer(two):
    proposal, _ = await accept(two, pin={"disp": "harbor-oms"})
    assert "execution_connection" not in str(wire.full(proposal))


def test_saving_checks_the_type_its_fields_and_overlaps(store):
    with pytest.raises(Invalid):
        store.connections.save(conn("x", "X", "nope", ["display"]))
    with pytest.raises(Invalid):
        store.connections.save(conn("x", "X", "gam", ["display"], config={"password": "p"}))
    with pytest.raises(ValueError):
        conn("Bad Id", "X", "gam", ["display"])
    store.connections.save(conn("a", "A", "gam", ["display", "video"]))
    with pytest.raises(Conflict, match="A already books video"):
        store.connections.save(conn("b", "B", "opendirect", ["video", "ctv"]))
    store.connections.save(conn("b", "B", "opendirect", ["video", "ctv"], active=False))  # off: no overlap

    store.connections.save(conn("c", "C", "gam", ["audio"], default=True))
    store.connections.save(conn("d", "D", "gam", ["dooh"], default=True))
    assert [c.connection_id for c in store.connections.list() if c.default] == ["d"]
    assert store.connections.get("d").channels == ["ooh"]  # dooh before 1.0


def test_secrets_are_kept_masked_and_live_needs_a_live_client(store):
    secretive = ExecutionType(
        "vendor",
        "Vendor",
        "",
        EXECUTION_TYPES["gam"].build,
        fields=[
            ConnectionField("account", "Account"),
            ConnectionField("token", "Token", secret=True, live=True),
        ],
        live_available=True,
    )
    store.connections.types = {**EXECUTION_TYPES, "vendor": secretive}
    saved = store.connections.save(conn("v", "V", "vendor", ["display"], config={"token": "s3cret"}))
    view = store.connections.view(saved)
    assert view["config"]["token"] == "••••••" and view["mode"] == "live"
    resaved = store.connections.save(conn("v", "V2", "vendor", ["display"], config={"token": "••••••"}))
    assert resaved.config["token"] == "s3cret" and resaved.name == "V2"

    sandbox_only = ExecutionType(
        "later",
        "Later",
        "",
        EXECUTION_TYPES["gam"].build,
        fields=[ConnectionField("token", "Token", live=True)],
    )
    store.connections.types["later"] = sandbox_only
    with pytest.raises(Invalid, match="not built yet"):
        store.connections.save(conn("l", "L", "later", ["audio"], config={"token": "t"}))
    assert (
        store.connections.view(store.connections.save(conn("l", "L", "later", ["audio"])))["mode"]
        == "sandbox"
    )
    assert [f["key"] for f in sandbox_only.view()["fields"]] == []  # no credential fields to fill yet


async def test_a_connection_that_booked_cannot_be_deleted_but_can_be_turned_off(two):
    _, booking = await accept(two)
    with pytest.raises(Conflict):
        two.connections.delete("harbor-oms", in_use=True)
    two.connections.save(conn("harbor-oms", "Harbor OMS", "opendirect", ["video"], active=False))
    assert len(await two.execution.status(booking)) == 2  # its booked lines still reach it
    _, later = await accept(two, key="booking-2")
    assert {bl.line_item_id: bl.connection_id for bl in later.lines}["vid"] == "harbor-gam"  # the default now
    two.connections.delete("harbor-oms", in_use=False)
    with pytest.raises(NotFound):
        two.connections.get("harbor-oms")


async def test_a_pin_to_a_connection_that_is_off_fails_the_booking(two):
    two.connections.save(conn("harbor-oms", "Harbor OMS", "opendirect", ["video"], active=False))
    _, booking = await accept(two, pin={"vid": "harbor-oms"})
    assert booking.state == BookingState.FAILED and "turned off" in booking.error


async def test_the_router_conforms(two):
    assert await check_execution_adapter(two.execution) == []


async def test_connections_over_http(tmp_path, clock, gam, deals):
    db = str(tmp_path / "store.db")
    store = make_store(clock, gam, deals, db=db)
    add_parties(store)
    key = mint_operator_key(db)
    admin = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(store)),
        base_url=BASE,
        headers={"authorization": f"Bearer {key}"},
    )
    r = await admin.get("/admin/v1/connections")
    body = r.json()
    assert body["connections"] == [] and body["fallback"]["label"] == "Google Ad Manager (sandbox)"
    assert {t["key"] for t in body["types"]} >= {"gam", "opendirect"}

    r = await admin.put(
        "/admin/v1/connections/harbor-oms",
        json={"name": "Harbor OMS", "type": "opendirect", "channels": ["video", "ctv"]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["mode"] == "sandbox"
    r = await admin.put("/admin/v1/connections/x", json={"name": "X", "type": "gam", "channels": ["video"]})
    assert r.status_code == 409
    r = await admin.post("/admin/v1/connections/harbor-oms/test")
    assert r.json()["ok"] is True and r.json()["units"] > 0

    r = await admin.get("/admin/v1/inventory")
    assert {u["attributes"].get("connection_id") for u in r.json()["units"] if u["channel"] == "video"} == {
        "harbor-oms"
    }
    _, booking = await accept(store)
    r = await admin.get("/admin/v1/connections")
    [listed] = r.json()["connections"]
    assert listed["in_use"] is True
    assert (await admin.delete("/admin/v1/connections/harbor-oms")).status_code == 409
    assert (await admin.post(f"/admin/v1/bookings/{booking.booking_id}/retry")).status_code == 409
