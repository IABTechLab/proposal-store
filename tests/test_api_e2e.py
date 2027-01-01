"""The real app over HTTP: SQLite on disk, an operator key minted by the CLI, and a
buyer's agent. Only the GAM network and the SSP are in-memory stand-ins."""

from __future__ import annotations

import io
from contextlib import redirect_stdout

import httpx
import pytest
from buyer import Buyer, Passported, Refused
from conftest import SEED, Clock, add_parties, make_store, template_input

from proposal_store import ProposalStore, Settings
from proposal_store.adapters import Account, GamAdapter
from proposal_store.api import create_app
from proposal_store.cli import main as cli
from proposal_store.seed import load_seed

BASE = "http://store.test"


def mint_operator_key(db: str) -> str:
    out = io.StringIO()
    with redirect_stdout(out):
        assert cli(["create-operator-key", "--db", db]) == 0
    return out.getvalue().strip()


@pytest.fixture
def env(tmp_path, clock: Clock, gam, deals):
    db = str(tmp_path / "store.db")
    store = make_store(clock, gam, deals, db=db)
    add_parties(store)
    operator_key = mint_operator_key(db)
    app = create_app(store)
    transport = httpx.ASGITransport(app=app)
    admin = httpx.AsyncClient(
        transport=transport, base_url=BASE, headers={"authorization": f"Bearer {operator_key}"}
    )
    return store, admin, transport


async def test_full_flow_through_http(env, gam):
    store, admin, transport = env

    # Publisher shelves a template and issues it to Agency Alpha and to the SSP route.
    r = await admin.post("/admin/v1/templates", json=template_input().model_dump(mode="json"))
    assert r.status_code == 201, r.text
    template_id = r.json()["template_id"]
    r = await admin.post(
        f"/admin/v1/templates/{template_id}/issue",
        json={
            "audiences": [
                {"kind": "buyer", "id": "alpha", "advertiser": "volt"},
                {"kind": "route", "id": "ssp"},
            ]
        },
    )
    assert r.status_code == 201, r.text
    assert len(r.json()["proposals"]) == 2

    # The buyer's agent finds it.
    pc = Buyer(transport, BASE, Passported(store))
    [offer] = await pc.proposals(["display"])
    assert offer["seller"]["legal_name"] == "Harbor Street Media"
    assert [li["channel"] for li in offer["line_items"]] == ["display", "video"]

    full = await pc.proposal(offer["proposal_id"])
    assert "template_id" not in full and "min_rate" not in str(full)

    # Counter below the floor; the rule answers at the floor.
    countered = await pc.counter(offer["proposal_id"], asks=[{"line_item_id": "disp", "gross_rate": 12.0}])
    disp = next(li for li in countered["line_items"] if li["line_item_id"] == "disp")
    assert disp["pricing"][0]["agreed_rate"] == 16.0 and countered["version"] == 2

    # Accept; a retry with the same key returns the same booking and books nothing new.
    booking = await pc.accept(offer["proposal_id"], 40_000)
    retry = await pc.accept(offer["proposal_id"], 40_000)
    assert booking["state"] == "booked" and retry["booking_id"] == booking["booking_id"]
    assert len(gam.orders) == 1
    status = await pc.status(offer["proposal_id"])
    assert status["status"] == "agreed"
    assert all(line["deal_id"].startswith("OP-") for line in status["booking"]["lines"])

    # The publisher's view agrees, and the audit trail explains it.
    r = await admin.get(f"/admin/v1/proposals/{offer['proposal_id']}")
    detail = r.json()
    assert detail["stage"] == "booked" and detail["audience_name"] == "Agency Alpha"
    assert [e["kind"] for e in detail["events"]][:5] == [
        "proposal.issued",
        "proposal.countered",
        "proposal.revised",
        "proposal.accepted",
        "booking.booked",
    ]
    overview = (await admin.get("/admin/v1/overview")).json()
    assert overview["booked_count"] == 1 and overview["booked_value"] == 40_000


