"""Which proposals a buyer sees and a marketplace lists, chosen in Partners, and whether a buyer can ask
for one of its own."""

from __future__ import annotations

import pytest
from conftest import buyer, template_input
from fastapi.testclient import TestClient

from proposal_store.api import create_app
from proposal_store.errors import AdapterError, Forbidden, Invalid
from proposal_store.models import Advertiser, Audience, Stage

OP = "operator:test"


@pytest.fixture
async def shelf(store):
    return [
        (await store.book.shelve(template_input(name=n), OP)).template_id for n in ("One", "Two", "Three")
    ]


def sees(store, who=None):
    """The names a buyer sees and can still act on."""
    found = store.distribution.visible_to(who or buyer())
    return sorted(p.name for p in found if p.stage == Stage.OPEN)


def change(store, **update):
    store.identity.save_buyer(store.identity.buyer("alpha").model_copy(update=update))


async def test_a_buyer_sees_only_what_was_picked(store, shelf):
    one, two, _ = shelf
    assert sees(store) == []
    r = await store.distribution.set_sees("alpha", "picked", OP, send=[one, two])
    assert (r["sent"], r["problems"]) == (2, []) and sees(store) == ["One", "Two"]
    [p, _] = store.distribution.visible_to(buyer())
    assert p.advertiser == "volt", "a copy names the buyer's only client, so it can be agreed"

    r = await store.distribution.set_sees("alpha", "picked", OP, send=[two], take_back=[one])
    assert (r["sent"], r["taken_back"]) == (0, 1), "one it already has isn't sent twice"
    assert sees(store) == ["Two"]
    assert sees(store, buyer("beta")) == []


async def test_what_a_buyer_is_working_on_is_not_taken_back(store, shelf):
    await store.distribution.set_sees("alpha", "picked", OP, send=shelf[:1])
    [p] = store.distribution.visible_to(buyer())
    store.book.save(p.model_copy(update={"stage": Stage.NEGOTIATING}))
    r = await store.distribution.set_sees("alpha", "picked", OP, take_back=shelf[:1])
    assert r["taken_back"] == 0 and r["problems"][0]["name"] == "One"
    assert store.book.proposal(p.proposal_id).stage == Stage.NEGOTIATING


async def test_a_buyer_that_sees_everything_gets_new_ones_once(store, shelf):
    r = await store.distribution.set_sees("alpha", "all", OP)
    assert r["sent"] == 3 and store.identity.buyer("alpha").sees == "all"
    new = await store.book.shelve(template_input(name="New"), OP)
    await store.distribution.offer_new(new, OP)
    assert sees(store) == ["New", "One", "Three", "Two"] and sees(store, buyer("beta")) == []

    [p] = store.book.proposals(
        audience=Audience(kind="buyer", id="alpha"), template_id=new.template_id, stage=Stage.OPEN
    )
    await store.distribution.withdraw(p.proposal_id, OP)
    await store.distribution.offer_new(new, OP)
    assert "New" not in sees(store), "one taken back stays back"


async def test_a_blocked_buyer_is_sent_nothing_new(store, shelf):
    await store.distribution.set_sees("alpha", "all", OP)
    change(store, status="suspended")
    await store.distribution.offer_new(await store.book.shelve(template_input(name="New"), OP), OP)
    assert "New" not in sees(store)


async def test_a_buyer_with_two_clients_is_picked_for_by_client(store, shelf):
    alpha = store.identity.buyer("alpha")
    north = Advertiser(domain="north.example", legal_name="North Bank")
    change(
        store,
        advertisers=["volt", "north"],
        advertiser_parties={**alpha.advertiser_parties, "north": north},
    )
    with pytest.raises(Invalid, match="which client"):
        await store.distribution.set_sees("alpha", "picked", OP, send=shelf[:1])
    await store.distribution.set_sees("alpha", "picked", OP, send=shelf[:1], advertiser="north")
    assert [p.advertiser for p in store.distribution.visible_to(buyer())] == ["north"]
    r = await store.distribution.set_sees("alpha", "all", OP)
    assert r["sent"] == 5, "three for each client, less the one it has"


async def test_a_proposal_that_cannot_go_is_named_and_the_rest_go(store, shelf):
    store.book.retire(shelf[0], OP)
    r = await store.distribution.set_sees("alpha", "picked", OP, send=shelf[:2])
    assert r["sent"] == 1 and [p["name"] for p in r["problems"]] == ["One"]


