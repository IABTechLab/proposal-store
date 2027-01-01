"""Execute, when something goes wrong or takes time: an order that only part of the seller's systems took,
an approval Google is not ready for, how far a counter may go, deal checks and problems a buyer reports."""

from __future__ import annotations

import httpx
import pytest
from buyer import Passported
from conftest import add_parties, buyer, give_seats, make_store, template_input, to
from test_api_e2e import BASE
from test_connections import accept, commit, conn, flaky_type, sandbox_gam
from test_workflow import approval, system

from proposal_store.adapters import (
    EXECUTION_TYPES,
    ExecutionType,
    GamAdapter,
    SandboxGamTransport,
)
from proposal_store.adapters.base import NotYet
from proposal_store.api import create_app
from proposal_store.core.usage import Usage
from proposal_store.errors import AdapterError, Conflict, Invalid
from proposal_store.models import BookingState, ChangeRequest, Counter, IssueReport


@pytest.fixture
def store(clock, gam, deals):
    s = make_store(clock, gam, deals)
    add_parties(s)
    return s


@pytest.fixture
def half(store):
    """Display books in GAM; the system that books video is down."""
    state = {"down": True}
    store.connections.types = {**EXECUTION_TYPES, "flaky": flaky_type(state)}
    store.connections.save(conn("harbor-gam", "Harbor GAM", "gam", ["display"]))
    store.connections.save(conn("harbor-oms", "Harbor Flaky", "flaky", ["video"]))
    return store, state


def units(store, booking, line_id):
    source = store.book.source(booking.template_id, line_id)
    return Usage(store.book).remaining(booking.template_id, source)


# --- all or nothing --------------------------------------------------------------------


async def test_inventory_a_system_already_booked_is_not_sold_again(half):
    store, _ = half
    p, b = await accept(store)
    sold = next(bl.units for bl in b.lines if bl.line_item_id == "disp")
    assert b.state == BookingState.FAILED
    source = store.book.source(b.template_id, "disp")
    assert units(store, b, "disp") == source.capacity_units - sold
    with pytest.raises(Conflict, match="cancel the order first"):
        await store.distribution.withdraw(p.proposal_id, "operator:test")
    with pytest.raises(Conflict, match="went through in part"):
        await store.gateway.accept(store.book.proposal(p.proposal_id), buyer(), commit("another-key"))


async def test_cancelling_a_failed_order_undoes_every_system(half):
    store, state = half
    p, b = await accept(store)
    b = await store.changes.undo(b.booking_id, "operator:test", "our system is down")
    assert b.state == BookingState.REJECTED and not b.placed()
    assert [(s.name, s.state) for s in b.changes[-1].systems] == [
        ("Harbor GAM", "done"),
        ("Harbor Flaky", "done"),  # it never had the order
    ]


async def test_a_system_that_cannot_cancel_keeps_the_inventory_reserved(half, monkeypatch):
    store, _ = half
    _, b = await accept(store)

    async def refuse(self, request):
        raise AdapterError("no")

    with monkeypatch.context() as m:
        m.setattr(GamAdapter, "cancel", refuse)
        b = await store.changes.undo(b.booking_id, "operator:test")
    source = store.book.source(b.template_id, "disp")
    assert b.placed() and units(store, b, "disp") < source.capacity_units
    b = await store.changes.retry(b.booking_id, b.changes[-1].change_id)
    assert not b.placed() and units(store, b, "disp") == source.capacity_units
    assert [o["status"] for o in sandbox_gam(store, "harbor-gam").orders.values()] == ["ARCHIVED"]


async def test_nothing_is_sent_when_one_system_would_refuse(store):
    store.connections.save(conn("harbor-gam", "Harbor GAM", "gam", ["display"]))
    store.connections.save(conn("harbor-fw", "Harbor FreeWheel", "freewheel", ["video"]))
    p, b = await accept(store)  # this buyer has no DSP seat, and a deal needs one
    assert b.state == BookingState.FAILED and "no DSP seat" in b.error
    assert sandbox_gam(store, "harbor-gam").orders == {} and not b.placed()
    give_seats(store)
    b = await store.gateway.retry(b.booking_id, "operator:test")
    assert b.state == BookingState.BOOKED


async def test_a_buyer_can_order_again_when_the_first_try_left_nothing(store):
    state = {"down": True}
    store.connections.types = {**EXECUTION_TYPES, "flaky": flaky_type(state)}
    store.connections.save(conn("only", "Harbor Flaky", "flaky", [], default=True))
    p, b = await accept(store)
    assert b.state == BookingState.FAILED and [s.name for s in b.unsure] == ["Harbor Flaky"]
    state["down"] = False
    again = await store.gateway.accept(store.book.proposal(p.proposal_id), buyer(), commit("a-second-key"))
    assert again.state == BookingState.BOOKED and len(sandbox_gam(store, "only").orders) == 1


# --- a system that is not ready ----------------------------------------------------------