async def test_approval_queue_over_http(env):
    store, admin, transport = env
    template_id = (
        await admin.post("/admin/v1/templates", json=template_input().model_dump(mode="json"))
    ).json()["template_id"]
    await admin.post(
        f"/admin/v1/templates/{template_id}/issue",
        json={"audiences": [{"kind": "buyer", "id": "alpha", "advertiser": "volt"}]},
    )
    pc = Buyer(transport, BASE, Passported(store))
    [offer] = await pc.proposals()

    booking = await pc.accept(offer["proposal_id"], 150_000)
    assert booking["state"] == "pending_approval" and booking["lines"][0]["deal_id"] is None

    pending = (await admin.get("/admin/v1/bookings", params={"state": "pending_approval"})).json()["bookings"]
    assert [b["booking_id"] for b in pending] == [booking["booking_id"]]
    r = await admin.post(f"/admin/v1/bookings/{booking['booking_id']}/approve")
    assert r.json()["state"] == "booked"


async def test_auth_boundaries(env):
    store, admin, transport = env
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as anon:
        assert (await anon.get("/op/v1/proposals")).status_code == 401
        assert (await anon.get("/admin/v1/overview")).status_code == 401
        assert (await anon.get("/health")).json() == {"ok": True}
        assert (await anon.get("/")).status_code == 200  # the console page itself is public; its data is not

        assert (await anon.get("/admin/v1/overview", auth=Passported(store))).status_code == 403
        r = await admin.post("/admin/v1/keys", json={"kind": "buyer", "subject": "alpha"})
        assert r.status_code == 422, "nobody can make a buyer a key"
        r = await admin.post("/admin/v1/keys", json={"kind": "route", "subject": "ssp"})
        key = r.json()["api_key"]
        route_headers = {"authorization": f"Bearer {key}"}
        assert (await anon.get("/op/v1/proposals", headers=route_headers)).status_code == 200
        assert (await anon.get("/admin/v1/overview", headers=route_headers)).status_code == 403
        assert (
            await anon.get("/op/v1/proposals", headers={"authorization": admin.headers["authorization"]})
        ).status_code == 403
        assert (
            await anon.get("/op/v1/proposals", headers={"op-acting-for": "not-mine"}, auth=Passported(store))
        ).status_code == 403

        prefix = key[:12]
        assert (await admin.post(f"/admin/v1/keys/{prefix}/revoke")).status_code == 200
        assert (await anon.get("/op/v1/proposals", headers=route_headers)).status_code == 401


async def test_someone_elses_proposal_is_a_404(env):
    store, admin, transport = env
    template_id = (
        await admin.post("/admin/v1/templates", json=template_input().model_dump(mode="json"))
    ).json()["template_id"]
    issued = (
        await admin.post(
            f"/admin/v1/templates/{template_id}/issue", json={"audiences": [{"kind": "buyer", "id": "beta"}]}
        )
    ).json()
    beta_id = issued["proposals"][0]["proposal_id"]
    pc = Buyer(transport, BASE, Passported(store))
    assert await pc.proposals() == []
    with pytest.raises(Refused) as exc:
        await pc.accept(beta_id, 10_000)
    assert exc.value.status == 404


async def test_onboarding_and_custom_request(env):
    store, admin, transport = env
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as anon:
        r = await anon.post(
            "/op/v1/access-requests",
            json={"name": "Cobalt Media", "domain": "cobalt.example", "advertisers": ["kite"]},
        )
        assert r.status_code == 202
    buyer_id = r.json()["buyer_id"]
    approved = await admin.post(f"/admin/v1/buyers/{buyer_id}/approve", json={"discount": 5})
    assert approved.json().keys() == {"buyer"}, "a buyer is let in without a key"
    store.accounts.set(buyer_id, Account(msa_signed=True))

    kite = {"kite": {"domain": "kite.example", "legal_name": "Kite, Inc."}}
    saved = {**store.identity.buyer(buyer_id).model_dump(mode="json"), "advertiser_parties": kite}
    assert (await admin.put(f"/admin/v1/buyers/{buyer_id}", json=saved)).status_code == 200

    pc = Buyer(transport, BASE, Passported(store, buyer_id))
    req = await pc.call(
        "POST",
        "/requests",
        {"message": "Video for a kite launch in March", "context": {"category": "toys"}},
    )
    assert req["status"] == "open"

    template_id = (
        await admin.post("/admin/v1/templates", json=template_input().model_dump(mode="json"))
    ).json()["template_id"]
    r = await admin.post(
        f"/admin/v1/requests/{req['request_id']}/answer",
        json={"template_id": template_id, "line_item_ids": ["vid"], "rates": {"vid": 36}},
    )
    assert r.status_code == 201, r.text
    [offer] = await pc.proposals()
    assert offer["line_items"][0]["pricing"][0]["agreed_rate"] == 36.0


