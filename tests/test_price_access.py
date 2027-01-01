"""A price the seller holds back: nothing gives it away, and it shows once the buyer says what it is planning
or the seller says yes."""

# ruff: noqa: F811 (fixtures from the other test files)
from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from conftest import template_input, to
from test_marketplace_buyers import ROUTE, Market
from test_marketplace_buyers import env as market_env  # noqa: F401
from test_passport import BASE, COMMIT, DEAL, env  # noqa: F401

from proposal_store.core.hooks import Draft
from proposal_store.errors import Conflict, Forbidden
from proposal_store.models import HoldTerms, LineItem, Offer, RequestMessage, Stage

OP = "operator:test"
PLAN = {"flight_start": "2026-12-01", "flight_end": "2026-12-31", "budget": 50_000}
MONEY = (
    '"pricing"',
    "gross_rate",
    "agreed_rate",
    "delta_cpm",
    '"commitment"',
    "sold_as",
    "negotiation_history",
)


async def set_price(env, how, template_id=None):
    book = env.store.book
    template_id = template_id or book.proposal(env.volt).template_id
    t = book.template(template_id)
    data = template_input().model_copy(update={"price_access": how})
    refs = {li.line_item_id: book.library.key(template_id, li.line_item_id) for li in t.line_items}
    return await book.revise_template(template_id, data, OP, refs)


def price(env, proof=None, **change):
    path = f"/op/v1/proposals/{env.volt}/price"
    return env.call("POST", path, proof or env.proof(), {**PLAN, **change})


async def read(env, proof=None):
    return (await env.call("GET", f"/op/v1/proposals/{env.volt}", proof or env.proof())).json()


def shows(body, rate=18):
    return body["line_items"][0].get("pricing", [{}])[0].get("agreed_rate") == rate


@pytest.mark.parametrize("how", ["unlock", "ask"])
async def test_nothing_gives_a_held_price_away(env, how):
    await set_price(env, how)
    at = f"/op/v1/proposals/{env.volt}"
    for proof in (env.proof(), env.proof("agency_declared")):
        for path in ("/op/v1/proposals", "/op/v1/proposals?view=full", at, f"{at}?version=1"):
            r = await env.call("GET", path, proof if path == at else env.proof())
            assert r.status_code == 200 and env.volt in r.text
            assert not [w for w in MONEY if w in r.text], path
    deals = {
        "quote": DEAL,
        "hold": DEAL,
        "accept": COMMIT,
        "counter": {"asks": [{"line_item_id": "disp", "gross_rate": 12}]},
    }
    for action, body in {**deals, "select": {"selections": {"disp": {"audiences": ["x"]}}}}.items():
        r = await env.call("POST", f"{at}/{action}", env.proof(), body)
        assert (r.status_code, r.json()["details"]["reason"]) == (403, "price_held"), action
    r = await env.call("GET", f"{at}/catalog?line_item_id=disp", env.proof())
    assert r.json()["details"]["reason"] == "price_held"
    assert env.store.distribution.price_looks() == []
    # it can still say no, or see where things are
    assert (await env.call("GET", f"{at}/status", env.proof())).status_code == 200
    assert (await env.call("POST", f"{at}/decline", env.proof(), {})).status_code == 200


async def test_the_wire_says_the_price_is_held_and_how_to_get_it(env):
    await set_price(env, "unlock")
    note = (await read(env))["ext"]["price_access"]
    assert (note["price"], note["how"]) == ("held", "unlock")
    assert note["needs"] == ["flight_start", "flight_end", "budget"]
    assert "ask_for_price" in note["message"] and env.volt in note["message"]
    note = (await read(env, env.proof("agency_declared")))["ext"]["price_access"]
    assert "confirm you" in note["message"]
    await set_price(env, "open")
    body = await read(env)
    assert shows(body) and "price_access" not in body["ext"]


async def test_dates_and_a_budget_unlock_it_for_that_client_only(env):
    await set_price(env, "unlock")
    r = await price(env)
    assert r.status_code == 200 and shows(r.json()) and "price_access" not in r.json()["ext"]
    assert shows(await read(env)), "and it stays open"
    booked = await env.call("POST", f"/op/v1/proposals/{env.volt}/accept", env.proof(), COMMIT)
    assert booked.status_code == 201
    other = await env.call("GET", f"/op/v1/proposals/{env.north}", env.proof(client="north.example"))
    assert other.json()["ext"]["price_access"]["price"] == "held"
    [look] = env.store.distribution.price_looks(proposal_id=env.volt)
    assert look["plan"] == {**PLAN, "currency": "USD"}
    assert "price.unlocked" in [e.kind for e in env.store.book.events(env.volt)]


