"""Custom requests: the conversation, proposals mixed from anywhere in the book, their next versions,
and an agent that asks and offers options."""

from __future__ import annotations

import asyncio
from datetime import date

import httpx
import pytest
from buyer import Passported
from conftest import add_parties, buyer, make_store, template_input, to

from proposal_store.api import create_app
from proposal_store.core.lifecycle import replay
from proposal_store.errors import Conflict, Forbidden, Invalid, NotFound
from proposal_store.models import Commitment, Counter, CustomRequest, Decline, Offer, Stage
from proposal_store.modules.agents import RuleAgent

ME = "operator:test"


class Scripted:
    """Answers each turn of the conversation with the next thing it is given."""

    name = "scripted"

    def __init__(self, *answers):
        self.answers, self.heard = list(answers), []

    async def draft(self, request, templates):
        self.heard.append([m.text for m in request.messages])
        answer = self.answers.pop(0) if self.answers else None
        return answer(templates) if callable(answer) else answer

    async def counter(self, proposal, counter):
        raise AssertionError("nothing haggles over a custom proposal")


def commit(key, **kw):
    dates = {"flight_start": "2026-12-01", "flight_end": "2026-12-31"}
    return Commitment(idempotency_key=key, amount=20_000, **dates, **kw)


def offer(*lines, **more):
    return Offer(lines=[x if isinstance(x, dict) else {"line_item_id": x} for x in lines], **more)


async def shelves(store):
    """Two proposals, so the book has disp, vid, disp-2 and vid-2."""
    first = await store.book.shelve(template_input(), ME)
    second = await store.book.shelve(template_input(name="Sports"), ME)
    return first, second


async def brief(store, text="Finance readers in March", who=None, **context):
    return await store.distribution.submit_request(who or buyer(), text, context)


def turn(store, req):
    return store.distribution.turn(store.distribution.request(req.request_id))


def said(store, req):
    return [(m.by, m.kind) for m in store.distribution.request(req.request_id).messages]


# --- the conversation ------------------------------------------------------------------------


async def test_a_question_a_reply_a_proposal_a_change_and_a_yes(store):
    await shelves(store)
    d = store.distribution
    req = await brief(store)
    assert turn(store, req) == "seller"
    d.ask(req.request_id, "Which cities?", ME)
    assert turn(store, req) == "buyer"
    await d.reply(buyer(), req.request_id, "London and Paris")
    assert turn(store, req) == "seller"

    p = await d.send(req.request_id, offer("disp", note="Two weeks in each"), ME)
    assert turn(store, req) == "buyer" and p.version == 1 and p.advertiser == "volt"
    await d.reply(buyer(), req.request_id, "Can we add video?")
    assert turn(store, req) == "seller"
    p2 = await d.send(req.request_id, offer("disp", "vid", replaces=1), ME)
    assert (p2.proposal_id, p2.version) == (p.proposal_id, 2)
    assert [li.line_item_id for li in p2.line_items] == ["disp", "vid"]

    await store.gateway.accept(p2, buyer(), commit("custom-0001"))
    assert turn(store, req) == "won"
    assert said(store, req) == [
        ("buyer", "brief"),
        ("seller", "question"),
        ("buyer", "reply"),
        ("seller", "proposal"),
        ("buyer", "change"),
        ("seller", "proposal"),
    ]
    with pytest.raises(Conflict, match="accepted"):
        await d.reply(buyer(), req.request_id, "One more thing")


async def test_the_proposal_records_what_was_asked_between_its_versions(store):
    await shelves(store)
    d = store.distribution
    req = await brief(store)
    p = await d.send(req.request_id, offer("disp"), ME)
    await d.reply(buyer(), req.request_id, "A week later, please")
    p = await d.send(req.request_id, offer("disp", replaces=1, note="Moved a week"), ME)
    history = [(h.version, h.actor, h.action, h.message) for h in p.negotiation_history]
    assert history == [
        (1, "seller", "published", None),
        (1, "buyer", "requested", "A week later, please"),
        (2, "seller", "countered", "Moved a week"),
    ]
    assert store.book.proposal_version(p.proposal_id, 1).version == 1
    assert replay(e.kind for e in store.book.events(p.proposal_id)) == Stage.OPEN


