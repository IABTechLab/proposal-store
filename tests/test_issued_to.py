"""1.0 draft, §4.1: `type` is gone. `issued_to` is the buyer as a Party or the route's nodes, and
`issued_from`, the template a proposal came from, is sent only when the publisher turns it on."""

from __future__ import annotations

import json

import pytest
from conftest import buyer, make_store, template_input, to, unnamed
from pydantic import ValidationError

from proposal_store.config import Settings
from proposal_store.errors import Conflict, Invalid
from proposal_store.models import (
    Advertiser,
    BuyerKind,
    Commitment,
    IssueTo,
    Offer,
    Principal,
    Proposal,
    RouteNode,
    Seat,
    TaxonomyRef,
)


async def issue(store, *audiences):
    t = await store.book.shelve(template_input(), "operator:test")
    return t, await store.distribution.issue(t.template_id, list(audiences), "operator:test")


async def test_a_buyer_copy_names_the_buyer_as_a_party(store):
    """§4.1.4: issued_to.buyer is a Party {domain, legal_name}, plus seats if the seller has them."""
    alpha = store.identity.buyer("alpha")
    store.identity.save_buyer(
        alpha.model_copy(
            update={"domain": "agency-alpha.example", "seats": [Seat(platform="dsp.example", seat_id="s-42")]}
        )
    )
    _, [p] = await issue(store, unnamed())
    expected = {
        "buyer": {
            "domain": "agency-alpha.example",
            "legal_name": "Agency Alpha",
            "seats": [{"platform": "dsp.example", "seat_id": "s-42"}],
        }
    }
    assert store.distribution.render(p)["issued_to"] == expected
    assert store.distribution.render(p, summary=True)["issued_to"] == expected


VOLT = Advertiser(
    domain="volt.example",
    legal_name="Volt Motors, Inc.",
    categories=[TaxonomyRef(taxonomy="iab-ad-product", version="2.0", id="1551")],
)
FOR_VOLT = IssueTo(kind="buyer", id="alpha", advertiser="volt")


def edit(store, buyer_id="alpha", **changes):
    store.identity.save_buyer(store.identity.buyer(buyer_id).model_copy(update=changes))


def commit(key: str) -> Commitment:
    return Commitment(
        amount=30_000,
        flight_start="2026-12-01",
        flight_end="2026-12-31",
        idempotency_key=key,
        line_item_ids=["disp"],
    )


def wire(store, p):
    return store.distribution.render(store.book.proposal(p.proposal_id))["issued_to"]


async def test_nothing_is_issued_to_a_buyer_without_a_domain(store):
    edit(store, "beta", domain=None)
    with pytest.raises(Invalid, match="has no domain on record"):
        await issue(store, to("buyer", "beta"))
    assert store.book.proposals() == []


async def test_editing_a_buyer_or_route_leaves_issued_proposals_alone(store):
    """§4.1: issued_to is immutable. Before and after agreement, whatever the records say later."""
    route = store.distribution.route("ssp")
    store.distribution.save_route(
        route.model_copy(update={"nodes": [RouteNode(domain="ssp.example", role="reseller")]})
    )
    t, [p, r] = await issue(store, to("buyer", "alpha"), to("route", "ssp"))
    before, routed = wire(store, p), wire(store, r)
    await store.gateway.accept(p, buyer(), commit("fixed-0001"))
    edit(store, name="Agency Alpha Renamed", domain="renamed.example")
    store.distribution.save_route(route.model_copy(update={"nodes": []}))
    assert (wire(store, p), wire(store, r)) == (before, routed)
    [new] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
    assert wire(store, new)["buyer"] == {"domain": "renamed.example", "legal_name": "Agency Alpha Renamed"}


async def test_older_proposals_are_fixed_when_the_store_opens(clock, gam, deals, tmp_path, store):
    s = make_store(clock, gam, deals, db=str(tmp_path / "s.db"))
    for b in store.identity.buyers():
        s.identity.save_buyer(b)
    _, [p] = await issue(s, to("buyer", "alpha"))
    saved = s.book.storage.get("proposals", p.proposal_id)
    s.book.storage.put("proposals", p.proposal_id, {k: v for k, v in saved.items() if k != "issued_to"})
    reopened = make_store(clock, gam, deals, db=str(tmp_path / "s.db"))
    edit(reopened, name="Renamed later")
    assert wire(reopened, p)["buyer"]["legal_name"] == "Agency Alpha"


