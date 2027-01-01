"""The seller's workflow: approvals and systems in order, walked once per order."""

from __future__ import annotations

import json

import httpx
import pytest
from conftest import add_parties, make_store, template_input
from test_api_e2e import BASE
from test_connections import accept, commit, conn, sandbox_gam

from proposal_store.adapters import (
    BookLine,
    BookRequest,
    LiveSalesforceTransport,
    SalesforceAdapter,
    SandboxSalesforceTransport,
)
from proposal_store.api import create_app
from proposal_store.core.workflow import Step
from proposal_store.errors import AdapterError, Conflict, Invalid
from proposal_store.models import Audience, BookingState, Principal


@pytest.fixture
def store(clock, gam, deals):
    s = make_store(clock, gam, deals)
    add_parties(s)
    s.connections.save(conn("crm", "Salesforce", "salesforce", []))
    s.connections.save(conn("gam", "Harbor GAM", "gam", [], default=True))
    return s


def approval(step_id: str, over: float | None = None) -> Step:
    return Step(step_id=step_id, kind="approval", name=step_id.title(), over=over)


def system(connection_id: str) -> Step:
    return Step(step_id=connection_id, kind="system", connection_id=connection_id)


def opportunities(store) -> list[dict]:
    return list(SandboxSalesforceTransport(store.storage, "crm").records["Opportunity"].values())


async def test_an_order_goes_through_each_step_in_order(store):
    store.workflow.save([system("crm"), approval("sales"), approval("finance", 50_000), system("gam")])
    _, b = await accept(store)
    assert b.state == BookingState.PENDING_APPROVAL
    assert [(s.step_id, s.state) for s in b.steps] == [
        ("crm", "done"),
        ("sales", "waiting"),
        ("finance", "waiting"),
        ("gam", "waiting"),
    ]
    [deal] = opportunities(store)
    assert deal["StageName"] == "Negotiation/Review"

    b = await store.gateway.approve(b.booking_id, "operator:a", "sales")
    assert b.state == BookingState.PENDING_APPROVAL and b.approval().step_id == "finance"
    assert sandbox_gam(store, "gam").orders == {}
    with pytest.raises(Conflict):  # the second click of a double click
        await store.gateway.approve(b.booking_id, "operator:a", "sales")

    b = await store.gateway.approve(b.booking_id, "operator:b", "finance")
    assert b.state == BookingState.BOOKED and b.booked_in == "Harbor GAM"
    assert len(sandbox_gam(store, "gam").orders) == 1
    assert opportunities(store)[0]["StageName"] == "Closed Won"


async def test_an_approval_from_an_amount_up_is_skipped_below_it(store):
    store.workflow.save([approval("finance", 1_000_000), system("gam")])
    _, b = await accept(store)
    assert b.state == BookingState.BOOKED
    assert [s.step_id for s in b.steps] == ["gam", "crm"]


async def test_a_rejected_order_is_closed_as_lost(store):
    store.workflow.save([system("crm"), approval("sales"), system("gam")])
    _, b = await accept(store)
    await store.gateway.reject(b.booking_id, "operator:a", "no")
    assert opportunities(store)[0]["StageName"] == "Closed Lost"
    assert sandbox_gam(store, "gam").orders == {}


async def test_a_change_does_not_touch_an_order_already_under_way(store):
    store.workflow.save([approval("sales"), system("gam")])
    _, b = await accept(store)
    store.workflow.save([approval("legal"), approval("sales"), system("gam")])
    b = await store.gateway.approve(b.booking_id, "operator:a", "sales")
    assert b.state == BookingState.BOOKED


@pytest.mark.parametrize("record_first", [True, False])
async def test_a_record_that_fails_can_be_sent_again(store, monkeypatch, record_first):
    order = [system("crm"), system("gam")]
    store.workflow.save(order if record_first else order[::-1])

    async def down(self, request):
        raise AdapterError("Salesforce is down")

    with monkeypatch.context() as m:
        m.setattr(SalesforceAdapter, "record", down)
        _, b = await accept(store)
    # before the lines are placed it stops the order; after, the order stands without its record
    assert b.state == (BookingState.FAILED if record_first else BookingState.BOOKED)
    b = await store.gateway.retry(b.booking_id, "operator:a")
    assert b.state == BookingState.BOOKED and not b.unrecorded()
    assert len(sandbox_gam(store, "gam").orders) == 1
    assert [o["StageName"] for o in opportunities(store)] == ["Closed Won"]


def test_an_approval_cannot_follow_the_system_that_books(store):
    with pytest.raises(Invalid):
        store.workflow.save([system("gam"), approval("sales")])