async def test_a_counter_on_a_custom_proposal_waits_for_the_seller(store):
    await shelves(store)
    d = store.distribution
    req = await brief(store)
    p = await d.send(req.request_id, offer("disp"), ME)
    ask = Counter(asks=[{"line_item_id": "disp", "gross_rate": 17}], note="Tight budget")
    after = await d.counter(p, buyer(), ask)
    assert after.version == 1 and after.line("disp").price().agreed_rate is None
    last = d.request(req.request_id).messages[-1]
    assert (last.kind, last.text) == ("change", "Tight budget\nDisplay: 17.00 CPM")
    assert turn(store, req) == "seller"


async def test_the_buyer_walks_away(store):
    await shelves(store)
    d = store.distribution
    one, two, three = [await brief(store, text) for text in ("One", "Two", "Three")]
    await d.walk_away(buyer(), one.request_id, "No budget")
    assert turn(store, one) == "closed" and said(store, one)[-1] == ("buyer", "withdrawn")
    p = await d.send(two.request_id, offer("disp"), ME)
    await d.walk_away(buyer(), two.request_id)
    assert store.book.proposal(p.proposal_id).stage == Stage.DECLINED and turn(store, two) == "closed"
    p = await d.send(three.request_id, offer("disp"), ME)
    await d.decline(p, buyer(), Decline(reason="Too late"))  # the same, from the proposal
    assert d.request(three.request_id).messages[-1].text == "Too late" and turn(store, three) == "closed"
    with pytest.raises(Conflict, match="closed"):
        await d.send(three.request_id, offer("disp"), ME)


async def test_the_seller_turns_it_down_with_a_reason(store):
    await shelves(store)
    d = store.distribution
    req = await brief(store)
    p = await d.send(req.request_id, offer("disp"), ME)
    await d.close_request(req.request_id, ME, "We are full in March")
    assert store.book.proposal(p.proposal_id).stage == Stage.WITHDRAWN
    assert d.request(req.request_id).messages[-1].text == "We are full in March"
    assert turn(store, req) == "closed"


async def test_an_offer_that_ran_out_is_answered_with_a_new_one(store, clock):
    await shelves(store)
    d = store.distribution
    req, quiet = await brief(store), await brief(store, "Another")
    first = await d.send(req.request_id, offer("disp", valid_until="2026-11-20T00:00:00Z"), ME)
    await d.send(quiet.request_id, offer("disp", valid_until="2026-11-20T00:00:00Z"), ME)
    await d.reply(buyer(), req.request_id, "Can we have more time?")
    clock.set("2026-11-21T00:00:00+00:00")
    assert turn(store, req) == "seller" and turn(store, quiet) == "closed"
    again = await d.send(req.request_id, offer("disp"), ME)
    assert again.proposal_id != first.proposal_id and again.stage == Stage.OPEN
    assert d.request(req.request_id).proposal_id == again.proposal_id


async def test_nobody_else_can_read_or_answer_a_request(store):
    d = store.distribution
    req = await brief(store)
    for other in (buyer("beta"), to_route()):
        with pytest.raises(NotFound):
            await d.reply(other, req.request_id, "hello")
        with pytest.raises(NotFound):
            await d.walk_away(other, req.request_id)
        assert d.requests_for(other) == []


def to_route():
    from proposal_store.models import Principal

    return Principal(kind="route", id="ssp")


async def test_a_request_saved_before_it_had_a_conversation(store):
    old = {"request_id": "req_old", "buyer_id": "alpha", "message": "CTV", "status": "open"}
    store.book.storage.put("requests", "req_old", {**old, "created_at": "2026-11-01T00:00:00Z"})
    r = store.distribution.request("req_old")
    assert [(m.kind, m.text) for m in r.messages] == [("brief", "CTV")] and r.waiting_on == "seller"
    assert CustomRequest.model_validate({**old, "status": "closed"}).waiting_on is None


# --- which client ----------------------------------------------------------------------------


def two_clients(store):
    alpha = store.identity.buyer("alpha")
    kite = alpha.advertiser_parties["volt"].model_copy(update={"domain": "kite.example"})
    parties = {**alpha.advertiser_parties, "kite": kite}
    store.identity.save_buyer(
        alpha.model_copy(update={"advertisers": ["volt", "kite"], "advertiser_parties": parties})
    )


