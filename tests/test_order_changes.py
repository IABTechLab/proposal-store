"""After an order is booked: the buyer asks to change or cancel it, the seller answers, every system
that has the order follows, and the money and inventory stay right."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from buyer import Passported
from conftest import add_parties, make_store, template_input, to
from test_api_e2e import BASE
from test_connections import accept as accepted
from test_connections import commit, conn, sandbox_gam

from proposal_store.adapters import GamAdapter, SandboxSalesforceTransport
from proposal_store.api import create_app
from proposal_store.core.digest import record_digest
from proposal_store.core.workflow import Step
from proposal_store.errors import AdapterError, Conflict, Forbidden, Invalid, NotFound
from proposal_store.models import BookingState, ChangeRequest, Principal, Stage

ALPHA = Principal(kind="buyer", id="alpha", acting_for="volt")


@pytest.fixture
def store(clock, gam, deals):
    s = make_store(clock, gam, deals)
    add_parties(s)
    s.connections.save(conn("gam", "Harbor GAM", "gam", [], default=True))
    s.connections.save(conn("crm", "Salesforce", "salesforce", []))
    s.workflow.save([Step(step_id=c, kind="system", connection_id=c) for c in ("gam", "crm")])
    return s


async def accept(store):
    p, b = await accepted(store)
    return store.book.proposal(p.proposal_id), b


async def used(store) -> float:
    return (await store.accounts.account(store.identity.buyer("alpha"))).credit_used


def line(b, lid="disp"):
    return next(bl for bl in b.lines if bl.line_item_id == lid)


def gam_line(store, lid="disp"):
    return next(li for li in sandbox_gam(store, "gam").line_items.values() if li["externalId"] == lid)


def opportunity(store):
    [o] = SandboxSalesforceTransport(store.storage, "crm").records["Opportunity"].values()
    return o


def ask(**kw) -> ChangeRequest:
    return ChangeRequest.model_validate(kw)


async def test_a_buyers_change_waits_then_reaches_every_system(store):
    p, b = await accept(store)
    was, units = b.total, line(b).units
    b = await store.changes.ask(p, ALPHA, ask(lines={"disp": {"units": units + 100_000}}, reason="more"))
    [c] = b.changes
    assert c.state == "waiting" and b.total == was and gam_line(store)["unitsBought"] == units
    assert (await store.changes.ask(p, ALPHA, c.request)).changes == b.changes  # asked twice, kept once
    with pytest.raises(Conflict):
        await store.changes.ask(p, ALPHA, ask(cancel=True))

    b = await store.changes.approve(b.booking_id, c.change_id, "operator:a")
    [c] = b.changes
    assert (c.state, c.decided_by) == ("applied", "operator:a")
    assert [(s.name, s.state) for s in c.systems] == [("Harbor GAM", "done"), ("Salesforce", "done")]
    more = 100_000 * line(b).agreed_rate / 1000
    assert b.total == pytest.approx(was + more, abs=0.02)
    assert await used(store) == pytest.approx(b.total, abs=0.01)
    assert gam_line(store)["unitsBought"] == units + 100_000 and opportunity(store)["Amount"] == b.total
    with pytest.raises(Conflict):  # a double click
        await store.changes.approve(b.booking_id, c.change_id, "operator:a")


async def test_a_small_move_of_the_dates_needs_nobody(store):
    p, b = await accept(store)
    end = b.commitment.flight_end
    b = await store.changes.ask(p, ALPHA, ask(flight_end=end + timedelta(days=3)))
    assert b.changes[-1].state == "applied" and b.commitment.flight_end == end + timedelta(days=3)
    assert gam_line(store)["endDate"] == (end + timedelta(days=3)).isoformat()
    b = await store.changes.ask(p, ALPHA, ask(flight_end=end + timedelta(days=10)))
    assert b.changes[-1].state == "waiting"


async def test_a_small_move_waits_when_the_order_needed_approval(store):
    steps = [Step(step_id="sales", kind="approval", name="Sales")]
    store.workflow.save(steps + [Step(step_id="gam", kind="system", connection_id="gam")])
    p, b = await accept(store)
    b = await store.gateway.approve(b.booking_id, "operator:a")
    b = await store.changes.ask(p, ALPHA, ask(flight_end=b.commitment.flight_end + timedelta(days=1)))
    assert b.changes[-1].state == "waiting"


async def test_the_seller_says_no(store):
    p, b = await accept(store)
    b = await store.changes.ask(p, ALPHA, ask(cancel=True))
    b = store.changes.decline(b.booking_id, b.changes[0].change_id, "operator:a", "too late")
    assert b.state == BookingState.BOOKED and (b.changes[0].state, b.changes[0].note) == (
        "declined",
        "too late",
    )


async def test_the_seller_cannot_make_the_buyer_pay_more(store):
    _, b = await accept(store)
    with pytest.raises(Invalid, match="buyer has to ask"):
        await store.changes.make(
            b.booking_id, "operator:a", ask(lines={"disp": {"units": line(b).units + 1000}})
        )
    assert store.book.booking(b.booking_id).changes == []


async def test_a_makegood_adds_units_at_no_charge(store):
    _, b = await accept(store)
    total, units, charged = b.total, line(b).units, await used(store)
    b = await store.changes.make(b.booking_id, "operator:a", ask(lines={"disp": {"extra_units": 50_000}}))
    bl = line(b)
    assert (bl.units, bl.bonus_units, b.total) == (units + 50_000, 50_000, total)
    assert await used(store) == charged
    sent = gam_line(store)  # the same money over more units, so GAM bills what the buyer owes
    owed = sent["unitsBought"] * sent["costPerUnit"]["amount"] / 1000
    assert sent["unitsBought"] == bl.units and owed == pytest.approx(bl.amount, rel=1e-4)


async def test_a_cancelled_order_owes_what_it_delivered(store, clock):
    p, b = await accept(store)
    source = store.book.source(b.template_id, "disp")
    first, last = b.commitment.flight_start, b.commitment.flight_end
    half = first + (last - first) / 2
    clock.set(f"{half}T12:00:00+00:00")
    b = await store.changes.ask(p, ALPHA, ask(cancel=True, reason="budget cut"))
    b = await store.changes.approve(b.booking_id, b.changes[0].change_id, "operator:a")
    bl = line(b)
    assert b.state == BookingState.CANCELLED and 0 < bl.units == bl.delivered_units
    assert 0 < b.total < b.changes[0].before.total
    assert await used(store) == pytest.approx(b.total, abs=0.01)
    assert store.gateway.remaining(b.template_id, source) == 5_000_000 - bl.units
    assert store.book.proposal(p.proposal_id).stage == Stage.CANCELLED
    assert [o["status"] for o in sandbox_gam(store, "gam").orders.values()] == ["ARCHIVED"]
    assert opportunity(store)["StageName"] == "Closed Lost"
    with pytest.raises(Conflict):
        await store.changes.ask(p, ALPHA, ask(cancel=True, idempotency_key="again-again"))


async def test_a_system_that_refuses_a_change_can_be_tried_again(store, monkeypatch):
    _, b = await accept(store)

    async def down(self, request):
        raise AdapterError("GAM is down")

    fewer = line(b).units - 1000
    with monkeypatch.context() as m:
        m.setattr(GamAdapter, "change", down)
        b = await store.changes.make(b.booking_id, "operator:a", ask(lines={"disp": {"units": fewer}}))
        b = await store.changes.approve(b.booking_id, b.changes[0].change_id, "buyer:alpha")
    [c] = b.changes
    assert c.unfinished and [s.state for s in c.systems] == ["failed", "done"]
    assert c.systems[0].error == "Harbor GAM: GAM is down"
    with pytest.raises(Conflict):
        await store.changes.make(b.booking_id, "operator:a", ask(cancel=True))
    b = await store.changes.retry(b.booking_id, c.change_id)
    assert not b.changes[0].unfinished and gam_line(store)["unitsBought"] == fewer


async def test_a_system_that_takes_no_changes_is_left_to_a_person(store):
    store.connections.save(conn("tv", "TV order", "linear_tv", []))
    store.connections.save(conn("pm", "PubMatic", "pubmatic", []))
    store.connections.save(conn("ttd", "Trade Desk file", "dsp_deals", [], config={"dsp": "ttd"}))
    p, b = await accept(store)
    assert b.state == BookingState.BOOKED and not b.unrecorded(), b.steps
    step = {s.step_id: s for s in b.steps}
    assert step["tv"].external_references == []  # nothing linear on it
    [ref] = [r for r in step["ttd"].external_references]
    b = await store.changes.make(b.booking_id, "operator:a", ask(lines={"disp": {"extra_units": 1000}}))
    states = {s.name: s.state for s in b.changes[0].systems}
    assert states["Trade Desk file"] == "by_hand" and states["TV order"] == "done"
    b = store.changes.done_by_hand(b.booking_id, b.changes[0].change_id, "operator:a")
    assert {s.state for s in b.changes[0].systems} == {"done"}

    app = create_app(store)
    key = store.identity.mint_key("operator", "ana")
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE, headers={"authorization": f"Bearer {key}"}
    )
    r = await client.get(f"/admin/v1/bookings/{b.booking_id}/files/{ref['id']}")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    body = r.json()
    assert body["dsp"] == "The Trade Desk" and body["status"] == "active"
    assert {d["DealId"] for d in body["deals"]} == {bl.deal_id for bl in b.lines}
    assert body["deals"][0]["DealType"] == "ProgrammaticGuaranteed"
    assert (await client.get(f"/admin/v1/bookings/{b.booking_id}/files/file_other")).status_code == 404


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({}, "changes nothing"),
        ({"lines": {"nope": {"units": 5}}}, "not on this order"),
        ({"lines": {"disp": {"agreed_rate": 1.0}}}, "lowest rate"),
        ({"lines": {"disp": {"units": 1}}}, "minimum"),
        ({"flight_end": "2026-01-01"}, "past"),
        ({"flight_end": "2031-01-01"}, "can run from"),
        ({"cancel": True, "flight_end": "2026-12-30"}, "not both"),
    ],
)
async def test_a_change_must_fit_the_order(store, change, said):
    p, _ = await accept(store)
    with pytest.raises(Invalid) as err:
        await store.changes.ask(p, ALPHA, ask(**change))
    text = " ".join([err.value.message, *err.value.details.get("problems", [])])
    assert said in text


async def test_a_change_needs_room_and_credit(store):
    p, b = await accept(store)
    with pytest.raises((Conflict, Invalid)):
        await store.changes.ask(p, ALPHA, ask(lines={"disp": {"units": 50_000_000}}))
    account = await store.accounts.account(store.identity.buyer("alpha"))
    store.accounts.set("alpha", account.model_copy(update={"credit_limit": account.credit_used + 1}))
    with pytest.raises(Forbidden):
        await store.changes.ask(p, ALPHA, ask(lines={"disp": {"units": line(b).units + 100_000}}))
    assert store.book.booking(b.booking_id).changes == []


async def test_an_approval_runs_out_of_time(store, clock):
    store.workflow.save(
        [
            Step(step_id="sales", kind="approval", name="Sales", hours=24),
            Step(step_id="gam", kind="system", connection_id="gam"),
        ]
    )
    p, b = await accept(store)
    assert b.approval().due - clock() == timedelta(hours=24)
    clock.at += timedelta(hours=23)
    assert await store.gateway.expire() == 0
    clock.at += timedelta(hours=1)
    with pytest.raises(Conflict, match="ran out"):
        await store.gateway.approve(b.booking_id, "operator:a", "sales")
    b = store.book.booking(b.booking_id)
    assert (b.state, b.error) == (BookingState.REJECTED, "Sales did not answer within 24 hours")
    assert store.book.proposal(p.proposal_id).stage == Stage.WITHDRAWN


async def test_the_second_approval_gets_its_own_time(store, clock):
    store.workflow.save(
        [
            Step(step_id="sales", kind="approval", name="Sales"),
            Step(step_id="legal", kind="approval", name="Legal", hours=2),
            Step(step_id="gam", kind="system", connection_id="gam"),
        ]
    )
    _, b = await accept(store)
    clock.at += timedelta(days=3)
    b = await store.gateway.approve(b.booking_id, "operator:a", "sales")
    assert b.approval().step_id == "legal" and b.approval().due == clock() + timedelta(hours=2)


async def test_the_apis(store):
    p, b = await accept(store)
    app = create_app(store)

    def client(auth=None, **headers):
        transport = httpx.ASGITransport(app=app)
        return httpx.AsyncClient(transport=transport, base_url=BASE, auth=auth, headers=headers)

    buyer = client(Passported(store))
    seller = client(authorization=f"Bearer {store.identity.mint_key('operator', 'ana')}")
    r = await buyer.post(f"/op/v1/proposals/{p.proposal_id}/changes", json={"cancel": True, "reason": "cut"})
    assert r.status_code == 200, r.text
    [c] = r.json()["changes"]
    assert (c["state"], c["asked_by"], c["cancel"]) == ("waiting", "buyer", True) and "systems" not in c
    other = client(Passported(store, "beta"))
    r = await other.post(f"/op/v1/proposals/{p.proposal_id}/changes", json={"cancel": True})
    assert r.status_code == 404
    assert (await seller.get("/admin/v1/overview")).json()["pending_approvals"] == 1
    path = f"/admin/v1/bookings/{b.booking_id}/changes"
    r = await seller.post(f"{path}/{c['change_id']}", json={"answer": "approve"})
    assert r.json()["state"] == "cancelled" and r.json()["total"] == 0
    status = (await buyer.get(f"/op/v1/proposals/{p.proposal_id}/status")).json()
    assert status["booking"]["state"] == "cancelled"
    assert await used(store) == 0


def rendered(store, pid, version=None):
    book = store.book
    return store.distribution.render(book.proposal_version(pid, version) if version else book.proposal(pid))


def digest_of(body) -> str:
    """What either side works out from the document alone (spec §4.1.5)."""
    return record_digest(body, [li["line_item_id"] for li in body["line_items"] if li.get("commitment")])


def entries(p, version):
    return [(a.role, a.record_digest) for a in p.assent if a.version == version]


async def test_an_approved_change_is_the_next_version(store):
    p, b = await accept(store)
    pid, first, was = p.proposal_id, b.record_digest, rendered(store, p.proposal_id)
    units = line(b).units
    b = await store.changes.ask(p, ALPHA, ask(lines={"disp": {"units": units + 100_000}}, reason="more"))
    p = store.book.proposal(pid)
    assert p.version == 1 and p.status == "agreed" and p.negotiation_history[-1].action == "requested"

    b = await store.changes.approve(b.booking_id, b.changes[0].change_id, "operator:a")
    p, now = store.book.proposal(pid), rendered(store, pid)
    assert (p.version, p.status, b.changes[0].version) == (2, "agreed", 2)
    h = p.negotiation_history[-1]
    assert (h.version, h.actor, h.action) == (2, "seller", "granted")
    assert [(x.line_item_id, x.pointer) for x in h.paths] == [("disp", "/commitment")]
    assert b.record_digest != first and digest_of(now) == b.record_digest
    assert entries(p, 1) == [("commitment", first), ("acceptance", first)]
    assert entries(p, 2) == [("commitment", b.record_digest), ("acceptance", b.record_digest)]

    old = rendered(store, pid, 1)  # the first agreement, word for word
    assert digest_of(old) == first and old["version"] == 1
    committed = {li["line_item_id"]: li.get("commitment") for li in was["line_items"]}
    assert {li["line_item_id"]: li.get("commitment") for li in old["line_items"]} == committed


async def test_each_change_keeps_the_versions_before_it(store):
    p, b = await accept(store)
    digests, end = [b.record_digest], b.commitment.flight_end
    for days in (1, 2, 3):
        b = await store.changes.ask(p, ALPHA, ask(flight_end=end + timedelta(days=days)))
        digests.append(b.record_digest)
    assert store.book.proposal(p.proposal_id).version == 4 and len(set(digests)) == 4
    assert [digest_of(rendered(store, p.proposal_id, v)) for v in (1, 2, 3, 4)] == digests


async def test_a_sellers_change_waits_for_the_buyer(store):
    p, b = await accept(store)
    units, total, charged = line(b).units, b.total, await used(store)
    fewer = ask(lines={"disp": {"units": units - 1000}}, reason="less room")
    b = await store.changes.make(b.booking_id, "operator:a", fewer)
    [c] = b.changes
    p = store.book.proposal(p.proposal_id)
    assert c.state == "waiting" and p.version == 1 and gam_line(store)["unitsBought"] == units
    assert (b.total, await used(store)) == (total, charged)
    h = p.negotiation_history[-1]
    assert (h.actor, h.action, h.message) == ("seller", "requested", "less room")
    assert store.changes.allowed(b)[0] == {
        "action": "answer_change",
        "mode": "instant",
        "change_id": c.change_id,
    }
    with pytest.raises(Forbidden, match="buyer has to answer"):
        await store.changes.approve(b.booking_id, c.change_id, "operator:a")
    with pytest.raises(Conflict):  # one change at a time
        await store.changes.ask(p, ALPHA, ask(cancel=True))

    b = await store.changes.approve(b.booking_id, c.change_id, "buyer:alpha")
    p = store.book.proposal(p.proposal_id)
    assert p.version == 2 and gam_line(store)["unitsBought"] == units - 1000
    assert b.total < total and await used(store) == pytest.approx(b.total, abs=0.01)
    assert entries(p, 2) == [("commitment", b.record_digest), ("acceptance", b.record_digest)]
    assert (p.negotiation_history[-1].actor, p.negotiation_history[-1].action) == ("buyer", "granted")


async def test_the_buyer_says_no_or_the_seller_takes_it_back(store):
    p, b = await accept(store)
    end = b.commitment.flight_end
    for who, action, side in (
        ("buyer:alpha", "declined", "buyer"),
        ("operator:a", "withdrawn", "seller"),
    ):
        b = await store.changes.make(
            b.booking_id, "operator:a", ask(flight_end=end - timedelta(days=1), reason=who)
        )
        b = store.changes.decline(b.booking_id, b.changes[-1].change_id, who, "no")
        h = store.book.proposal(p.proposal_id).negotiation_history[-1]
        assert (b.changes[-1].state, h.action, h.actor) == ("declined", action, side)
    assert b.commitment.flight_end == end and store.book.proposal(p.proposal_id).version == 1


async def test_a_seller_cannot_cancel_without_the_buyer(store):
    _, b = await accept(store)
    b = await store.changes.make(b.booking_id, "operator:a", ask(cancel=True))
    assert b.state == BookingState.BOOKED and b.changes[0].state == "waiting"
    b = await store.changes.approve(b.booking_id, b.changes[0].change_id, "buyer:alpha")
    assert b.state == BookingState.CANCELLED


async def test_free_units_with_anything_else_wait(store):
    _, b = await accept(store)
    both = ask(lines={"disp": {"extra_units": 1000}}, flight_end=b.commitment.flight_end - timedelta(days=1))
    b = await store.changes.make(b.booking_id, "operator:a", both)
    assert b.changes[0].state == "waiting"


async def test_the_buyer_cannot_approve_its_own_change(store):
    p, b = await accept(store)
    b = await store.changes.ask(p, ALPHA, ask(cancel=True))
    with pytest.raises(Forbidden, match="seller has to answer"):
        await store.changes.approve(b.booking_id, b.changes[0].change_id, "buyer:alpha")


async def test_the_buyer_answers_over_the_api(store):
    p, b = await accept(store)
    app = create_app(store)

    def client(auth=None, **headers):
        transport = httpx.ASGITransport(app=app)
        return httpx.AsyncClient(transport=transport, base_url=BASE, auth=auth, headers=headers)

    seller = client(authorization=f"Bearer {store.identity.mint_key('operator', 'ana')}")
    buyer, other = client(Passported(store)), client(Passported(store, "beta"))
    r = await seller.post(f"/admin/v1/bookings/{b.booking_id}/changes", json={"cancel": True})
    [c] = r.json()["changes"]
    assert c["state"] == "waiting"
    assert (await seller.get("/admin/v1/overview")).json()["pending_approvals"] == 0  # not the seller's
    path = f"/op/v1/proposals/{p.proposal_id}/changes/{c['change_id']}"
    r = await seller.post(
        f"/admin/v1/bookings/{b.booking_id}/changes/{c['change_id']}", json={"answer": "approve"}
    )
    assert r.status_code == 403
    assert (await other.post(path, json={"answer": "approve"})).status_code == 404
    r = await buyer.post(path, json={"answer": "approve"})
    assert r.status_code == 200 and r.json()["state"] == "cancelled"
    [seen] = r.json()["changes"]
    assert (seen["asked_by"], seen["decided_by"]) == ("seller", "buyer")


async def test_free_units_have_only_the_sellers_assent(store):
    p, b = await accept(store)
    agreed = b.record_digest
    b = await store.changes.make(b.booking_id, "operator:a", ask(lines={"disp": {"extra_units": 50_000}}))
    p = store.book.proposal(p.proposal_id)
    assert p.version == 2 and [role for role, _ in entries(p, 2)] == ["acceptance"]
    assert b.record_digest == agreed and entries(p, 2)[0][1] == digest_of(rendered(store, p.proposal_id))
    b = await store.changes.ask(p, ALPHA, ask(flight_end=b.commitment.flight_end + timedelta(days=1)))
    p = store.book.proposal(p.proposal_id)  # the buyer's next change agrees to the whole of version 3
    assert p.version == 3 and {role for role, _ in entries(p, 3)} == {"commitment", "acceptance"}


async def test_a_change_turned_down_or_a_cancellation_makes_no_version(store):
    p, b = await accept(store)
    b = await store.changes.ask(p, ALPHA, ask(lines={"disp": {"units": line(b).units + 100_000}}))
    store.changes.decline(b.booking_id, b.changes[0].change_id, "operator:a", "sold out")
    p = store.book.proposal(p.proposal_id)
    assert p.version == 1 and [h.action for h in p.negotiation_history[-2:]] == ["requested", "declined"]
    b = await store.changes.ask(p, ALPHA, ask(cancel=True))
    b = await store.changes.approve(b.booking_id, b.changes[-1].change_id, "operator:a")
    p = store.book.proposal(p.proposal_id)
    assert (p.version, b.changes[-1].version, len(p.assent)) == (1, None, 2)


async def test_sending_a_change_again_makes_no_second_version(store, monkeypatch):
    p, b = await accept(store)

    async def down(self, request):
        raise AdapterError("GAM is down")

    with monkeypatch.context() as m:
        m.setattr(GamAdapter, "change", down)
        b = await store.changes.make(b.booking_id, "operator:a", ask(lines={"disp": {"extra_units": 1000}}))
    await store.changes.retry(b.booking_id, b.changes[0].change_id)
    assert store.book.proposal(p.proposal_id).version == 2


async def test_the_buyer_reads_the_new_version_and_the_old_one(store):
    p, b = await accept(store)
    await store.changes.ask(p, ALPHA, ask(flight_end=b.commitment.flight_end + timedelta(days=1)))
    transport = httpx.ASGITransport(app=create_app(store))
    async with httpx.AsyncClient(transport=transport, base_url=BASE, auth=Passported(store)) as c:
        path = f"/op/v1/proposals/{p.proposal_id}"
        now, old = (await c.get(path)).json(), (await c.get(path, params={"version": 1})).json()
        status = (await c.get(f"{path}/status")).json()
    assert (now["version"], old["version"], status["version"]) == (2, 1, 2)
    assert status["booking"]["changes"][0]["version"] == 2
    ends = [li["flight"]["value"]["end"] for li in (now["line_items"][0], old["line_items"][0])]
    assert ends[0] > ends[1]


def test_a_change_that_is_not_there(store):
    with pytest.raises(NotFound):
        store.changes.decline("bkg_nope", "chg_nope", "operator:a")


# --- the agreed terms for cancelling (spec §5.5.7) ---------------------------------------------


def policy(notice="P14D", share=1.0, fees=None):
    option = {"id": "c", "notice_duration": notice, "max_share": share, "notice_reference": "flight"}
    return {"available": [{**option, "fees": fees or []}], "included": ["c"]}


STEPS = [
    {"before_reference": "P30D", "calculation": "none"},
    {"before_reference": "P7D", "calculation": "commitment", "share": 0.5},
]


async def order(store, clock, terms, days):
    """Display alone, $20,000 from December 1, with these terms; the clock is `days` before that."""
    line = template_input().line_items[0].model_dump(mode="json")
    t = await store.book.shelve(
        template_input(line_items=[{**line, "cancellation_policy": terms}]), "operator:a"
    )
    [p] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:a")
    b = await store.gateway.accept(p, ALPHA, commit("terms-0001", 20_000, ("disp",)))
    clock.set((datetime(2026, 12, 1, 9, tzinfo=UTC) - timedelta(days=days)).isoformat())
    return store.book.proposal(p.proposal_id), b


@pytest.mark.parametrize(
    "terms, days, within, fee, why",
    [
        (policy(), 14, True, 0, None),
        (policy(), 13, False, 0, "it needs 14 days' notice before the first day, and there are 13"),
        (policy(share=0), 40, False, 0, "it can't be cancelled"),
        (policy(share=0.5), 40, False, 0, "at most 50% can be cancelled"),
        (None, 40, False, 0, "no right to cancel"),
        (policy("P30D", fees=STEPS), 30, True, 0, None),
        (policy("P30D", fees=STEPS), 10, True, 10_000, None),  # late, for the fee agreed
        (policy("P30D", fees=STEPS), 6, False, 0, "needs 30 days"),
        (policy("P7D", fees=[{"calculation": "cancelled", "share": 0.25}]), 10, True, 5_000, None),
        (policy("P7D", fees=[{"calculation": "fixed", "amount": 50_000}]), 10, True, 20_000, None),
    ],
)
async def test_cancelling_follows_the_agreed_terms(store, clock, terms, days, within, fee, why):
    p, b = await order(store, clock, terms, days)
    [offered] = [a for a in store.changes.allowed(b) if a["action"] == "cancel"]
    assert (offered["within_terms"], offered["fee"]) == (within, fee)
    b = await store.changes.ask(p, ALPHA, ask(cancel=True))
    said = b.changes[0].cancellation
    assert (said.within_terms, said.fee) == (within, fee) and b.changes[0].after.total == fee
    assert (why in said.why) if why else said.why is None
    clock.set("2026-11-30T20:00:00+00:00")  # answered late: the notice still counts from when it was given
    b = await store.changes.approve(b.booking_id, b.changes[0].change_id, "operator:a")
    assert b.total == fee == await used(store) and b.changes[0].cancellation.within_terms == within
    after = store.book.proposal(p.proposal_id)
    assert (after.stage, after.status) == (Stage.CANCELLED, "agreed")
    assert store.distribution.render(after)["line_items"][0]["status"] == "agreed"


async def test_an_order_that_has_started_is_past_its_notice(store, clock):
    p, b = await order(store, clock, policy(fees=[{"calculation": "none"}]), 0)
    b = await store.changes.ask(p, ALPHA, ask(cancel=True))
    said = b.changes[0].cancellation
    assert not said.within_terms and said.why.endswith("before the first day, and that has come")


async def test_a_seller_that_cancels_is_owed_no_fee(store, clock):
    _, b = await order(store, clock, policy("P30D", fees=STEPS), 10)
    b = await store.changes.make(b.booking_id, "operator:a", ask(cancel=True))
    b = await store.changes.approve(b.booking_id, b.changes[0].change_id, "buyer:alpha")
    assert b.total == 0 and b.changes[0].cancellation is None