def slow_type(state: dict) -> ExecutionType:
    """A GAM sandbox that approves orders only once `state["ready"]`."""

    def build(c, ctx):
        transport = SandboxGamTransport(clock=ctx.clock, storage=ctx.storage, state_key=c.connection_id)
        real = transport.approve_order

        async def approve(order_id):
            if not state["ready"]:
                raise state.get("error") or NotYet("a forecast, so it can approve the order")
            await real(order_id)

        transport.approve_order = approve  # type: ignore[method-assign]
        return GamAdapter(transport, approve=True, limits=True)

    return ExecutionType("slow", "Slow", "Not ready at first.", build)


async def test_an_order_google_cannot_approve_yet_is_approved_later(store, clock):
    state: dict = {"ready": False}
    store.connections.types = {**EXECUTION_TYPES, "slow": slow_type(state)}
    store.connections.save(conn("g", "Harbor GAM", "slow", [], default=True))
    _, b = await accept(store)
    assert b.state == BookingState.BOOKED
    [step] = b.unfinished
    assert (step.name, step.waiting_for) == ("Harbor GAM", "a forecast, so it can approve the order")

    assert await store.gateway.finish_waiting() == 0  # not time yet
    clock.set("2026-11-14T12:00:00+00:00")
    assert await store.gateway.finish_waiting() == 1
    [step] = store.book.booking(b.booking_id).unfinished
    assert step.error is None

    clock.set("2026-11-25T12:00:00+00:00")  # more than a week: a person should look
    await store.gateway.finish_waiting()
    assert "finish it there" in store.book.booking(b.booking_id).unfinished[0].error

    state["ready"] = True
    b = await store.gateway.retry(b.booking_id, "operator:test")
    assert b.unfinished == []
    assert [o["status"] for o in sandbox_gam(store, "g").orders.values()] == ["APPROVED"]


async def test_a_refused_approval_says_why_and_keeps_trying(store, clock):
    state: dict = {"ready": False}
    store.connections.types = {**EXECUTION_TYPES, "slow": slow_type(state)}
    store.connections.save(conn("g", "Harbor GAM", "slow", [], default=True))
    _, b = await accept(store)
    state["error"] = AdapterError("PERMISSION_DENIED")
    clock.set("2026-11-14T12:00:00+00:00")
    await store.gateway.finish_waiting()
    assert store.book.booking(b.booking_id).unfinished[0].error == "Harbor GAM: PERMISSION_DENIED"
    state["ready"] = True
    clock.set("2026-11-15T12:00:00+00:00")
    await store.gateway.finish_waiting()
    assert store.book.booking(b.booking_id).unfinished == []


# --- counteroffers -----------------------------------------------------------------------


def ask(rate: float) -> Counter:
    return Counter(asks=[{"line_item_id": "disp", "gross_rate": rate}])


async def sent(store):
    t = await store.book.shelve(template_input(), "operator:test")
    [p] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
    return p


async def test_the_floor_is_the_only_limit_on_a_counter(store):
    p = await sent(store)
    low = await store.gateway.counter(p, buyer(), ask(0.01))
    assert low.line("disp").price().agreed_rate == p.line("disp").price().min_rate
    p = await sent(store)
    fair = p.line("disp").price().gross_rate - 0.5
    met = await store.gateway.counter(p, buyer(), ask(fair))
    assert met.line("disp").price().agreed_rate == fair


async def test_no_counter_takes_more_off_than_the_limit(store):
    store.set_counter_limit(10)
    p = await sent(store)
    for _ in range(2):  # asking again gets no further
        p = await store.gateway.counter(p, buyer(), ask(0.01))
        assert p.line("disp").price().agreed_rate == 18.0
    assert store.book.storage.events(p.proposal_id)[-1]["data"]["held_by_limit"] == ["disp"]
    fair = await store.gateway.counter(await sent(store), buyer(), ask(19))
    assert fair.line("disp").price().agreed_rate == 19
    store.set_counter_limit(90)
    low = await store.gateway.counter(await sent(store), buyer(), ask(0.01))
    assert low.line("disp").price().agreed_rate == 16.0, "the floor still holds"


async def test_the_limit_holds_an_agent_too(store):
    class Generous:
        name = "generous"

        async def counter(self, proposal, counter):
            return {"rates": {"disp": 1.0}}

    store.set_counter_limit(10)
    store.gateway.agent = Generous()
    p = await store.gateway.counter(await sent(store), buyer(), ask(0.01))
    assert p.line("disp").price().agreed_rate == 18.0


async def test_the_limit_is_set_over_http_and_a_buyer_never_learns_it(store):
    p = await sent(store)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(store)), base_url=BASE) as c:
        op = {"authorization": f"Bearer {store.identity.mint_key('operator', 'test')}"}
        assert (await c.put("/admin/v1/counter-limit", json={"most_off": 101}, headers=op)).status_code == 422
        r = await c.put("/admin/v1/counter-limit", json={"most_off": 5}, headers=op)
        assert r.json()["max_counter_discount"] == 5
        mine = Passported(store)
        body = {"asks": [{"line_item_id": "disp", "gross_rate": 0.01}]}
        r = await c.post(f"/op/v1/proposals/{p.proposal_id}/counter", json=body, auth=mine)
        assert r.status_code == 200 and "limit" not in r.text, r.text
    assert store.book.proposal(p.proposal_id).line("disp").price().agreed_rate == 19.0