async def test_no_price_goes_out_until_a_client_is_named(store):
    await shelves(store)
    two_clients(store)
    d = store.distribution
    req = await brief(store)
    with pytest.raises(Conflict) as refused:
        await d.send(req.request_id, offer("disp"), ME)
    assert refused.value.details["reason"] == "client_required"
    d.ask(req.request_id, "Which client?", ME)
    await d.reply(buyer(), req.request_id, "Kite", client="kite.example")
    p = await d.send(req.request_id, offer("disp"), ME)
    assert p.advertiser == "kite"
    with pytest.raises(Conflict, match="client cannot change"):
        await d.send(req.request_id, offer("disp", replaces=1, advertiser="volt"), ME)


async def test_the_agent_asks_which_client_first_and_only_once(clock, gam, deals):
    agent = Scripted()
    store = make_store(clock, gam, deals, agent=agent)
    add_parties(store)
    two_clients(store)
    d = store.distribution
    req = await brief(store)
    await d.drain()
    assert d.request(req.request_id).messages[-1].text == "Which client is this for?"
    assert agent.heard == [] and turn(store, req) == "buyer"
    await d.reply(buyer(), req.request_id, "Not sure yet")
    await d.drain()
    assert turn(store, req) == "seller" and agent.heard == []  # a person takes it from here


# --- what a custom proposal holds ------------------------------------------------------------


async def test_line_items_from_anywhere_at_the_buyers_rates_sold_whole(store):
    first, _ = await shelves(store)
    p = await store.distribution.send(
        (await brief(store)).request_id, offer("disp", {"line_item_id": "vid-2", "rate": 36.0}), ME
    )
    assert [li.line_item_id for li in p.line_items] == ["disp", "vid-2"]
    assert p.line("vid-2").price().agreed_rate == 36.0 and p.line("disp").price().agreed_rate is None
    assert p.sold_as.mode == "whole" and p.name == "Proposal for Volt Motors, Inc."
    assert p.valid_until == first.valid_until  # the dates of the proposals its line items are sold in
    with pytest.raises(Invalid):  # all of it or none
        await store.gateway.accept(p, buyer(), commit("custom-0002", line_item_ids=["disp"]))


async def test_it_never_joins_the_shelf_but_shares_the_stock(store):
    await shelves(store)
    alpha = store.identity.buyer("beta")
    store.identity.save_buyer(alpha.model_copy(update={"sees": "all"}))
    before = store.book.holders()
    p = await store.distribution.send((await brief(store)).request_id, offer("disp"), ME)
    assert len(store.book.templates()) == 2 and store.book.holders() == before
    assert store.book.template(p.template_id).request_id == p.request_id
    assert not [x for x in store.book.proposals() if x.audience.id == "beta"]
    left = store.gateway.remaining(p.template_id, p.line("disp"))
    await store.gateway.accept(p, buyer(), commit("custom-0003"))
    booked = left - store.gateway.remaining(p.template_id, p.line("disp"))
    shelf = store.book.templates()[0]
    assert booked > 0
    assert store.gateway.remaining(shelf.template_id, shelf.line_items[0]) == left - booked


async def test_a_bad_offer_leaves_nothing_behind(store):
    await shelves(store)
    req = await brief(store)
    with pytest.raises(Invalid) as refused:
        await store.distribution.send(req.request_id, offer({"line_item_id": "disp", "rate": 3.0}), ME)
    assert "below the floor" in str(refused.value.details["problems"])
    with pytest.raises(NotFound):
        await store.distribution.send(req.request_id, offer("nope"), ME)
    assert not [b for b in store.book.storage.list("templates") if b.get("request_id")]
    assert turn(store, req) == "seller"


async def test_two_answers_at_once_do_not_both_go_out(store):
    await shelves(store)
    req = await brief(store)
    await store.distribution.send(req.request_id, offer("disp"), ME)
    with pytest.raises(Conflict) as refused:
        await store.distribution.send(req.request_id, offer("vid"), ME)
    assert refused.value.details["reason"] == "stale_version"


