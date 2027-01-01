"""Index Exchange: deals for programmatic lines, sent after the order is approved and booked."""

from __future__ import annotations

import json

import httpx
import pytest
from conftest import add_parties, make_store
from test_connections import accept, conn, sandbox_gam
from test_workflow import approval, system

from proposal_store.adapters import (
    BookLine,
    BookRequest,
    IndexExchangeAdapter,
    LiveIndexExchangeTransport,
    SandboxIndexExchangeTransport,
)
from proposal_store.adapters.registry import discover
from proposal_store.errors import AdapterError, Invalid
from proposal_store.models import BookingState, Seat


def line(lid: str, mechanism: str, **kw) -> BookLine:
    base = {"cost_method": "CPM", "agreed_rate": 12.5, "currency": "USD", "units": 1000, "amount": 12.5}
    return BookLine(
        line_item_id=lid,
        name=lid,
        channel="display",
        deal_id=f"OP-{lid}",
        mechanism=mechanism,
        **{**base, **kw},
    )


def request(*lines: BookLine, seats=("s1",)) -> BookRequest:
    return BookRequest(
        idempotency_key="k",
        correlation_id="c",
        proposal_id="p",
        buyer_id="b",
        buyer_name="Alpha",
        buyer_seats=list(seats),
        flight_start="2026-12-01",
        flight_end="2026-12-31",
        lines=list(lines),
    )


class FakeIndex:
    def __init__(self) -> None:
        self.deals: list[dict] = []
        self.dsps = [7]
        self.lose_answer = False

    def __call__(self, r: httpx.Request) -> httpx.Response:
        assert r.url.host == "app.indexexchange.com"
        if r.headers["authorization"] != "Bearer good":
            return httpx.Response(401)
        if r.url.path == "/api/deals/v1/dsps/-/seats":
            seats = [{"dspID": d, "status": "A"} for d in self.dsps] + [{"dspID": 99, "status": "D"}]
            return httpx.Response(200, json={"seats": seats})
        assert r.url.path == "/api/deals/v3/deals"
        if r.method == "GET":
            want = r.url.params.get("search", "")
            return httpx.Response(200, json={"deals": [d for d in self.deals if want in d["externalDealID"]]})
        self.deals.append({**json.loads(r.content), "internalDealID": 100 + len(self.deals)})
        if self.lose_answer:
            self.lose_answer = False
            raise httpx.ReadTimeout("lost")
        return httpx.Response(200, json=self.deals[-1])


def adapter(fake: FakeIndex, token="good", dsp_id=None) -> IndexExchangeAdapter:
    return IndexExchangeAdapter(LiveIndexExchangeTransport(token, httpx.MockTransport(fake)), 42, dsp_id)


async def test_each_programmatic_line_becomes_one_deal():
    fake = FakeIndex()
    ix = adapter(fake)
    req = request(
        line("pg", "programmatic_guaranteed"), line("pmp", "private_auction"), line("io", "direct_io")
    )
    fake.lose_answer = True  # Index made the deal, but its answer never arrived
    with pytest.raises(AdapterError):
        await ix.record(req)
    refs = await ix.record(req)
    assert [d["externalDealID"] for d in fake.deals] == ["OP-pg", "OP-pmp"]
    assert [r["id"] for r in refs] == ["100", "101"]
    pg, pmp = fake.deals
    assert (pg["auctionType"], pg["floor"], pg["account"]) == ("fixed", 12.5, {"accountID": 42})
    assert pg["directConfigurations"] == {
        "dspID": 7,
        "programmaticGuaranteed": True,
        "seatIDs": ["s1"],
        "impressionGoal": 1000,
    }
    assert pmp["auctionType"] == "first"


