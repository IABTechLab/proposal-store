"""What demand routes send back."""

from __future__ import annotations

import httpx
import pytest
from buyer import Passported
from conftest import buyer, template_input, to

from proposal_store.adapters import DealsApiAdapter
from proposal_store.api import create_app
from proposal_store.core.lifecycle import replay
from proposal_store.errors import Forbidden, Invalid
from proposal_store.models import Principal

SSP = Principal(kind="route", id="ssp")
COMMIT = {
    "amount": 50_000,
    "flight_start": "2026-12-01",
    "flight_end": "2026-12-31",
    "idempotency_key": "ssp-0001",
}


async def on_route(store):
    t = await store.book.shelve(template_input(), "operator:test")
    [p] = await store.distribution.issue(t.template_id, [to("route", "ssp")], "operator:test")
    assert p.route_ref  # the reference the SSP got back from publish
    return p


async def report(store, *reports, who=SSP):
    return await store.distribution.receive_reports(who, {"reports": list(reports)})


def win_loss(deal_id, start="2026-12-01", end="2026-12-07", **figures):
    return {"type": "win_loss", "deal_id": deal_id, "period_start": start, "period_end": end, **figures}


async def booked_on_route(store):
    p = await on_route(store)
    out = await report(
        store, {"type": "decision", "proposal_ref": p.route_ref, "decision": "accepted", "commitment": COMMIT}
    )
    assert out["results"][0]["ok"], out
    p = store.book.proposal(p.proposal_id)
    return p, store.book.booking(p.booking_id)


class TestDecisions:
    async def test_a_decline_on_the_route_declines_the_proposal(self, store):
        p = await on_route(store)
        out = await report(
            store,
            {"type": "decision", "proposal_ref": p.route_ref, "decision": "declined", "reason": "no budget"},
        )
        assert out["applied"] == 1 and out["results"][0]["stage"] == "declined"
        declined = next(e for e in store.book.events(p.proposal_id) if e.kind == "proposal.declined")
        assert declined.actor == "route:ssp"

    async def test_an_accept_books_through_the_gateway_and_syncs_the_deal(self, store, deals):
        p, booking = await booked_on_route(store)
        assert booking.state == "booked" and all(bl.deal_id for bl in booking.lines)
        assert any(m["path"] == "/deals" for m in deals.outbox)  # deal ids synced back to the SSP
        assert replay(e.kind for e in store.book.events(p.proposal_id)) == p.stage

    async def test_each_report_stands_alone(self, store):
        p = await on_route(store)
        out = await report(
            store,
            {"type": "decision", "proposal_ref": p.route_ref, "decision": "accepted"},  # no commitment
            {"type": "decision", "proposal_ref": "nope", "decision": "declined"},
            {"type": "mystery"},
            {"type": "decision", "proposal_ref": p.proposal_id, "decision": "declined"},
        )
        assert (out["received"], out["applied"]) == (4, 1)
        first, missing, unknown, last = out["results"]
        assert first["error"] == "invalid" and "needs a commitment" in first["message"]
        assert missing["error"] == "not_found"
        assert unknown["error"] == "invalid" and unknown["problems"]
        assert last["ok"] and last["stage"] == "declined"

    async def test_a_route_cannot_touch_proposals_on_other_routes_or_buyers(self, store):
        t = await store.book.shelve(template_input(), "operator:test")
        [mine] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
        out = await report(
            store, {"type": "decision", "proposal_ref": mine.proposal_id, "decision": "declined"}
        )
        assert out["results"][0]["error"] == "not_found"
        assert store.book.proposal(mine.proposal_id).stage == "open"

    async def test_only_routes_send_reports(self, store):
        with pytest.raises(Forbidden):
            await report(store, win_loss("OP-X", bids=1, wins=1), who=buyer())


class TestCreative:
    async def test_creative_from_the_route_goes_through_supply(self, store):
        p, booking = await booked_on_route(store)
        asset = {"format_ref": "display/300x250", "url_or_tag": "https://cdn.example/a.png"}
        out = await report(
            store,
            {
                "type": "creative",
                "proposal_ref": p.route_ref,
                "supply": {"lines": {"disp": {"assets": [asset]}}},
            },
        )
        assert out["results"][0]["ok"], out
        line = next(bl for bl in store.book.booking(booking.booking_id).lines if bl.line_item_id == "disp")
        assert [a.url_or_tag for a in line.assets] == [asset["url_or_tag"]]