async def test_choosing_which_audiences_the_buyer_picks_from(store):
    catalog = store.book.catalog
    catalog.publish(
        "audiences",
        [
            {"id": "investors", "name": "Investors"},
            {"id": "homes", "name": "Home buyers"},
            {"id": "beta-only", "name": "Beta's own", "buyers": ["beta"]},
        ],
        {"investors": {"delta_cpm": 2}},
    )
    body = template_input().model_dump(mode="json")
    name = catalog.collections()[0].catalog
    body["line_items"][0]["audiences"] = {"available_from": {"catalog": name, "version": 1}}
    await store.book.shelve(type(template_input()).model_validate(body), ME)
    d = store.distribution
    req = await brief(store)
    line = next(li for li in await d.lines_for(req.request_id) if li["line_item_id"] == "disp")
    assert [a["id"] for a in line["audiences"]] == ["investors", "homes"]  # not another buyer's
    p = await d.send(req.request_id, offer({"line_item_id": "disp", "audiences": ["investors"]}), ME)
    sent = d.render(p)["line_items"][0]["audiences"]
    assert [a["id"] for a in sent["available"]] == ["investors"] and "available_from" not in sent
    assert sent["pricing"]["investors"]["delta_cpm"] == 2
    with pytest.raises(Invalid, match="does not offer beta-only"):
        await d.send(
            req.request_id, offer({"line_item_id": "disp", "audiences": ["beta-only"]}, replaces=1), ME
        )


# --- the agent -------------------------------------------------------------------------------


@pytest.fixture
def with_agent(clock, gam, deals):
    def make(agent, mode="suggest"):
        store = make_store(clock, gam, deals, agent=agent)
        store.settings.agent_mode = mode
        add_parties(store)
        return store

    return make


async def test_an_agent_asks_without_a_person_then_offers_options(with_agent):
    options = {
        "options": [
            {"name": "Both", "line_item_ids": ["disp", "vid-2"], "rationale": "Reaches most"},
            {"name": "Display only", "line_item_ids": ["disp"], "rates": {"disp": 18}},
        ]
    }
    agent = Scripted({"ask": "Which month?"}, options)
    store = with_agent(agent)
    await shelves(store)
    d = store.distribution
    req = await brief(store)
    await d.drain()
    asked = d.request(req.request_id).messages[-1]
    assert (asked.text, asked.agent, turn(store, req)) == ("Which month?", True, "buyer")
    await d.reply(buyer(), req.request_id, "March")
    await d.drain()
    assert agent.heard[-1] == ["Finance readers in March", "Which month?", "March"]
    r = d.request(req.request_id)
    assert (r.suggestion.name, [a.name for a in r.alternatives]) == ("Both", ["Display only"])
    assert r.suggestion.problems == [] and turn(store, req) == "seller"  # a person says yes
    p = await d.issue_suggestion(req.request_id, ME)
    assert [li.line_item_id for li in p.line_items] == ["disp", "vid-2"]
    assert d.request(req.request_id).messages[-1].agent is False


async def test_the_first_option_that_can_be_sent_is_the_recommended_one(with_agent):
    options = {"options": [{"line_item_ids": ["disp"], "rates": {"disp": 1}}, {"line_item_ids": ["vid"]}]}
    store = with_agent(Scripted(options), "issue")
    await shelves(store)
    req = await brief(store)
    await store.distribution.drain()
    r = store.distribution.request(req.request_id)
    assert r.suggestion.line_item_ids == ["vid"] and "below the floor" in r.alternatives[0].problems[0]
    assert r.messages[-1].kind == "proposal" and r.messages[-1].agent


async def test_an_agent_on_its_own_answers_a_change_with_the_next_version(with_agent):
    store = with_agent(Scripted({"line_item_ids": ["disp"]}, {"line_item_ids": ["disp", "vid"]}), "issue")
    await shelves(store)
    d = store.distribution
    req = await brief(store)
    await d.drain()
    await d.reply(buyer(), req.request_id, "Add video")
    await d.drain()
    assert store.book.proposal(d.request(req.request_id).proposal_id).version == 2


async def test_an_agent_asks_only_so_often(with_agent):
    store = with_agent(Scripted(*({"ask": f"Question {i}?"} for i in range(5))))
    store.settings.agent_questions = 2
    d = store.distribution
    req = await brief(store)
    for i in range(3):
        await d.drain()
        if turn(store, req) == "buyer":
            await d.reply(buyer(), req.request_id, f"Answer {i}")
    await d.drain()
    assert sum(k == "question" for _, k in said(store, req)) == 2 and turn(store, req) == "seller"


async def test_what_the_agent_drafted_is_dropped_once_the_buyer_says_more(with_agent):
    store = with_agent(Scripted({"line_item_ids": ["disp"]}))
    await shelves(store)
    d = store.distribution
    req = await brief(store)
    await d.drain()
    assert d.request(req.request_id).suggestion
    await d.reply(buyer(), req.request_id, "Video, not display")
    await d.drain()
    assert d.request(req.request_id).suggestion is None