async def test_a_buyer_can_be_stopped_from_asking(store):
    change(store, can_ask=False)
    with pytest.raises(Forbidden) as e:
        await store.distribution.submit_request(buyer(), "Video in March", {})
    assert e.value.details["reason"] == "requests_off" and not store.distribution.requests()
    change(store, can_ask=True)
    assert (await store.distribution.submit_request(buyer(), "Video in March", {})).status == "open"


async def test_over_the_api(store, shelf):
    key = store.identity.mint_key("operator", "test")
    http = TestClient(create_app(store), headers={"authorization": f"Bearer {key}"})
    url = "/admin/v1/buyers/alpha"
    change(store, status="pending")
    assert http.put(f"{url}/sees", json={"send": shelf}).status_code == 409, "allow it first"
    assert http.post(f"{url}/approve").status_code == 200
    assert sees(store) == [], "allowing a buyer sends it nothing by itself"
    assert http.put(f"{url}/sees", json={"sees": "all"}).json()["sent"] == 3

    body = store.identity.buyer("alpha").model_dump(mode="json")
    assert http.put(url, json={**body, "sees": "picked", "can_ask": False}).status_code == 200
    saved = store.identity.buyer("alpha")
    assert (saved.sees, saved.can_ask) == ("all", False), "sees has a route of its own"

    template = http.get(f"/admin/v1/templates/{shelf[0]}").json()
    new = {k: template[k] for k in ("description", "offer_window", "sold_as")}
    lines = [li["library_id"] for li in template["line_items"]]
    r = http.post("/admin/v1/templates", json={**new, "name": "New", "line_items": lines})
    assert r.status_code == 201, r.text
    assert "New" in sees(store)


# --- marketplaces: what each one lists --------------------------------------------------


def listed(store):
    found = store.book.proposals(audience=Audience(kind="route", id="ssp"), stage=Stage.OPEN)
    return sorted(p.name for p in found)


async def test_a_marketplace_lists_only_what_was_picked(store, shelf):
    one, two, _ = shelf
    r = await store.distribution.set_lists("ssp", OP, send=[one, two])
    assert (r["sent"], r["problems"]) == (2, []) and listed(store) == ["One", "Two"]
    r = await store.distribution.set_lists("ssp", OP, send=[two], take_back=[one])
    assert (r["sent"], r["taken_back"]) == (0, 1) and listed(store) == ["Two"]
    assert sees(store) == [], "listing on a marketplace shows a partner nothing"


async def test_a_changed_listing_is_listed_again_as_it_is_now(store, shelf):
    await store.distribution.set_lists("ssp", OP, send=shelf[:1])
    [old] = store.book.proposals(audience=Audience(kind="route", id="ssp"))
    route = store.distribution.route("ssp")
    store.distribution.save_route(route.model_copy(update={"discount": 5}))
    r = await store.distribution.set_lists("ssp", OP, send=shelf[:1], take_back=shelf[:1])
    assert (r["sent"], r["taken_back"], r["problems"]) == (1, 1, [])
    [new] = store.book.proposals(audience=Audience(kind="route", id="ssp"), stage=Stage.OPEN)
    assert new.proposal_id != old.proposal_id


async def test_a_marketplace_that_fails_is_said_plainly(store, shelf, monkeypatch):
    async def down(*_):
        raise AdapterError("no answer")

    adapter = store.distribution.demand["deals_api"]
    with monkeypatch.context() as m:
        m.setattr(adapter, "publish", down)
        r = await store.distribution.set_lists("ssp", OP, send=shelf[:1])
    assert r["sent"] == 0 and "no answer" in r["problems"][0]["why"]
    assert listed(store) == [], "one that never got there isn't shown as listed"

    await store.distribution.set_lists("ssp", OP, send=shelf[:1])
    with monkeypatch.context() as m:
        m.setattr(adapter, "withdraw", down)
        r = await store.distribution.set_lists("ssp", OP, send=shelf[:1], take_back=shelf[:1])
    assert r["sent"] == 0 and "may still show it" in r["problems"][0]["why"], "never listed twice"


async def test_lists_over_the_api(store, shelf):
    key = store.identity.mint_key("operator", "test")
    http = TestClient(create_app(store), headers={"authorization": f"Bearer {key}"})
    assert http.put("/admin/v1/routes/ssp/lists", json={"send": shelf[:1]}).json()["sent"] == 1
    assert listed(store) == ["One"]
    assert http.put("/admin/v1/routes/nope/lists", json={}).status_code == 404