async def test_the_advertiser_a_copy_is_for(store):
    edit(store, advertiser_parties={"volt": VOLT})
    _, [p, q] = await issue(store, FOR_VOLT, unnamed())
    assert wire(store, p)["advertiser"] == {
        "domain": "volt.example",
        "legal_name": "Volt Motors, Inc.",
        "categories": [{"taxonomy": "iab-ad-product", "version": "2.0", "id": "1551"}],
    }
    assert "advertiser" not in wire(store, q)
    assert "advertiser" not in store.distribution.render(p)  # the store's own id stays here


async def test_an_advertiser_needs_its_details_and_a_buyer_that_acts_for_it(store):
    edit(store, advertiser_parties={})
    with pytest.raises(Invalid, match="domain and legal name"):
        await issue(store, FOR_VOLT)
    with pytest.raises(Invalid, match="does not act for kite"):
        await issue(store, IssueTo(kind="buyer", id="alpha", advertiser="kite"))
    with pytest.raises(Invalid, match="not for a route"):
        await issue(store, IssueTo(kind="route", id="ssp", advertiser="volt"))


async def test_a_commitment_is_for_the_advertiser_the_copy_names(store):
    edit(store, advertisers=["volt", "kite"], advertiser_parties={"volt": VOLT})
    _, [p] = await issue(store, FOR_VOLT)
    with pytest.raises(Conflict) as refused:
        await store.gateway.accept(p, buyer(acting_for="kite"), commit("client-0001"))
    assert refused.value.details["reason"] == "advertiser_mismatch"
    booking = await store.gateway.accept(p, buyer(), commit("client-0002"))
    assert booking.acting_for == "volt"


async def test_an_answered_request_names_its_advertiser(store):
    edit(store, advertiser_parties={})
    t = await store.book.shelve(template_input(), "operator:test")
    ask = store.distribution.submit_request
    unknown = await ask(buyer(acting_for="volt"), "CTV for a launch", {})
    with pytest.raises(Conflict, match="add volt's domain and legal name") as refused:
        await store.distribution.answer(unknown.request_id, t.template_id, "operator:test")
    assert refused.value.details["reason"] == "client_required"  # nobody could accept a price without them
    edit(store, advertiser_parties={"volt": VOLT})
    known = await ask(buyer(acting_for="volt"), "CTV for a launch", {})
    p = await store.distribution.answer(known.request_id, t.template_id, "operator:test")
    assert wire(store, p)["advertiser"]["domain"] == "volt.example"


async def test_a_copy_is_agreed_only_once_it_names_the_advertiser(store):
    """§5.5.2: issued_to.advertiser is set before agreement. issued_to does not change, so the seller
    issues a copy that names it."""
    t, [p] = await issue(store, unnamed())
    with pytest.raises(Conflict) as refused:
        await store.gateway.accept(p, buyer(acting_for="volt"), commit("unnamed-0001"))
    assert refused.value.details == {"reason": "advertiser_required"}
    assert store.book.proposal(p.proposal_id).booking_id is None
    [again] = await store.distribution.issue(t.template_id, [FOR_VOLT], "operator:test")
    assert (
        await store.gateway.accept(again, buyer(acting_for="volt"), commit("unnamed-0002"))
    ).acting_for == "volt"
    edit(store, kind=BuyerKind.ADVERTISER)  # a buyer that is the advertiser names itself
    _, [own] = await issue(store, unnamed())
    await store.gateway.accept(own, buyer(), commit("unnamed-0003"))
    _, [routed] = await issue(store, to("route", "ssp"))  # a route's deals name no advertiser
    await store.gateway.accept(routed, Principal(kind="route", id="ssp"), commit("unnamed-0004"))


async def test_a_request_that_does_not_say_is_for_the_only_advertiser_on_record(store):
    t = await store.book.shelve(template_input(), "operator:test")
    req = await store.distribution.submit_request(buyer(), "CTV for a launch", {})
    p = await store.distribution.answer(req.request_id, t.template_id, "operator:test")
    assert p.advertiser == "volt"
    edit(store, advertisers=["volt", "kite"], advertiser_parties={"volt": VOLT, "kite": VOLT})
    req = await store.distribution.submit_request(buyer(), "CTV for a launch", {})
    with pytest.raises(Conflict) as refused:  # two on record: nobody is sent a price until one is named
        await store.distribution.answer(req.request_id, t.template_id, "operator:test")
    assert refused.value.details["reason"] == "client_required"
    offer = Offer(based_on=t.template_id, lines=[{"line_item_id": "disp"}], advertiser="kite")
    assert (await store.distribution.send(req.request_id, offer, "operator:test")).advertiser == "kite"


