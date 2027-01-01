"""A buyer that finds a proposal on a marketplace and shows its Buyer Passport to the store: it gets its own
rate there, and the marketplace never sees that rate before there is a deal."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from conftest import template_input
from test_passport import COMMIT, Env

from proposal_store.adapters.deals_api import DealsApiAdapter
from proposal_store.core.hooks import Module
from proposal_store.errors import Conflict, Forbidden
from proposal_store.models import Audience, BuyerKind, Offer, Principal, Route
from proposal_store.passport import PassportChecker
from proposal_store.testing.marketplace import StandInMarketplace
from proposal_store.testing.passport import Agent, Registry

OP = "operator:test"
ROUTE = Principal(kind="route", id="market")


class Market(Env):
    """A store with one proposal on a stand-in marketplace, and Agency Alpha, a partner."""

    async def relist(self, **terms):
        route = Route(route_id="market", name="Market", adapter="deals_api", config=self.config, **terms)
        self.store.distribution.save_route(route)
        r = await self.store.distribution.set_lists("market", OP, send=[self.t], take_back=[self.t])
        assert not r["problems"], r
        [self.listing] = self.market.listings
        return self.market.listings[self.listing]

    async def open(self, proof=None, listing=None):
        return await self.call("GET", f"/op/v1/proposals/{listing or self.listing}", proof or self.proof())


class ByDiscount(Module):
    name = "by_discount"

    def on_price(self, line, ctx):
        rate = {0: 30.0, 40: 12.0}.get(ctx.discount, 20.0)
        first = line.pricing[0].model_copy(update={"gross_rate": rate, "min_rate": None})
        return line.model_copy(update={"pricing": [first, *line.pricing[1:]]})


@pytest.fixture
async def env(store, clock):
    registry = Registry(clock)
    store.passports = PassportChecker(
        store.book.storage, clock, registry.issuer, "https://store.example", registry.transport
    )
    env = Market(store, registry, Agent(clock, "agency-alpha.example"), None, None)
    env.market = StandInMarketplace()
    store.demand["deals_api"] = DealsApiAdapter(httpx.ASGITransport(app=env.market.app))
    env.config = {"base_url": "https://market.example"}
    env.t = (await store.book.shelve(template_input(), OP)).template_id
    store.identity.save_buyer(store.identity.buyer("alpha").model_copy(update={"discount": 40}))

    store.distribution.hooks.modules.append(ByDiscount())
    await env.relist()
    return env


def rate(body):
    return body["line_items"][0]["pricing"][0]["gross_rate"]


def copies(store, who="alpha"):
    return store.book.proposals(audience=Audience(kind="buyer", id=who))


async def test_a_partner_gets_its_own_rate_and_the_marketplace_does_not_see_it(env, store):
    listed = env.market.listings[env.listing]
    assert rate(listed) == 30
    r = await env.open()
    assert r.status_code == 200, r.text
    mine = r.json()
    assert rate(mine) == 12 and mine["proposal_id"] != env.listing
    assert mine["issued_to"]["advertiser"]["domain"] == "volt.example"
    assert "via" not in mine and "listed_as" not in mine
    assert env.market.listings == {env.listing: listed} and "12.0" not in json.dumps(listed)
    assert not env.market.deals


async def test_the_seller_sees_who_opened_a_listing_and_the_price_they_saw(env, store):
    await env.open()
    for where in ({"proposal_id": env.listing}, {"route_id": "market"}):
        [look] = store.distribution.price_looks(**where)
        assert (look["buyer_name"], look["client"]["domain"], look["via"]) == (
            "Agency Alpha",
            "volt.example",
            "market",
        )
        assert look["prices"][0]["pricing"][0]["gross_rate"] == 12


async def test_opening_it_again_gives_the_same_copy(env, store):
    a, b = await asyncio.gather(env.open(), env.open())
    assert a.json()["proposal_id"] == b.json()["proposal_id"] and len(copies(store)) == 1


async def test_the_deal_runs_through_the_marketplace_and_names_the_buyer(env, store):
    mine = (await env.open()).json()["proposal_id"]
    r = await env.call("POST", f"/op/v1/proposals/{mine}/accept", env.proof(), COMMIT)
    assert r.status_code == 201, r.text
    [booking] = store.book.bookings()
    if booking.state == "pending_approval":
        await store.gateway.approve(booking.booking_id, OP)
        booking = store.book.booking(booking.booking_id)
    assert booking.buyer_id == "alpha" and store.book.signed(booking.booking_id)
    [deal] = env.market.deals
    assert deal["price"] == 12 and deal["ext"]["openproposal"]["proposal_id"] == mine
    proposal = store.book.proposal(mine)
    asked = store.gateway.request_for(booking, proposal, store.identity.buyer("alpha"))
    assert (asked.route_name, asked.buyer_domain) == ("Market", "agency-alpha.example")


async def test_a_company_the_seller_does_not_know_waits(env, store):
    env.agent = Agent(env.registry.clock, "cobalt.example")
    r = await env.open(env.proof(client="kite.example"))
    assert (r.status_code, r.json()["details"]["reason"]) == (403, "access_pending")
    [new] = [b for b in store.identity.buyers() if b.status == "pending"]
    assert new.domain == "cobalt.example" and not copies(store, new.buyer_id)
    store.identity.save_buyer(new.model_copy(update={"status": "active", "discount": 5}))
    assert rate((await env.open(env.proof(client="kite.example"))).json()) == 20


async def test_a_blocked_buyer_gets_nothing(env, store):
    store.identity.save_buyer(store.identity.buyer("alpha").model_copy(update={"status": "suspended"}))
    assert (await env.open()).status_code == 403 and not copies(store)


async def test_a_client_that_has_not_confirmed_the_buyer_opens_nothing(env, store):
    r = await env.open(env.proof("agency_declared"))
    assert (r.status_code, r.json()["details"]["reason"]) == (403, "client_not_confirmed") and not copies(
        store
    )


async def test_a_new_confirmed_client_is_put_on_record(env, store):
    r = await env.open(env.proof(client="north.example"))
    assert r.json()["issued_to"]["advertiser"]["domain"] == "north.example"
    assert "north.example" in store.identity.buyer("alpha").advertisers


async def test_only_what_is_listed_now_can_be_opened(env, store):
    old = env.listing
    await env.relist()
    assert (await env.open(listing=old)).status_code == 404
    route = store.distribution.route("market")
    store.distribution.save_route(route.model_copy(update={"active": False}))
    assert (await env.open()).status_code == 404


async def test_one_the_seller_took_back_is_not_opened_again(env, store, clock):
    mine = (await env.open()).json()["proposal_id"]
    clock.at += clock.at.resolution
    await store.distribution.withdraw(mine, OP)
    assert (await env.open()).json()["details"]["reason"] == "taken_back"


async def test_price_on_request(env, store):
    listed = await env.relist(price="on_request")
    assert listed["ext"]["listing"] == {"price": "on_request", "buyers": "passport"}
    assert "gross_rate" not in json.dumps(listed) and "30.0" not in json.dumps(listed)
    seen = store.distribution.get_for(ROUTE, env.listing)
    for summary in (True, False):
        assert "gross_rate" not in json.dumps(store.distribution.render_for(ROUTE, seen, summary))
    with pytest.raises(Forbidden) as no:
        store.distribution.to_deal(ROUTE, env.listing)
    assert no.value.details["reason"] == "passport_required"
    assert rate((await env.open()).json()) == 12


async def test_passport_only_stops_the_marketplace_from_buying(env, store):
    yes = {"type": "decision", "decision": "accepted", "commitment": COMMIT}
    listed = await env.relist(buyers="passport")
    assert rate(listed) == 30, "the price still shows"
    r = await store.distribution.receive_reports(ROUTE, {"reports": [{**yes, "proposal_ref": env.listing}]})
    assert r["applied"] == 0 and not store.book.bookings()
    await env.relist()
    r = await store.distribution.receive_reports(ROUTE, {"reports": [{**yes, "proposal_ref": env.listing}]})
    assert r["applied"] == 1 and store.book.bookings(), r


async def test_a_listing_says_when_the_price_choice_changed_after_it(env, store):
    listing = store.book.proposal(env.listing)
    assert not await store.distribution.changed(listing)
    route = store.distribution.route("market")
    store.distribution.save_route(route.model_copy(update={"price": "on_request"}))
    assert await store.distribution.changed(listing)


# --- one client's price is never another's -----------------------------------------------------


def two_clients(store):
    alpha = store.identity.buyer("alpha")
    kite = {"domain": "kite.example", "legal_name": "Kite, Inc."}
    parties = {**{k: v.model_dump() for k, v in alpha.advertiser_parties.items()}, "kite": kite}
    body = {**alpha.model_dump(), "advertisers": ["volt", "kite"], "advertiser_parties": parties}
    store.identity.save_buyer(type(alpha).model_validate(body))


def disp(**more):
    return Offer(lines=[{"line_item_id": "disp", "rate": 11.5}], **more)


async def test_no_price_for_a_client_that_is_not_on_record(env, store):
    two_clients(store)
    d, declared = store.distribution, env.proof("agency_declared", "newco.example")
    req = (await env.call("POST", "/op/v1/requests", declared, {"message": "NewCo launch"})).json()
    for named in (None, "volt"):
        with pytest.raises(Conflict):
            await d.send(req["request_id"], disp(advertiser=named), OP)
    assert not copies(store)
    # The client confirms the buyer, which puts it on record; now the price can name it.
    url = f"/op/v1/requests/{req['request_id']}/reply"
    r = await env.call("POST", url, env.proof(client="newco.example"), {"message": "Confirmed now"})
    assert r.status_code == 200, r.text
    p = await d.send(req["request_id"], disp(), OP)
    assert p.issued_to["advertiser"]["domain"] == "newco.example"
    mine = f"/op/v1/proposals/{p.proposal_id}"
    assert (await env.call("GET", mine, env.proof(client="kite.example"))).status_code == 404
    accept = await env.call("POST", f"{mine}/accept", env.proof(client="newco.example"), COMMIT)
    assert accept.status_code == 201, accept.text


async def test_a_conversation_belongs_to_the_client_the_seller_names(env, store):
    two_clients(store)
    asked = env.proof("company_verified", None)
    req = (await env.call("POST", "/op/v1/requests", asked, {"message": "Brief"})).json()
    await store.distribution.send(req["request_id"], disp(advertiser="volt", note="For Volt"), OP)
    url = f"/op/v1/requests/{req['request_id']}"
    kite, volt = env.proof(client="kite.example"), env.proof(client="volt.example")
    assert (await env.call("GET", url, kite)).status_code == 404
    kite = env.proof(client="kite.example")
    assert (await env.call("POST", f"{url}/reply", kite, {"message": "Hi"})).status_code == 404
    assert (await env.call("GET", url, volt)).json()["messages"][-1]["text"] == "For Volt"


@pytest.mark.parametrize("by_seller", [True, False])
async def test_a_copy_sent_before_the_client_was_on_record_is_replaced(env, store, by_seller):
    d, alpha = store.distribution, store.identity.buyer("alpha")
    nobody = {"advertisers": [], "advertiser_parties": {}}
    store.identity.save_buyer(alpha.model_copy(update=nobody))
    await d.set_sees("alpha", "picked", OP, send=[env.t])
    [old] = copies(store)
    if by_seller:
        store.identity.save_buyer(alpha)
        assert (await d.set_sees("alpha", "picked", OP, send=[env.t]))["sent"] == 1
    mine = (await env.open()).json()
    assert mine["proposal_id"] != old.proposal_id
    assert mine["issued_to"]["advertiser"]["domain"] == "volt.example"
    assert store.book.proposal(old.proposal_id).stage == "withdrawn" and len(copies(store)) == 2
    r = await env.call("POST", f"/op/v1/proposals/{mine['proposal_id']}/accept", env.proof(), COMMIT)
    assert r.status_code == 201, r.text


async def test_a_brand_buying_for_itself_keeps_the_copy_it_has(env, store):
    alpha = store.identity.buyer("alpha")
    store.identity.save_buyer(
        alpha.model_copy(update={"kind": BuyerKind.ADVERTISER, "advertisers": [], "advertiser_parties": {}})
    )
    await store.distribution.set_sees("alpha", "picked", OP, send=[env.t])
    [own] = copies(store)
    r = await env.open(env.proof("own_brand", "agency-alpha.example"))
    assert r.json()["proposal_id"] == own.proposal_id and len(copies(store)) == 1