async def test_an_access_request_gives_a_domain(env):
    """issued_to names a buyer by its domain, so a buyer without one could never be issued anything."""
    store, _, transport = env
    before = len(store.identity.buyers())
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as anon:
        for body in ({"name": "Nameless"}, {"name": "Nameless", "domain": "  "}):
            r = await anon.post("/op/v1/access-requests", json=body)
            assert r.status_code == 422 and "domain" in r.text
        assert len(store.identity.buyers()) == before
        r = await anon.post("/op/v1/access-requests", json={"name": "Named", "domain": " named.example "})
    assert store.identity.buyer(r.json()["buyer_id"]).domain == "named.example"


async def test_validation_errors_are_clear(env):
    store, admin, _ = env
    bad = template_input().model_dump(mode="json")
    bad["offer_window"]["end"] = bad["offer_window"]["start"]
    r = await admin.post("/admin/v1/templates", json=bad)
    assert r.status_code == 422


async def test_seed_file_loads_through_the_core(tmp_path, gam, deals):
    settings = Settings(db_path=str(tmp_path / "seed.db"))  # default approval threshold, as in production
    store = ProposalStore.create(
        settings, execution=GamAdapter(gam), demand={"deals_api": deals}, clock=Clock()
    )
    ids = await load_seed(store, SEED)
    assert set(ids) == {"markets", "audio", "screens"}
    stages = sorted(p.stage.value for p in store.book.proposals())
    assert stages.count("booked") == 1 and stages.count("approval") == 1 and stages.count("declined") == 1
    assert len(store.distribution.requests()) == 1


async def test_holds_counters_and_line_withdrawal_over_http(env):
    store, admin, transport = env
    body = template_input().model_dump(mode="json")
    body["line_items"][0].update(
        hold_terms={"available": True, "duration": "P7D"},
        guarantee={
            "delivery_type": "guaranteed",
            "metrics": [{"metric": "viewable_rate", "level": 0.7, "direction": "at_least"}],
        },
        requestable_limits={"committed_metrics": {"viewable_rate": {"best": 0.75}}},
    )
    template_id = (await admin.post("/admin/v1/templates", json=body)).json()["template_id"]
    await admin.post(
        f"/admin/v1/templates/{template_id}/issue",
        json={"audiences": [{"kind": "buyer", "id": "alpha", "advertiser": "volt"}]},
    )
    pc = Buyer(transport, BASE, Passported(store))
    [offer] = await pc.proposals()

    countered = await pc.counter(
        offer["proposal_id"], metrics=[{"line_item_id": "disp", "metric": "viewable_rate", "value": 0.8}]
    )
    assert countered["line_items"][0]["guarantee"]["metrics"][0]["level"] == 0.75
    assert "requestable_limits" not in str(countered)

    hold = await pc.call(
        "POST", f"/proposals/{offer['proposal_id']}/hold", {"amount": 40_000, "line_item_ids": ["disp"]}
    )
    assert hold["state"] == "held" and hold["lines"] == {"disp": 2_000_000}
    status = await pc.status(offer["proposal_id"])
    assert status["holds"][0]["state"] == "held"
    full = await pc.proposal(offer["proposal_id"])
    assert full["line_items"][0]["hold"]["status"] == "held"
    released = await pc.call("POST", f"/proposals/{offer['proposal_id']}/hold/release", {})
    assert released["released"][0]["state"] == "released"

    r = await admin.post(f"/admin/v1/proposals/{offer['proposal_id']}/lines/vid/withdraw")
    assert r.status_code == 200 and r.json()["line_status"] == {"disp": "published", "vid": "withdrawn"}
    holds = (await admin.get("/admin/v1/holds", params={"proposal_id": offer["proposal_id"]})).json()["holds"]
    assert [h["state"] for h in holds] == ["released"]