async def test_the_rule_agent_asks_once_offers_options_and_leaves_changes_to_a_person(with_agent):
    store = with_agent(RuleAgent())
    await shelves(store)
    d = store.distribution
    req = await brief(store, "Something for our launch")
    await d.drain()
    assert d.request(req.request_id).messages[-1].text == RuleAgent.question
    await d.reply(buyer(), req.request_id, "Video, $50k")
    await d.drain()
    r = d.request(req.request_id)
    assert r.suggestion.problems == [] and len(r.alternatives) == 1
    await d.issue_suggestion(req.request_id, ME)
    await d.reply(buyer(), req.request_id, "Cheaper?")
    await d.drain()
    assert d.request(req.request_id).suggestion is None and turn(store, req) == "seller"


async def test_the_seller_chooses_who_answers(with_agent, store):
    s = with_agent(Scripted({"ask": "Which month?"}))
    s.set_agent_mode("off")
    req = await brief(s)
    await s.distribution.drain()
    assert turn(s, req) == "seller" and s.info()["agent_mode"] == "off"
    with pytest.raises(Invalid):
        s.set_agent_mode("sometimes")
    with pytest.raises(Conflict):
        store.set_agent_mode("issue")  # no agent here


# --- over HTTP -------------------------------------------------------------------------------


async def test_the_whole_conversation_over_http(store):
    await shelves(store)
    buyer = {"auth": Passported(store)}
    boss = {"headers": {"authorization": f"Bearer {store.identity.mint_key('operator', 'me')}"}}
    transport = httpx.ASGITransport(app=create_app(store))
    async with httpx.AsyncClient(transport=transport, base_url="http://s.test") as c:

        async def call(who, method, path, **body):
            r = await c.request(method, path, json=body or None, **who)
            assert r.status_code < 300, r.text
            return r.json()

        rid = (await call(buyer, "POST", "/op/v1/requests", message="March"))["request_id"]
        assert (await call(boss, "GET", "/admin/v1/overview"))["open_requests"] == 1
        await call(boss, "POST", f"/admin/v1/requests/{rid}/ask", message="Which city?")
        assert (await call(boss, "GET", "/admin/v1/overview"))["open_requests"] == 0
        mine = await call(buyer, "GET", f"/op/v1/requests/{rid}")
        assert mine["waiting_on"] == "buyer" and "actor" not in mine["messages"][1]
        await call(buyer, "POST", f"/op/v1/requests/{rid}/reply", message="Paris")
        lines = (await call(boss, "GET", f"/admin/v1/requests/{rid}/lines"))["line_items"]
        assert {li["line_item_id"] for li in lines} == {"disp", "vid", "disp-2", "vid-2"}
        body = {"lines": [{"line_item_id": "disp"}]}
        p = await call(boss, "POST", f"/admin/v1/requests/{rid}/send", **body)
        seen = await call(buyer, "GET", f"/op/v1/proposals/{p['proposal_id']}")
        assert seen["sold_as"]["mode"] == "whole" and "template_id" not in seen
        await call(buyer, "POST", f"/op/v1/requests/{rid}/reply", message="Cheaper")
        r = await call(boss, "GET", f"/admin/v1/requests/{rid}")
        assert (r["turn"], r["replaces"], r["client"]) == ("seller", 1, "Volt Motors, Inc.")
        await call(boss, "POST", f"/admin/v1/requests/{rid}/send", **body, replaces=1)
        done = await call(buyer, "POST", f"/op/v1/requests/{rid}/withdraw", reason="Gone elsewhere")
        assert done["outcome"] == "closed"


async def test_a_buyer_that_may_not_ask(store):
    alpha = store.identity.buyer("alpha")
    store.identity.save_buyer(alpha.model_copy(update={"can_ask": False}))
    with pytest.raises(Forbidden):
        await brief(store)


async def test_a_client_with_its_own_discount_is_answered_at_its_own_rate(store):
    d, alpha = store.distribution, store.identity.buyer("alpha")
    await store.book.shelve(template_input(), ME)
    store.identity.save_buyer(alpha.model_copy(update={"discount": 5, "client_discounts": {"volt": 10}}))
    req = await brief(store)
    [line] = [li for li in await d.lines_for(req.request_id, "volt") if li["line_item_id"] == "disp"]
    p = await d.send(req.request_id, offer({"line_item_id": "disp"}, advertiser="volt"), ME)
    assert line["rate"] == p.line_items[0].price().gross_rate == 18.0