async def test_the_number_of_counters_can_be_limited(store):
    store.settings.max_counter_rounds = 1
    p = await store.gateway.counter(await sent(store), buyer(), ask(19))
    with pytest.raises(Conflict, match="1 rounds"):
        await store.gateway.counter(p, buyer(), ask(18))
    store.settings.max_counter_rounds = None
    await store.gateway.counter(p, buyer(), ask(18))


# --- deals, allowed changes and problems ---------------------------------------------------


async def test_the_systems_with_deals_say_how_they_stand(store):
    store.connections.save(conn("pm", "PubMatic", "pubmatic", []))
    _, b = await accept(store)
    [found] = await store.gateway.deals(b.booking_id)  # the ad server has no deals to say anything about
    assert found["system"] == "PubMatic" and found["error"] is None
    assert {d["state"] for d in found["deals"]} == {"active"}


async def test_allowed_changes_follow_the_order(store):
    _, b = await accept(store)
    allowed = {a["action"]: a for a in store.changes.allowed(b)}
    assert allowed["change_dates"]["instant_days"] == 3 and allowed["cancel"]["mode"] == "seller"
    assert allowed["report_problem"]["mode"] == "instant"
    p = store.book.proposal(b.proposal_id)
    b = await store.changes.ask(p, buyer(), ChangeRequest(cancel=True))
    assert [a["action"] for a in store.changes.allowed(b)] == ["report_problem"]  # one is waiting already
    b = await store.changes.approve(b.booking_id, b.changes[-1].change_id, "operator:test")
    assert store.changes.allowed(b) == []


async def test_dates_need_the_seller_when_the_order_needed_approval(store):
    store.connections.save(conn("g", "Harbor GAM", "gam", [], default=True))
    store.workflow.save([approval("sales"), system("g")])
    _, b = await accept(store)
    assert store.changes.allowed(b) == []
    b = await store.gateway.approve(b.booking_id, "operator:test")
    [dates] = [a for a in store.changes.allowed(b) if a["action"] == "change_dates"]
    assert "instant_days" not in dates


async def test_a_problem_is_reported_seen_and_resolved(store):
    p, b = await accept(store)
    app = create_app(store)
    buys = Passported(store)
    runs = {"authorization": f"Bearer {store.identity.mint_key('operator', 'test')}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as c:
        path = f"/op/v1/proposals/{p.proposal_id}"
        body = {"category": "tracking", "description": "No clicks since Monday", "line_item_id": "disp"}
        body["idempotency_key"] = "report-0001"
        r = await c.post(f"{path}/problems", json=body, auth=buys)
        assert r.status_code == 201, r.text
        again = await c.post(f"{path}/problems", json=body, auth=buys)
        assert again.json()["issue_id"] == r.json()["issue_id"]
        assert (await c.get("/admin/v1/overview", headers=runs)).json()["open_problems"] == 1

        at = f"/admin/v1/bookings/{b.booking_id}/problems/{r.json()['issue_id']}"
        assert (await c.post(at, json={"answer": "seen"}, headers=runs)).status_code == 200
        assert (await c.post(at, json={"answer": "resolved"}, headers=runs)).status_code == 422
        done = await c.post(at, json={"answer": "resolved", "note": "Tag fixed"}, headers=runs)
        assert done.status_code == 200
        [seen] = (await c.get(f"{path}/status", auth=buys)).json()["booking"]["problems"]
        assert (seen["state"], seen["note"], seen["category"]) == ("resolved", "Tag fixed", "tracking")
        assert (await c.get("/admin/v1/overview", headers=runs)).json()["open_problems"] == 0


async def test_a_problem_needs_an_order_and_a_line_on_it(store):
    p = await sent(store)
    report = IssueReport(category="delivery", description="Nothing runs")
    with pytest.raises(Conflict):
        store.issues.report(p, buyer(), report)
    _, b = await accept(store)
    p = store.book.proposal(b.proposal_id)
    with pytest.raises(Invalid):
        store.issues.report(p, buyer(), report.model_copy(update={"line_item_id": "nope"}))


async def test_a_systems_audiences_become_catalog_entries(store):
    store.connections.save(conn("g", "Harbor GAM", "gam", [], default=True))
    store.connections.save(conn("fw", "Harbor FreeWheel", "freewheel", ["ctv"]))
    app = create_app(store)
    headers = {"authorization": f"Bearer {store.identity.mint_key('operator', 'test')}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE, headers=headers) as c:
        found = (await c.get("/admin/v1/connections/g/audiences")).json()
        assert found["origin"] == "Harbor GAM"
        one = found["entries"][0]
        assert one["id"] == "gam:7100001" and one["activation"]["ref"] == "7100001"
        body = {"collection": "google-audiences", "entries": found["entries"], "origin": "Harbor GAM"}
        assert (await c.post("/admin/v1/catalog/collections", json=body)).status_code == 201
        assert (await c.get("/admin/v1/connections/fw/audiences")).status_code == 501