@pytest.mark.parametrize(
    "change",
    [
        {"budget": 0},
        {"budget": None},
        {"flight_end": "2026-11-30"},
        {"flight_start": "2026-01-01", "flight_end": "2026-02-01"},
    ],
)
async def test_a_plan_has_to_make_sense(env, change):
    await set_price(env, "unlock")
    assert (await price(env, **change)).status_code == 422
    assert not shows(await read(env))


async def test_an_unconfirmed_buyer_cannot_unlock_it(env):
    await set_price(env, "unlock")
    r = await price(env, env.proof("agency_declared"))
    assert (r.status_code, r.json()["details"]["reason"]) == (403, "client_not_confirmed")
    await price(env)
    assert "pricing" not in json.dumps((await read(env, env.proof("agency_declared")))["line_items"])


async def test_a_price_already_seen_or_dealt_on_stays(env):
    await read(env)
    await set_price(env, "ask")
    assert shows(await read(env))
    north = env.proof(client="north.example")
    p = env.store.book.proposal(env.north)
    env.store.book.save(p.model_copy(update={"stage": Stage.NEGOTIATING}))
    r = await env.call("GET", f"/op/v1/proposals/{env.north}", north)
    assert shows(r.json(), 17)


# --- the seller decides -----------------------------------------------------------------


async def test_the_seller_says_yes(env):
    await set_price(env, "ask")
    r = await price(env, note="For the spring launch")
    assert r.status_code == 200 and r.json()["ext"]["price_access"]["answer"] == "waiting"
    await price(env, note="For the spring launch")  # sent twice
    [request] = env.store.distribution.requests()
    assert request.price_for.proposal_id == env.volt and env.store.distribution.turn(request) == "seller"
    with pytest.raises(Conflict, match="show it"):
        offer = Offer(lines=[{"line_item_id": "disp"}])
        await env.store.distribution.send(request.request_id, offer, OP)
    env.store.distribution.show_price(request.request_id, OP, "Here you are")
    assert shows(await read(env))
    [mine] = (await env.call("GET", "/op/v1/requests", env.proof())).json()["requests"]
    assert (mine["status"], mine["price_for"], mine["messages"][-1]["kind"]) == ("closed", env.volt, "price")
    assert "template_id" not in json.dumps(mine)
    with pytest.raises(Conflict):
        env.store.distribution.show_price(request.request_id, OP)


async def test_the_seller_says_no_or_asks_first(env):
    await set_price(env, "ask")
    await price(env)
    [request] = env.store.distribution.requests()
    env.store.distribution.ask(request.request_id, "Which market?", OP)
    note = (await read(env))["ext"]["price_access"]
    assert (note["answer"], note["request_id"]) == ("question", request.request_id)
    await env.call("POST", f"/op/v1/requests/{request.request_id}/reply", env.proof(), {"message": "Utah"})
    assert (await read(env))["ext"]["price_access"]["answer"] == "waiting"
    await env.store.distribution.close_request(request.request_id, OP, "Too small")
    assert (await read(env))["ext"]["price_access"]["answer"] == "declined"
    await price(env)  # the same question gets the same answer
    assert len(env.store.distribution.requests()) == 1
    await price(env, budget=500_000)
    assert len(env.store.distribution.requests()) == 2 and not shows(await read(env))


async def test_a_new_budget_changes_the_question_that_is_waiting(env):
    await set_price(env, "ask")
    await price(env)
    await price(env, budget=90_000)
    [request] = env.store.distribution.requests()
    assert request.context["budget"] == 90_000


async def test_a_buyer_that_cannot_send_requests_cannot_ask(env):
    await set_price(env, "ask")
    alpha = env.store.identity.buyer("alpha")
    env.store.identity.save_buyer(alpha.model_copy(update={"can_ask": False}))
    assert (await price(env)).json()["details"]["reason"] == "requests_off"


async def test_the_agent_never_answers_with_a_price_only_a_person_shows(env):
    seen = []

    class Agent:
        name = "eager"

        async def draft(self, request, shelf):
            seen.append([t.name for t in shelf])
            return [Draft(shelf[0].template_id)] if shelf else None

    env.store.distribution.agent = Agent()
    env.store.settings.agent_mode = "issue"
    await set_price(env, "ask")
    await price(env)
    await env.store.distribution.drain()
    assert seen == [], "a question about a price waits for a person"
    await env.call("POST", "/op/v1/requests", env.proof(), {"message": "What do you have?"})
    await env.store.distribution.drain()
    assert seen == [[]]


# --- marketplaces -----------------------------------------------------------------------