async def test_the_api_reads_and_saves_the_steps(store):
    app = create_app(store)
    key = store.identity.mint_key("operator", "test")
    headers = {"authorization": f"Bearer {key}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE, headers=headers) as c:
        seen = (await c.get("/admin/v1/workflow")).json()
        assert {s["label"] for s in seen["steps"] if s["kind"] == "system"} == {"Salesforce", "Harbor GAM"}
        body = {"steps": [{"step_id": "s", "kind": "approval", "name": "Sales"}]}
        saved = (await c.put("/admin/v1/workflow", json=body)).json()
        assert saved["steps"][0]["label"] == "Sales" and len(saved["steps"]) == 3


async def test_live_salesforce_finds_its_own_order_again():
    records: dict[str, dict] = {}

    def org(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "t"})
        assert request.headers["authorization"] == "Bearer t"
        if request.url.path.endswith("/query"):
            q = request.url.params["q"]
            hit = [r for r in records.values() if "LIKE" in q and r["Name"][-17:] in q]
            return httpx.Response(200, json={"records": hit})
        if request.method == "PATCH":
            records[request.url.path.split("/")[-1]].update(json.loads(request.content))
            return httpx.Response(204)
        kind = request.url.path.split("/")[-1]
        rid = f"{kind}-{len(records)}"
        records[rid] = {"Id": rid, "AccountId": None, **json.loads(request.content)}
        return httpx.Response(201, json={"id": rid})

    live = LiveSalesforceTransport("harbor.my.salesforce.com", "id", "secret", httpx.MockTransport(org))
    line = BookLine(
        line_item_id="l", name="L", channel="display", deal_id="D", mechanism="direct_io",
        cost_method="CPM", agreed_rate=10, currency="USD", units=1000, amount=10, inventory_refs=[],
    )  # fmt: skip
    request = BookRequest(
        idempotency_key="k", correlation_id="c", proposal_id="p", buyer_id="b", buyer_name="O'Hara",
        flight_start="2026-12-01", flight_end="2026-12-31", total=10, lines=[line],
    )  # fmt: skip
    adapter = SalesforceAdapter(live)
    first, again = await adapter.record(request), await adapter.record(request)
    assert first[0] == again[0] and len(records) == 2
    await adapter.close("k", booked=True)
    assert records[first[0]["id"]]["StageName"] == "Closed Won"
    for bad in (
        "https://evil.example",
        "http://harbor.my.salesforce.com",
        "harbor.my.salesforce.com.evil.io",
    ):
        with pytest.raises(AdapterError):
            LiveSalesforceTransport(bad, "id", "secret")


def salesforce(store) -> SandboxSalesforceTransport:
    return SandboxSalesforceTransport(store.storage, "crm")


async def test_a_direct_order_goes_on_the_clients_own_account(store):
    own = await salesforce(store).create(
        "Account", {"Name": "Volt (NYC team)", "Website": "www.Volt.example"}
    )
    await accept(store)
    [o] = opportunities(store)
    assert list(salesforce(store).records["Account"]) == [own] and o["AccountId"] == own
    assert o["LeadSource"] == "Direct"
    assert "Sold through: Direct" in o["Description"]
    assert "Client: Volt Motors, Inc. (volt.example)" in o["Description"]


async def test_a_new_client_gets_an_account_with_its_name_and_domain(store):
    await accept(store)
    [account] = salesforce(store).records["Account"].values()
    assert (account["Name"], account["Website"]) == ("Volt Motors, Inc.", "https://volt.example")


async def test_an_order_through_a_marketplace_names_the_marketplace(store):
    t = await store.book.shelve(template_input(), "operator:test")
    [p] = await store.distribution.issue(t.template_id, [Audience(kind="route", id="ssp")], "operator:test")
    await store.gateway.accept(p, Principal(kind="route", id="ssp"), commit("routed-crm-0001"))
    [o] = opportunities(store)
    [account] = salesforce(store).records["Account"].values()
    assert o["LeadSource"] == account["Name"] == "SSP · Deals API"
    assert "Buyer: not named by the marketplace" in o["Description"]


def crm_request(**kw) -> BookRequest:
    base = dict(
        idempotency_key="k", correlation_id="c", proposal_id="p", buyer_id="b", buyer_name="Agency",
        client_name="Volt", client_domain="volt.example", flight_start="2026-12-01",
        flight_end="2026-12-31", total=10, lines=[],
    )  # fmt: skip
    return BookRequest(**{**base, **kw})


async def live_org(accounts, request, picklist=()):
    """What a live record of `request` creates in an org with these accounts."""
    made: list[dict] = []

    def org(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "t"})
        if req.url.path.endswith("/query"):
            q = req.url.params["q"]
            rows = accounts if "Website LIKE" in q else []
            return httpx.Response(200, json={"records": rows})
        body = json.loads(req.content)
        if picklist and body.get("LeadSource", picklist[0]) not in picklist:
            error = {"message": "Lead Source: bad value for restricted picklist field: Direct"}
            return httpx.Response(400, json=[error])
        made.append(body)
        return httpx.Response(201, json={"id": f"new-{len(made)}"})

    live = LiveSalesforceTransport("harbor.my.salesforce.com", "id", "secret", httpx.MockTransport(org))
    await SalesforceAdapter(live).record(request)
    return made


async def test_live_salesforce_matches_the_whole_domain():
    near = {"Id": "wrong", "Website": "https://myvolt.example"}
    right = {"Id": "right", "Website": "http://www.volt.example/about"}
    [o] = await live_org([near, right], crm_request())
    assert o["AccountId"] == "right"
    account, o = await live_org([near], crm_request())
    assert account["Website"] == "https://volt.example" and o["AccountId"] == "new-1"


async def test_an_org_with_its_own_lead_sources_still_records_the_order():
    _, o = await live_org([], crm_request(), picklist=("Web",))
    assert "LeadSource" not in o and "Sold through: Direct" in o["Description"]