async def test_catalog_and_supplied_creative_over_http(env, gam):
    store, admin, transport = env
    investors = {"id": "hs:investors", "name": "Investors", "provenance": "first_party"}
    r = await admin.post(
        "/admin/v1/catalog/collections",
        json={
            "collection": "audiences",
            "entries": [investors, {"id": "hs:cfo", "name": "Finance leaders", "provenance": "modeled"}],
            "pricing": {"hs:cfo": {"delta_cpm": 6.5}},
        },
    )
    assert r.status_code == 201 and (r.json()["catalog"], r.json()["version"]) == ("harbor/audiences", 1)
    added = {"name": "Founders", "provenance": "modeled", "activation": {"route": "ad_server", "ref": "x"}}
    r = await admin.post(
        "/admin/v1/catalog",
        json={
            "collection": "audiences",
            "entry_id": "hs:founders",
            "value": added,
            "price": {"delta_cpm": 4},
        },
    )
    assert (r.json()["version"], r.json()["count"], r.json()["versions"]) == (2, 3, [1, 2])
    found = await admin.get("/admin/v1/catalog/harbor/audiences", params={"q": "leaders"})
    assert [e["id"] for e in found.json()["entries"]] == ["hs:cfo"]

    body = template_input().model_dump(mode="json")
    body["line_items"][0].update(
        audiences={
            "available_from": {"catalog": "harbor/audiences", "version": 2},
            "included": ["hs:investors"],
        },
        activation_route={"available": ["clean_room"], "included": ["clean_room"]},
        creative_delivery={"method": "tag", "secure_required": True},
    )
    template_id = (await admin.post("/admin/v1/templates", json=body)).json()["template_id"]
    used = (await admin.get("/admin/v1/catalog")).json()["collections"][0]["used_by"]
    assert [(u["line_item_id"], u["field"], u["version"]) for u in used] == [("disp", "audiences", 2)]
    await admin.post(
        f"/admin/v1/templates/{template_id}/issue",
        json={"audiences": [{"kind": "buyer", "id": "alpha", "advertiser": "volt"}]},
    )
    pc = Buyer(transport, BASE, Passported(store))
    [offer] = await pc.proposals()
    full = await pc.proposal(offer["proposal_id"])
    audiences = full["line_items"][0]["audiences"]
    assert audiences["available_from"] == {"catalog": "harbor/audiences", "version": 2, "count": 3}
    assert audiences["available"] == [{**investors, "source": {"catalog": "harbor/audiences", "version": 2}}]

    async with httpx.AsyncClient(transport=transport, base_url=BASE, auth=Passported(store)) as c:
        r = await c.get(
            f"/op/v1/proposals/{offer['proposal_id']}/catalog", params={"line_item_id": "disp", "q": "found"}
        )
        assert r.json()["entries"] == [{"id": "hs:founders", "name": "Founders", "provenance": "modeled"}]
        assert r.json()["pricing"] == {"hs:founders": {"delta_cpm": 4.0}} and r.json()["count"] == 3

    booking = await pc.accept(offer["proposal_id"], 20_000, line_item_ids=["disp"])
    supplied = await pc.supply(
        offer["proposal_id"],
        "disp",
        assets=[
            {"asset_id": "a1", "format_ref": "display/300x250", "url_or_tag": "https://cdn.example/a1.html"}
        ],
        segments=[{"id": "crm-loyal"}],
    )
    assert (
        supplied["lines"][0]["assets"][0]["approval_status"] == "pending"
        and supplied["lines"][0]["segments"] == 1
    )

    r = await admin.post(
        f"/admin/v1/bookings/{booking['booking_id']}/assets/a1/review", json={"decision": "approve"}
    )
    assert r.status_code == 200 and r.json()["lines"][0]["assets"][0]["trafficked_at"]
    assert len(gam.creatives) == 1
    status = await pc.status(offer["proposal_id"])
    assert status["booking"]["lines"][0]["assets"][0]["approval_status"] == "approved"
    with pytest.raises(Refused) as exc:
        await pc.supply(
            offer["proposal_id"],
            "disp",
            assets=[{"format_ref": "display/300x250", "url_or_tag": "http://cdn.example/x"}],
        )
    assert exc.value.status == 422


async def test_invalid_bodies_get_the_same_problem_document(env):
    store, _, transport = env
    async with httpx.AsyncClient(transport=transport, base_url=BASE, auth=Passported(store)) as client:
        r = await client.post(
            "/op/v1/proposals/whatever/accept",
            json={
                "amount": 10,
                "flight_start": "2026-12-01",
                "flight_end": "2026-12-31",
                "idempotency_key": "k",
            },
        )
    assert r.status_code == 422
    body = r.json()
    assert body["error"] == "invalid" and "detail" not in body
    assert any(p.startswith("idempotency_key:") for p in body["details"]["problems"])