async def test_a_buyer_that_is_an_advertiser_is_its_own(store):
    edit(store, kind=BuyerKind.ADVERTISER)
    _, [p] = await issue(store, unnamed())
    assert wire(store, p)["advertiser"] == {"domain": "agency-alpha.example", "legal_name": "Agency Alpha"}


async def test_a_routed_copy_names_the_route_nodes_in_order(store):
    """§4.1.4: issued_to.route.nodes[], seller side first. The store's route_id is never sent."""
    route = store.distribution.route("ssp")
    nodes = [
        RouteNode(domain="ssp.example", role="reseller", name="SSP", hp=True, asi="ssp.example", sid="p1"),
        RouteNode(domain="manager.example", role="manager"),
    ]
    store.distribution.save_route(route.model_copy(update={"nodes": nodes}))
    _, [p] = await issue(store, to("route", "ssp"))
    expected = {
        "route": {
            "nodes": [
                {
                    "domain": "ssp.example",
                    "role": "reseller",
                    "name": "SSP",
                    "hp": True,
                    "asi": "ssp.example",
                    "sid": "p1",
                },
                {"domain": "manager.example", "role": "manager"},
            ]
        }
    }
    assert store.distribution.render(p)["issued_to"] == expected
    assert store.distribution.render(p, summary=True)["issued_to"] == expected
    assert '"ssp"' not in json.dumps(store.distribution.render(p))


async def test_a_route_with_no_nodes_yet_sends_an_empty_list(store):
    _, [p] = await issue(store, to("route", "ssp"))
    assert store.distribution.render(p)["issued_to"] == {"route": {"nodes": []}}


def test_a_node_needs_asi_and_sid_together():
    with pytest.raises(ValidationError):
        RouteNode(domain="ssp.example", role="reseller", asi="ssp.example")
    with pytest.raises(ValidationError):
        RouteNode(domain="ssp.example", role="broker")


@pytest.mark.parametrize("role", ["marketplace", "curator"])
def test_a_node_role_is_an_ads_txt_relationship(role):
    """§4.1.4 (a4a8c85): only companies that take custody of the bid request are nodes. A curator that
    does not take custody is named in curation, not in the route."""
    with pytest.raises(ValidationError):
        RouteNode(domain="ssp.example", role=role)
    for ok in ("reseller", "manager", "inventory_partner"):
        RouteNode(domain="ssp.example", role=ok)


async def test_a_route_sends_its_allowed_seats(store):
    """§4.1.4: route.allowed_seats[], in the same shape as buyer.seats; carried into deal.wseat."""
    route = store.distribution.route("ssp")
    store.distribution.save_route(
        route.model_copy(
            update={
                "nodes": [RouteNode(domain="ssp.example", role="reseller")],
                "allowed_seats": [Seat(platform="dsp.example", seat_id="s-9")],
            }
        )
    )
    _, [p] = await issue(store, to("route", "ssp"))
    assert store.distribution.render(p)["issued_to"] == {
        "route": {
            "nodes": [{"domain": "ssp.example", "role": "reseller"}],
            "allowed_seats": [{"platform": "dsp.example", "seat_id": "s-9"}],
        }
    }


async def test_the_buyer_id_is_not_sent(store):
    edit(store, domain="agency.example")
    _, [p] = await issue(store, to("buyer", "alpha"))
    assert "alpha" not in json.dumps(store.distribution.render(p)["issued_to"])


async def test_type_is_no_longer_sent(store):
    _, [p] = await issue(store, to("buyer", "alpha"))
    assert "type" not in store.distribution.render(p)
    assert "type" not in store.distribution.render(p, summary=True)


async def test_issued_from_is_off_by_default(store):
    t, [a, _] = await issue(store, to("buyer", "alpha"), to("buyer", "beta"))
    assert "issued_from" not in store.distribution.render(a)
    assert t.template_id not in str(store.distribution.render(a))


async def test_issued_from_names_the_template_when_shared(store, monkeypatch):
    monkeypatch.setattr(store.distribution.settings, "share_template_ref", True)
    t, [a, b] = await issue(store, to("buyer", "alpha"), to("buyer", "beta"))
    assert (
        store.distribution.render(a)["issued_from"]
        == store.distribution.render(b)["issued_from"]
        == t.template_id
    )


def test_the_setting_is_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("PROPOSAL_STORE_SHARE_TEMPLATE_REF", "true")
    assert Settings.from_env().share_template_ref is True


async def test_proposals_saved_with_type_still_load(store):
    _, [p] = await issue(store, to("buyer", "alpha"))
    saved = {**p.model_dump(mode="json"), "type": "custom"}
    assert Proposal.model_validate(saved).proposal_id == p.proposal_id