# --- what a review found ---------------------------------------------------------------------


async def test_an_approval_any_of_its_lines_needs_is_kept(store, clock):
    plain = await store.book.shelve(template_input(), ME)
    strict = await store.book.shelve(template_input(name="Sports", approval_required=True), ME)
    needs = store.book.library.key(strict.template_id, "disp")
    p = await store.distribution.send(
        (await brief(store)).request_id, offer("disp", needs, based_on=plain.template_id), ME
    )
    assert store.book.template(p.template_id).approval_required
    booking = await store.gateway.accept(p, buyer(), commit("approval-01"))
    assert booking.state == "pending_approval"


async def test_a_request_answered_before_it_had_a_conversation_gets_a_next_version(store):
    first, _ = await shelves(store)
    d = store.distribution
    req = await brief(store)
    [p] = await d.issue(first.template_id, [to("buyer", "alpha")], ME, request=req)
    old = {"request_id": req.request_id, "buyer_id": "alpha", "message": "CTV", "status": "drafted"}
    old |= {"proposal_id": p.proposal_id, "created_at": "2026-11-01T00:00:00Z"}
    store.book.storage.put("requests", req.request_id, old)
    await d.reply(buyer(), req.request_id, "Add video")
    again = await d.send(req.request_id, offer("disp", "vid", replaces=1), ME)
    assert (again.proposal_id, again.version) == (p.proposal_id, 2)
    assert [h.message for h in again.negotiation_history if h.action == "requested"] == ["Add video"]
    assert again.template_id == d.request(req.request_id).template_id != first.template_id


async def test_an_old_price_that_names_no_client_is_replaced(store):
    """One sent before every price named its client can't be accepted, and issued_to never changes."""
    await shelves(store)
    d = store.distribution
    req = await brief(store)
    p = await d.send(req.request_id, offer("disp"), ME)
    issued_to = {k: v for k, v in p.issued_to.items() if k != "advertiser"}
    store.book.save(p.model_copy(update={"advertiser": None, "issued_to": issued_to}))
    again = await d.send(req.request_id, offer("disp", replaces=1), ME)
    assert again.proposal_id != p.proposal_id and again.advertiser == "volt"
    assert store.book.proposal(p.proposal_id).stage == Stage.WITHDRAWN
    await store.gateway.accept(again, buyer(), commit("renamed-01"))


async def test_a_custom_proposal_is_never_sent_to_another_buyer(store):
    await shelves(store)
    d = store.distribution
    p = await d.send((await brief(store)).request_id, offer({"line_item_id": "disp", "rate": 17}), ME)
    store.identity.save_buyer(store.identity.buyer("beta").model_copy(update={"sees": "all"}))
    await d.offer_new(store.book.template(p.template_id), ME)
    with pytest.raises(Conflict, match="one buyer's request"):
        await d.issue(p.template_id, [to("buyer", "beta")], ME)
    moved = await d.set_sees("beta", "picked", ME, send=[p.template_id])
    assert moved["sent"] == 0 and "one buyer's request" in moved["problems"][0]["why"]
    assert not d.visible_to(buyer("beta"))


async def test_turning_it_down_while_the_buyer_accepts_books_nothing(store):
    await shelves(store)
    d = store.distribution
    req = await brief(store)
    p = await d.send(req.request_id, offer("disp"), ME)
    look_up, go = store.gateway.accounts.account, asyncio.Event()

    async def slow(who):
        await go.wait()
        return await look_up(who)

    store.gateway.accounts.account = slow
    accepting = asyncio.create_task(store.gateway.accept(p, buyer(), commit("too-late-1")))
    await asyncio.sleep(0)
    await d.close_request(req.request_id, ME, "Sold out")
    go.set()
    with pytest.raises(Conflict, match="now withdrawn"):
        await accepting
    assert not store.book.bookings() and store.book.proposal(p.proposal_id).stage == Stage.WITHDRAWN


# --- its own dates ---------------------------------------------------------------------------


def runs(p, code="disp"):
    allowed = p.line(code).flight.allowed
    return allowed.start.date().isoformat(), allowed.end.date().isoformat()