class TestWinLoss:
    async def test_figures_are_kept_per_period_and_summed_per_line(self, store):
        p, booking = await booked_on_route(store)
        deal = next(bl.deal_id for bl in booking.lines if bl.line_item_id == "disp")
        week1 = win_loss(
            deal,
            bids=1000,
            wins=300,
            impressions=290_000,
            spend=5_800,
            loss_reasons={"outbid": 500, "below_floor": 200},
        )
        week2 = win_loss(deal, "2026-12-08", "2026-12-14", bids=800, wins=400, loss_reasons={"outbid": 400})
        out = await report(store, week1, week2)
        assert out["applied"] == 2 and out["results"][0]["line_item_id"] == "disp"

        summary = store.book.win_loss(p.proposal_id)["disp"]
        assert (summary["bids"], summary["wins"], summary["periods"]) == (1800, 700, 2)
        assert summary["win_rate"] == round(700 / 1800, 4)
        assert summary["loss_reasons"] == {"outbid": 900, "below_floor": 200}
        assert (summary["from"], summary["to"]) == ("2026-12-01", "2026-12-14")

    async def test_a_resent_period_replaces_rather_than_doubles(self, store):
        p, booking = await booked_on_route(store)
        deal = booking.lines[0].deal_id
        await report(store, win_loss(deal, bids=100, wins=10))
        await report(store, win_loss(deal, bids=120, wins=30))  # the route corrected its figures
        summary = store.book.win_loss(p.proposal_id)[booking.lines[0].line_item_id]
        assert (summary["bids"], summary["wins"], summary["periods"]) == (120, 30, 1)
        assert (
            sum(e.kind == "deal.win_loss" for e in store.book.events(p.proposal_id)) == 2
        )  # both kept in the log

    async def test_a_route_only_reports_on_deals_it_carries(self, store):
        await booked_on_route(store)
        t = await store.book.shelve(template_input(), "operator:test")
        [direct] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
        from test_store import commit

        b = await store.gateway.accept(direct, buyer(acting_for="volt"), commit("alpha-direct-1"))
        out = await report(
            store, win_loss(b.lines[0].deal_id, bids=5, wins=1), win_loss("OP-NOPE", bids=5, wins=1)
        )
        assert [r["error"] for r in out["results"]] == ["not_found", "not_found"]

    async def test_figures_must_add_up(self, store):
        _, booking = await booked_on_route(store)
        deal = booking.lines[0].deal_id
        out = await report(
            store,
            win_loss(deal, bids=10, wins=11),
            win_loss(deal, "2026-12-09", "2026-12-01", bids=1, wins=0),
            win_loss(deal, bids=-1, wins=0),
        )
        assert [r["error"] for r in out["results"]] == ["invalid"] * 3
        assert "wins cannot exceed bids" in out["results"][0]["problems"][0]


class SspFormat(DealsApiAdapter):
    """An SSP that calls back in its own shape: the adapter translates it."""

    name = "deals_api"

    async def receive(self, route, payload):
        if "reports" in payload:
            return await super().receive(route, payload)
        return [
            {"type": "win_loss", "deal_id": row["dealid"], "period_start": row["day"],
             "period_end": row["day"], "bids": row["bids"], "wins": row["won"],
             "loss_reasons": row.get("lost_by", {})}
            for row in payload["deal_stats"]
        ]  # fmt: skip


async def test_an_adapter_reads_its_routes_own_format(clock, gam):
    from conftest import add_parties, make_store

    store = make_store(clock, gam, SspFormat())
    add_parties(store)
    p, booking = await booked_on_route(store)
    deal = booking.lines[0].deal_id
    out = await store.distribution.receive_reports(
        SSP,
        {
            "deal_stats": [
                {"dealid": deal, "day": "2026-12-02", "bids": 50, "won": 20, "lost_by": {"timeout": 3}}
            ]
        },
    )
    assert out["applied"] == 1
    assert store.book.win_loss(p.proposal_id)[booking.lines[0].line_item_id]["loss_reasons"] == {"timeout": 3}
    with pytest.raises(Invalid, match="could not be read"):
        await store.distribution.receive_reports(SSP, {"deal_stats": [{"day": "2026-12-02"}]})


async def test_route_reports_over_http(clock, gam, deals, tmp_path):
    from conftest import add_parties, make_store
    from test_api_e2e import mint_operator_key

    db = str(tmp_path / "s.db")
    store = make_store(clock, gam, deals, db=db)
    add_parties(store)
    p, booking = await booked_on_route(store)
    transport = httpx.ASGITransport(app=create_app(store))
    op = {"authorization": f"Bearer {mint_operator_key(db)}"}
    async with httpx.AsyncClient(transport=transport, base_url="http://s") as c:
        route_key = (
            await c.post("/admin/v1/keys", json={"kind": "route", "subject": "ssp"}, headers=op)
        ).json()["api_key"]
        body = {"reports": [win_loss(booking.lines[0].deal_id, bids=40, wins=10)]}
        r = await c.post("/op/v1/routes/reports", json=body, headers={"authorization": f"Bearer {route_key}"})
        assert r.status_code == 200 and r.json()["applied"] == 1, r.text
        r = await c.post("/op/v1/routes/reports", json=body, auth=Passported(store))
        assert r.status_code == 403
        r = await c.post(
            "/op/v1/routes/reports", json={"rows": []}, headers={"authorization": f"Bearer {route_key}"}
        )
        assert r.status_code == 422 and r.json()["error"] == "invalid"
        detail = (await c.get(f"/admin/v1/proposals/{p.proposal_id}", headers=op)).json()
        assert detail["win_loss"][booking.lines[0].line_item_id]["win_rate"] == 0.25
        wire = (
            await c.get(f"/op/v1/proposals/{p.proposal_id}", headers={"authorization": f"Bearer {route_key}"})
        ).json()
        assert "win_loss" not in wire  # seller insight, not on the wire