async def test_a_listing_loses_its_price_and_the_buyer_unlocks_its_own(market_env):
    env: Market = market_env
    old = env.listing
    await set_price(env, "unlock", env.t)
    seen = env.store.distribution.get_for(ROUTE, old)
    assert "gross_rate" not in json.dumps(env.store.distribution.render_for(ROUTE, seen))
    with pytest.raises(Forbidden) as no:
        env.store.distribution.to_deal(ROUTE, old)
    assert no.value.details["reason"] == "passport_required"
    assert await env.store.distribution.relist(env.t, OP) == []
    [env.listing] = env.market.listings
    assert env.listing != old and "gross_rate" not in json.dumps(env.market.listings[env.listing])
    assert "pricing" not in json.dumps((await env.open()).json()["line_items"])
    r = await env.call("POST", f"/op/v1/proposals/{env.listing}/price", env.proof(), PLAN)
    assert r.json()["line_items"][0]["pricing"][0]["gross_rate"] == 12
    [look] = env.store.distribution.price_looks(route_id="market")
    assert look["plan"]["budget"] == 50_000


# --- the seller's setting ---------------------------------------------------------------


async def test_the_setting_over_http(env):
    operator = {"authorization": f"Bearer {env.store.identity.mint_key('operator', 'me')}"}
    template_id = env.store.book.proposal(env.volt).template_id
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=env.app), base_url=BASE, headers=operator
    ) as c:
        at = f"/admin/v1/templates/{template_id}"
        t = (await c.get(at)).json()
        assert t["price_access"] == "open"
        body = {k: t[k] for k in ("name", "description", "offer_window", "sold_as")}
        body["line_items"] = [li["library_id"] for li in t["line_items"]]
        r = await c.put(at, json={**body, "price_access": "ask"})
        assert r.status_code == 200 and r.json()["price_access"] == "ask" and r.json()["problems"] == []
        r = await c.put(at, json=body)
        assert r.json()["price_access"] == "ask", "leaving it out never opens a price"
        await price(env)
        [request] = (await c.get("/admin/v1/requests")).json()["requests"]
        r = await c.post(f"/admin/v1/requests/{request['request_id']}/show-price", json={"note": "Yes"})
        assert r.status_code == 200 and r.json()["turn"] == "closed"
        assert shows(await read(env))
        env.store.passports.issuer = ""
        assert (await c.put(at, json={**body, "price_access": "unlock"})).status_code == 422


def test_a_conversation_can_hold_the_yes():
    assert RequestMessage(by="seller", kind="price", actor=OP).kind == "price"


# --- only what fits, and only so many ---------------------------------------------------

BOUND = {"bounds": [{"unit": "spend", "min": 20_000}]}


async def both(env, how="unlock", mode="separately", **vid):
    """Volt's own copy of a proposal with a display line (from 1,000) and a video line with these terms."""
    data = template_input(
        price_access=how, sold_as={"mode": mode}, name=f"Both {len(env.store.book.templates())}"
    )
    lines = [
        li.model_copy(update={"hold_terms": HoldTerms(available=True, duration="P7D")})
        if li.line_item_id == "disp"
        else LineItem.model_validate({**li.model_dump(mode="json"), **vid})
        for li in data.line_items
    ]
    t = await env.store.book.shelve(data.model_copy(update={"line_items": lines}), OP)
    [p] = await env.store.distribution.issue(t.template_id, [to("buyer", "alpha")], OP)
    env.volt = p.proposal_id
    return t.template_id


def priced(body):
    return [li["line_item_id"] for li in body["line_items"] if "pricing" in li]


async def test_only_lines_within_the_budget_show_a_price(env):
    await both(env, commitment=BOUND)
    r = (await price(env, budget=5_000)).json()
    assert priced(r) == ["disp"] and "negotiation_history" not in r
    note = r["ext"]["price_access"]
    assert note["lines"] == ["vid"] and "don't fit" in note["message"]
    at = f"/op/v1/proposals/{env.volt}"
    for path in ("/op/v1/proposals", "/op/v1/proposals?view=full", at, f"{at}?version=1"):
        body = (await env.call("GET", path, env.proof())).json()
        [mine] = [p for p in body.get("proposals", [body]) if p["proposal_id"] == env.volt]
        text = json.dumps(mine)
        assert "40.0" not in text and "20000" not in text and "35.0" not in text, path
    assert (await env.call("POST", f"{at}/quote", env.proof(), DEAL)).status_code == 200
    for lines in (["vid"], ["disp", "vid"], None):
        r = await env.call("POST", f"{at}/quote", env.proof(), {**DEAL, "line_item_ids": lines})
        assert (r.status_code, r.json()["details"]["reason"]) == (403, "price_held"), lines
    assert priced((await price(env, budget=20_000)).json()) == ["disp", "vid"], "a new plan reaches the rest"
    assert priced((await price(env, budget=1_000)).json()) == ["disp", "vid"], "and it stays"
    assert env.store.distribution.prices_unlocked("alpha") == 1