async def test_it_refuses_what_index_cannot_take():
    fake = FakeIndex()
    pg = line("pg", "programmatic_guaranteed")
    with pytest.raises(AdapterError, match="no DSP seat"):
        await adapter(fake).record(request(pg, seats=()))
    with pytest.raises(AdapterError, match="CPM in USD"):
        await adapter(fake).record(request(pg, line("eur", "preferred_deal", currency="EUR")))
    with pytest.raises(AdapterError, match="token"):
        await adapter(fake, token="old").record(request(pg))
    fake.dsps = [7, 8]
    with pytest.raises(AdapterError, match="on more than one DSP"):
        await adapter(fake).record(request(pg))
    assert fake.deals == []
    await adapter(fake, dsp_id=8).record(request(pg))
    assert fake.deals[0]["directConfigurations"]["dspID"] == 8
    with pytest.raises(AdapterError, match="DSP 5 on Index Exchange does not have seat s1"):
        await adapter(fake, dsp_id=5).record(request(line("two", "programmatic_guaranteed")))


async def test_a_deal_is_sent_only_after_approval_and_booking(clock, gam, deals):
    store = make_store(clock, gam, deals)
    add_parties(store)
    alpha = store.identity.buyer("alpha")
    seat = Seat(platform="dsp.example", seat_id="s1")
    store.identity.save_buyer(alpha.model_copy(update={"seats": [seat]}))
    store.connections.save(conn("index", "Index Exchange", "index_exchange", []))
    store.connections.save(conn("gam", "GAM", "gam", [], default=True))
    with pytest.raises(Invalid):
        store.workflow.save([system("index"), approval("sales"), system("gam")])
    store.workflow.save([approval("sales"), system("index"), system("gam")])
    assert [s.step_id for s in store.workflow.steps()] == ["sales", "gam", "index"]
    _, b = await accept(store)
    sent = SandboxIndexExchangeTransport(store.storage, "index").deals
    assert b.state == BookingState.PENDING_APPROVAL and sent == {}
    b = await store.gateway.approve(b.booking_id, "operator:a")
    assert b.state == BookingState.BOOKED and not b.unrecorded(), b.steps
    assert len(sandbox_gam(store, "gam").orders) == 1


def test_an_installed_package_can_offer_an_adapter(monkeypatch):
    from dataclasses import replace

    from proposal_store.adapters import registry

    ours = discover()["salesforce"]

    class Entry:
        name = "acme"

        def __init__(self, adapter):
            self.load = lambda: adapter

    monkeypatch.setattr(registry, "entry_points", lambda group: [Entry(replace(ours, key="acme"))])
    assert "acme" in discover()
    monkeypatch.setattr(registry, "entry_points", lambda group: [Entry(ours)])
    with pytest.raises(ValueError, match="already an adapter"):
        discover()


async def test_a_change_carries_the_deals_etag_and_a_cancelled_order_pauses_it():
    deal = {"externalDealID": "OP-a", "internalDealID": 100, "directConfigurations": {"dspID": 7}}
    seen = []

    def index(r: httpx.Request) -> httpx.Response:
        if r.method == "PATCH":
            assert r.headers["if-match"] == "v1" and r.url.path.endswith("/deals/100")
            seen.append(json.loads(r.content))
            deal.update(seen[-1])
            return httpx.Response(200, json=deal)
        if r.url.path.endswith("/deals"):
            return httpx.Response(200, json={"deals": [deal]})
        return httpx.Response(200, json=deal, headers={"etag": "v1"})

    ix = adapter(index)
    await ix.change(request(line("a", "programmatic_guaranteed", units=2000)))
    assert seen[0]["directConfigurations"] == {"dspID": 7, "impressionGoal": 2000}
    assert seen[0]["floor"] == 12.5
    await ix.cancel(request(line("a", "programmatic_guaranteed")))
    await ix.cancel(request(line("a", "programmatic_guaranteed")))
    assert seen[1:] == [{"status": "paused"}]


async def test_a_deal_check_reads_the_deal():
    fake = FakeIndex()
    one, two = line("one", "preferred_deal"), line("two", "preferred_deal")
    await adapter(fake).record(request(one))
    fake.deals[0] |= {"status": "auto-paused"}
    found = await adapter(fake).check_deals(request(one, two))
    assert [(d.line_item_id, d.state) for d in found] == [("one", "paused"), ("two", "missing")]
    assert found[0].problems == ["Index Exchange paused it because it was not used"]