async def test_a_custom_proposal_runs_on_its_own_dates_at_that_years_price(store):
    line = template_input().line_items[0]
    store.book.library.create(line.model_copy(update={"flight": None}), ME)  # it can run at any time
    price = store.book.library.get("disp").pricing[0].pricing_id
    store.book.library.reprice("disp", {price: {"gross_rate": 30.0, "min_rate": 25.0}}, ME, year=2027)
    d = store.distribution
    req = await brief(store)
    p = await d.send(req.request_id, offer("disp", flight_start="2027-03-01", flight_end="2027-03-31"), ME)
    assert runs(p) == ("2027-03-01", "2027-04-01")  # the end is not included
    assert p.line("disp").price().gross_rate == 30.0
    [seen] = [
        x for x in await d.lines_for(req.request_id, first_day=date(2027, 3, 1)) if x["name"] == "Display"
    ][:1]
    assert (seen["rate"], seen["floor"]) == (30.0, 25.0)
    with pytest.raises(Invalid, match="can run from 2027-03-01 to 2027-03-31"):
        await store.gateway.accept(p, buyer(), commit("dates-0001"))
    in_march = commit("dates-0002").model_copy(
        update={"flight_start": date(2027, 3, 1), "flight_end": date(2027, 3, 31)}
    )
    again = await d.send(req.request_id, offer("disp", flight_end="2027-03-31", replaces=1), ME)
    assert again.version == 2 and again.line("disp").price().gross_rate == 20.0
    await store.gateway.accept(again, buyer(), in_march)


async def test_dates_that_cannot_work_are_refused(store):
    line = template_input().line_items[0].model_dump(mode="json")
    own = {"allowed": {"start": "2027-02-01T00:00:00Z", "end": "2027-03-01T00:00:00Z"}}
    await store.book.shelve(template_input(line_items=[{**line, "flight": own}]), ME)
    req, d = await brief(store), store.distribution
    for dates, why in (
        ({"flight_start": "2027-02-10", "flight_end": "2027-03-10"}, "can run from 2027-02-01 to 2027-02-28"),
        ({"flight_end": "2026-01-10"}, "in the past"),
        ({"flight_end": "2027-02-10", "valid_until": "2027-02-20T00:00:00Z"}, "end by its last day"),
        ({"flight_end": "2027-01-10"}, "last day is before the first"),
    ):
        with pytest.raises(Invalid, match=why):
            await d.send(req.request_id, offer("disp", **dates), ME)
    with pytest.raises(ValueError, match="last day is before the first"):
        offer("disp", flight_start="2027-02-10", flight_end="2027-02-01")
    p = await d.send(req.request_id, offer("disp", flight_start="2027-02-10"), ME)
    assert runs(p) == ("2027-02-10", "2027-03-01")


# --- the same thing sent twice ---------------------------------------------------------------


async def test_a_brief_sent_twice_is_one_request(store, clock):
    d = store.distribution
    first = await brief(store, budget=80_000)
    assert (await brief(store, budget=80_000)).request_id == first.request_id
    assert (await brief(store, budget=90_000)).request_id != first.request_id
    assert (await brief(store, who=buyer("beta"), budget=80_000)).buyer_id == "beta"
    d.ask(first.request_id, "Which cities?", ME)  # once answered, the same words start another
    assert (await brief(store, budget=80_000)).request_id != first.request_id


async def test_a_key_repeats_a_brief_or_a_reply_safely(store):
    d, key = store.distribution, "brief-key-1"
    req = await d.submit_request(buyer(), "CTV", {}, key)
    d.ask(req.request_id, "Which cities?", ME)
    assert (await d.submit_request(buyer(), "CTV", {}, key)).request_id == req.request_id
    with pytest.raises(Conflict, match="already used"):
        await d.submit_request(buyer(), "Radio", {}, key)
    assert (await d.submit_request(buyer(), "CTV", {}, "brief-key-2")).request_id != req.request_id
    for _ in range(2):
        await d.reply(buyer(), req.request_id, "Leeds", key="reply-key-1")
    d.ask(req.request_id, "Anywhere else?", ME)
    await d.reply(buyer(), req.request_id, "Leeds", key="reply-key-1")  # a late retry
    assert [m.text for m in d.request(req.request_id).messages if m.by == "buyer"] == ["CTV", "Leeds"]
    assert turn(store, req) == "buyer"
    for _ in range(2):  # with no key, the same words in a row are one message
        await d.reply(buyer(), req.request_id, "York")
    assert said(store, req).count(("buyer", "reply")) == 2