async def test_dealing_on_one_line_does_not_open_the_other(env):
    await both(env, commitment=BOUND)
    await price(env, budget=5_000)
    at = f"/op/v1/proposals/{env.volt}"
    held = await env.call("POST", f"{at}/hold", env.proof(), DEAL)
    assert held.status_code == 201, held.text
    assert priced(await read(env)) == ["disp"]
    assert (await env.call("POST", f"{at}/hold/release", env.proof())).status_code == 200
    booked = await env.call("POST", f"{at}/accept", env.proof(), COMMIT)
    assert booked.status_code == 201, booked.text
    assert priced(await read(env)) == ["disp"]


async def test_only_lines_that_run_on_those_dates_show_a_price(env):
    await both(env, flight={"allowed": {"start": "2027-01-01T00:00:00Z", "end": "2027-02-01T00:00:00Z"}})
    assert priced((await price(env)).json()) == ["disp"]
    r = (await price(env, flight_start="2027-01-01", flight_end="2027-01-31")).json()
    assert priced(r) == ["disp", "vid"]


async def test_a_minimum_in_units_counts_as_what_it_costs(env):
    await both(env, commitment={"bounds": [{"unit": "impressions", "min": 500_000}]})
    sent = env.store.book.proposal(env.volt).line("vid").price()
    cost = 500 * (sent.agreed_rate or sent.gross_rate)
    assert priced((await price(env, budget=cost - 1)).json()) == ["disp"]
    assert priced((await price(env, budget=cost)).json()) == ["disp", "vid"]


async def test_a_flat_price_has_to_be_covered(env):
    flat = [{"pricing_id": "flat", "cost_method": "FLAT", "gross_rate": 9_000, "min_rate": 9_000}]
    await both(env, pricing=flat)
    assert priced((await price(env, budget=5_000)).json()) == ["disp"]
    assert priced((await price(env, budget=9_000)).json()) == ["disp", "vid"]


async def test_a_package_fits_whole_or_not_at_all(env):
    await both(env, mode="whole", commitment=BOUND)
    for budget in (5_000, 20_500):  # each line fits in 20,500, but not both
        r = await price(env, budget=budget)
        assert (r.status_code, r.json()["details"]["reason"]) == (422, "does_not_fit")
    assert env.store.distribution.prices_unlocked("alpha") == 0
    assert priced((await price(env, budget=21_000)).json()) == ["disp", "vid"]


def limit(env, n):
    alpha = env.store.identity.buyer("alpha")
    env.store.identity.save_buyer(alpha.model_copy(update={"price_limit": n}))


async def test_past_its_limit_a_buyer_asks_the_seller(env, clock):
    limit(env, 1)
    await set_price(env, "unlock")
    assert shows((await price(env)).json())
    first = env.volt
    await both(env)
    note = (await read(env))["ext"]["price_access"]
    assert (note["how"], note["limit_reached"]) == ("ask", True)
    r = (await price(env)).json()
    assert priced(r) == [] and r["ext"]["price_access"]["answer"] == "waiting"
    [request] = env.store.distribution.requests()
    assert request.price_for.over_limit
    [mine] = (await env.call("GET", "/op/v1/requests", env.proof())).json()["requests"]
    assert "over_limit" not in json.dumps(mine)
    env.store.distribution.show_price(request.request_id, OP)
    assert priced(await read(env)) == ["disp", "vid"]
    assert env.store.distribution.prices_unlocked("alpha") == 1, "a yes from the seller isn't counted"
    env.volt = first
    assert shows(await read(env)), "what was unlocked stays"
    await both(env)
    clock.at += timedelta(days=31)
    assert env.store.distribution.prices_unlocked("alpha") == 0


async def test_one_proposal_counts_once_for_every_client(env):
    limit(env, 1)
    template_id = env.store.book.proposal(env.volt).template_id
    assert env.store.book.proposal(env.north).template_id == template_id
    await set_price(env, "unlock")
    await price(env)
    path = f"/op/v1/proposals/{env.north}/price"
    r = await env.call("POST", path, env.proof(client="north.example"), PLAN)
    assert shows(r.json(), 17) and env.store.distribution.prices_unlocked("alpha") == 1


async def test_a_limit_of_none_always_asks_and_open_is_never_counted(env):
    limit(env, 0)
    assert shows(await read(env))
    await both(env)
    assert (await read(env))["ext"]["price_access"]["how"] == "ask"
