"""Line items as records of their own: reuse, shared stock, no silent changes, price, updates, conversion."""

from __future__ import annotations

import httpx
import pytest
from conftest import add_parties, buyer, make_store, template_input, to, unnamed

from proposal_store.api import create_app
from proposal_store.core.convert import BEFORE, convert, discounts
from proposal_store.errors import Conflict, Invalid
from proposal_store.models import Commitment, HoldRequest, LineItem, Stage, TemplateInput

OP = "operator:test"


def commit(key: str, amount: float = 20_000) -> Commitment:
    return Commitment(
        amount=amount,
        flight_start="2026-12-01",
        flight_end="2026-12-21",
        idempotency_key=key,
        line_item_ids=["disp"],
    )


async def holding(store, *ids: str, **fields):
    """A second proposal that names line items that exist."""
    body = template_input(**fields).model_dump(mode="json") | {"line_items": list(ids)}
    filled, refs = store.book.compose(body)
    return await store.book.shelve(TemplateInput.model_validate(filled), OP, refs)


@pytest.fixture
async def two(store):
    first = await store.book.shelve(template_input(), OP)
    return first, await holding(store, "disp", name="Display only")


def rename(store, line_id: str, name: str):
    line = store.book.library.get(line_id)
    return store.book.library.revise(line_id, line.model_copy(update={"name": name}), OP)


class TestReuse:
    async def test_one_line_item_in_two_proposals_changes_in_both(self, store, two):
        a, b = two
        assert len(store.book.library.records()) == 2
        rename(store, "disp", "Front page")
        assert store.book.template(a.template_id).line_items[0].name == "Front page"
        assert store.book.template(b.template_id).line_items[0].name == "Front page"

    async def test_their_stock_is_counted_once(self, store, two):
        a, b = two
        [pa] = await store.distribution.issue(a.template_id, [to("buyer", "alpha")], OP)
        [pb] = await store.distribution.issue(b.template_id, [to("buyer", "beta")], OP)
        await store.gateway.accept(pa, buyer("alpha"), commit("library-01", 60_000))
        assert store.book.used_units(b.template_id, "disp") == 3_000_000
        with pytest.raises(Conflict, match="2,000,000 units remain"):
            await store.gateway.accept(pb, buyer("beta"), commit("library-02", 60_000))

    async def test_a_line_with_a_taken_id_gets_its_own_record_and_stock(self, store):
        a = await store.book.shelve(template_input(), OP)
        b = await store.book.shelve(template_input(), OP)
        assert b.line_items[0].line_item_id == "disp"  # the proposal still knows it by its own id
        assert store.book.library.key(b.template_id, "disp") == "disp-2"
        [p] = await store.distribution.issue(a.template_id, [to("buyer", "alpha")], OP)
        await store.gateway.accept(p, buyer("alpha"), commit("library-03"))
        assert store.book.used_units(a.template_id, "disp") == 1_000_000
        assert store.book.used_units(b.template_id, "disp") == 0

    async def test_a_duplicate_shares_the_stock_and_not_the_terms(self, store, two):
        copy = store.book.library.duplicate("disp", OP)
        rename(store, copy, "For Volt")
        assert copy == "disp-2" and store.book.library.get("disp").name == "Display"
        assert store.book.pool_id("", copy) == "disp"

    async def test_a_proposal_cannot_change_a_line_item(self, store, two):
        a, _ = two
        body = store.book.template(a.template_id).model_dump(include=set(TemplateInput.model_fields))
        body["line_items"][0]["name"] = "Changed here"
        with pytest.raises(Invalid, match="line item of its own"):
            await store.book.revise_template(a.template_id, TemplateInput.model_validate(body), OP)

    async def test_a_line_item_in_use_cannot_be_retired(self, store, two):
        with pytest.raises(Conflict, match="Markets package, Display only"):
            store.book.retire_line("disp", OP)
        for t in two:
            store.book.retire(t.template_id, OP)
        store.book.retire_line("disp", OP)
        with pytest.raises(Conflict, match="retired"):
            await holding(store, "disp")

    async def test_a_sent_line_still_books_after_its_proposal_drops_it(self, store, two):
        a, _ = two
        [p] = await store.distribution.issue(a.template_id, [to("buyer", "alpha")], OP)
        filled, refs = store.book.compose(
            template_input().model_dump(mode="json") | {"line_items": ["vid"]}, a.template_id
        )
        await store.book.revise_template(a.template_id, TemplateInput.model_validate(filled), OP, refs)
        booking = await store.gateway.accept(p, buyer("alpha"), commit("library-04"))
        assert booking.lines[0].line_item_id == "disp"
        assert store.book.used_units(a.template_id, "disp") == 1_000_000

    async def test_the_id_of_a_line_already_sent_is_not_given_to_another(self, store, two):
        a, _ = two
        await store.distribution.issue(a.template_id, [to("buyer", "alpha")], OP)
        filled, refs = store.book.compose(
            {**template_input().model_dump(mode="json"), "line_items": ["vid"]}, a.template_id
        )
        await store.book.revise_template(a.template_id, TemplateInput.model_validate(filled), OP, refs)
        with pytest.raises(Conflict, match="already sent"):
            await store.book.revise_template(a.template_id, template_input(), OP)


class TestPrice:
    async def test_price_is_set_on_the_rate_card_only(self, store, two):
        line = store.book.library.get("disp")
        dearer = line.model_copy(update={"pricing": [line.price().model_copy(update={"gross_rate": 30.0})]})
        with pytest.raises(Invalid, match="rate card"):
            store.book.library.revise("disp", dearer, OP)
        store.book.library.reprice("disp", {"cpm": {"gross_rate": 30.0, "min_rate": 18.0}}, OP)
        for t in two:
            assert store.book.template(t.template_id).line_items[0].price().gross_rate == 30.0
        assert store.book.library.record("disp")["version"] == 1  # its terms did not change
        with pytest.raises(Invalid, match="below its floor"):
            store.book.library.reprice("disp", {"cpm": {"gross_rate": 10.0, "min_rate": 18.0}}, OP)

    async def test_each_partner_pays_the_list_price_less_its_discount(self, store, two):
        a, _ = two
        ssp, alpha = store.distribution.route("ssp"), store.identity.buyer("alpha")
        store.distribution.save_route(ssp.model_copy(update={"discount": 50}))
        store.identity.save_buyer(alpha.model_copy(update={"discount": 5, "client_discounts": {"volt": 10}}))
        [route, volt, direct, beta] = await store.distribution.issue(
            a.template_id, [to("route", "ssp"), to("buyer", "alpha"), unnamed(), to("buyer", "beta")], OP
        )
        rates = [[li.price().gross_rate for li in p.line_items] for p in (route, volt, direct, beta)]
        floors = [li.price().min_rate for li in a.line_items]
        assert rates == [floors, [18.0, 36.0], [19.0, 38.0], [20.0, 40.0]]

    async def test_a_year_has_its_own_prices_until_the_next_that_has(self, store, two):
        lib, this = store.book.library, store.clock().year
        lib.reprice("disp", {"cpm": {"gross_rate": 25.0, "min_rate": 18.0}}, OP, year=this + 1)
        assert lib.get("disp").price().gross_rate == 20.0
        lib.reprice("disp", {"cpm": {"gross_rate": 21.0, "min_rate": 16.0}}, OP)
        card = lib.rate_card("disp")
        assert [card[str(y)]["cpm"]["gross_rate"] for y in (this, this + 1)] == [21.0, 25.0]

        flight = {"allowed": {"start": f"{this + 2}-01-05T00:00:00Z", "end": f"{this + 2}-02-01T00:00:00Z"}}
        later = {**lib.get("disp").model_dump(mode="json"), "flight": flight}
        lib.revise("disp", LineItem.model_validate(later), OP)
        a, _ = two
        assert store.book.template(a.template_id).line_items[0].price().gross_rate == 25.0
        [p] = await store.distribution.issue(a.template_id, [to("buyer", "beta")], OP)
        assert p.line("disp").price().gross_rate == 25.0
        assert lib.rate_card(lib.duplicate("disp", OP)) == card

    async def test_a_unit_price_under_a_cent_is_not_rounded_up(self, store, two):
        store.book.library.reprice("disp", {"cpm": {"gross_rate": 0.035, "min_rate": None}}, OP)
        [p] = await store.distribution.issue(two[1].template_id, [to("buyer", "alpha")], OP)
        assert p.line("disp").price().gross_rate == 0.035


class TestUpdate:
    async def test_a_sent_copy_changes_only_when_it_is_updated(self, store, two):
        a, _ = two
        [p] = await store.distribution.issue(a.template_id, [to("buyer", "alpha")], OP)
        assert not await store.distribution.changed(p)
        rename(store, "disp", "Front page")
        store.book.library.reprice("disp", {"cpm": {"gross_rate": 22.0, "min_rate": 16.0}}, OP)
        kept = store.book.proposal(p.proposal_id)
        assert kept == p and await store.distribution.changed(kept)

        sent = await store.distribution.update(p.proposal_id, OP)
        assert (sent.version, sent.stage, sent.line("disp").name) == (p.version + 1, Stage.OPEN, "Front page")
        assert sent.line("disp").price().gross_rate == 22.0
        assert not await store.distribution.changed(sent)
        wire = store.distribution.render(sent)
        assert {"template_version", "line_versions", "left_out"}.isdisjoint(wire)

    async def test_lines_left_out_or_withdrawn_stay_out(self, store, two):
        a, _ = two
        [p] = await store.distribution.issue(a.template_id, [to("buyer", "alpha")], OP, line_item_ids=["vid"])
        rename(store, "disp", "Not theirs")
        assert not await store.distribution.changed(store.book.proposal(p.proposal_id))
        rename(store, "vid", "Theirs")
        sent = await store.distribution.update(p.proposal_id, OP)
        assert [li.name for li in sent.line_items] == ["Theirs"]

    async def test_a_price_change_alone_counts(self, store, two):
        [p] = await store.distribution.issue(two[0].template_id, [to("buyer", "alpha")], OP)
        alpha = store.identity.buyer("alpha")
        store.identity.save_buyer(alpha.model_copy(update={"discount": 5}))
        assert await store.distribution.changed(p)

    async def test_what_cannot_be_updated(self, store, two):
        a, _ = two
        [route, booked, held] = await store.distribution.issue(
            a.template_id, [to("route", "ssp"), to("buyer", "alpha"), to("buyer", "beta")], OP
        )
        await store.gateway.accept(booked, buyer("alpha"), commit("library-05"))
        rename(store, "disp", "Front page")
        with pytest.raises(Conflict, match="marketplace"):
            await store.distribution.update(route.proposal_id, OP)
        with pytest.raises(Conflict, match="only an open one"):
            await store.distribution.update(booked.proposal_id, OP)
        assert not await store.distribution.changed(store.book.proposal(booked.proposal_id))

    async def test_a_held_proposal_waits(self, store):
        body = template_input().model_dump(mode="json")
        body["line_items"][0]["hold_terms"] = {"available": True, "duration": "P7D"}
        t = await store.book.shelve(TemplateInput.model_validate(body), OP)
        [p] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], OP)
        ask = HoldRequest(
            amount=20_000, flight_start="2026-12-01", flight_end="2026-12-21", line_item_ids=["disp"]
        )
        await store.gateway.hold(p, buyer("alpha"), ask)
        with pytest.raises(Conflict, match="release the hold"):
            await store.distribution.update(p.proposal_id, OP)


def old_shape(store, *templates) -> None:
    """Put templates back the way they were saved before line items had records of their own."""
    for t in templates:
        body = t.model_dump(mode="json")
        for li in body["line_items"]:
            li["capacity_pool"] = li["capacity_pool"] and f"{templates[0].template_id}/{li['capacity_pool']}"
        store.storage.put("templates", t.template_id, body)
    for name in ("line_items", "rates", "line_aliases"):
        for body in store.storage.list(name):
            store.storage.delete(name, body.get("line_item_id") if name != "line_aliases" else body["at"])
    for p in store.storage.list("proposals"):
        for k in ("template_version", "line_versions", "left_out"):
            p.pop(k)
        store.storage.put("proposals", p["proposal_id"], p)


class TestConversion:
    async def test_same_answers_after_as_before(self, store):
        a = await store.book.shelve(template_input(), OP)
        pooled = template_input(name="Pooled").model_dump(mode="json")
        pooled["line_items"][0]["capacity_pool"] = "disp"
        b = await store.book.shelve(TemplateInput.model_validate(pooled), OP)
        [pa] = await store.distribution.issue(a.template_id, [to("buyer", "alpha")], OP)
        [pb] = await store.distribution.issue(b.template_id, [to("buyer", "beta")], OP, line_item_ids=["vid"])
        await store.gateway.accept(pa, buyer("alpha"), commit("library-06"))
        want = [store.distribution.render(store.book.proposal(p.proposal_id)) for p in (pa, pb)]
        old_shape(store, a, b)

        assert convert(store.storage, store.clock)
        assert not convert(store.storage, store.clock)  # once
        assert [store.distribution.render(store.book.proposal(p.proposal_id)) for p in (pa, pb)] == want
        assert store.book.template(a.template_id).line_items == a.line_items
        assert {r["line_item_id"] for r in store.book.library.records()} == {"disp", "vid", "disp-2", "vid-2"}
        for t in (a, b):
            assert store.book.used_units(t.template_id, "disp") == 1_000_000
        assert store.book.used_units(b.template_id, "vid") == 0
        kept = store.book.proposal(pb.proposal_id)
        assert (kept.template_version, kept.line_versions, kept.left_out) == (1, {"vid": 1}, ["disp"])
        assert len(store.storage.list(BEFORE)) == 2

    async def test_rules_name_line_items_and_keep_their_order(self, store):
        a = await store.book.shelve(template_input(), OP)
        t = a.template_id
        for line, tier, floor in (("*", "*", 5.0), ("disp", "gold", 7.0), ("*", "gold", 6.0)):
            rule = {"template_id": t, "line_item_id": line, "tier": tier, "gross_rate": None, "floor": floor}
            store.storage.put("floors", f"{t}:{line}:{tier}", rule)
        assert convert(store.storage, store.clock)
        rules = {f"{r['line_item_id']}:{r['who']}": r["floor"] for r in store.storage.list("floors")}
        assert rules == {
            "disp:*": 5.0,
            "vid:*": 5.0,
            "disp:gold": 7.0,
            "vid:gold": 6.0,
        }


def test_levels_become_discounts(store):
    db = store.storage
    before = store.book.library.create(template_input().line_items[0], OP)
    for who, tier in (("alpha", "preferred"), ("beta", "standard")):
        b = db.get("buyers", who)
        db.put("buyers", who, {k: v for k, v in b.items() if "discount" not in k} | {"tier": tier})
    ssp = db.get("routes", "ssp")
    db.put("routes", "ssp", ssp | {"config": {"tier": "open", "base_url": "https://ssp.example"}})
    db.put("counter_limits", "open", {"tier": "open", "rounds": 2})
    rules = [
        {"line_item_id": "*", "who": "preferred", "percent": -8, "gross_rate": None, "floor": None},
        {"line_item_id": "*", "who": "ssp", "percent": 5, "gross_rate": None, "floor": None},
        {"line_item_id": before, "who": "alpha", "percent": None, "gross_rate": 19.0, "floor": None},
        {"line_item_id": before, "who": "*", "percent": None, "gross_rate": 24.0, "floor": 17.0},
    ]
    for r in rules:
        db.put("floors", f"{r['line_item_id']}:{r['who']}", r)
    assert discounts(db) and not discounts(db)
    assert [store.identity.buyer(x).discount for x in ("alpha", "beta")] == [8, 0]
    route = store.distribution.route("ssp")
    assert (route.discount, route.config) == (0, {"base_url": "https://ssp.example"})
    price = store.book.library.get(before).price()
    assert (price.gross_rate, price.min_rate) == (24.0, 17.0)
    assert not db.list("floors") and not db.list("counter_limits")
    assert len(db.list("before_discounts")) == 9


async def test_over_http(clock, gam, deals, tmp_path):
    from test_api_e2e import mint_operator_key

    db = str(tmp_path / "s.db")
    store = make_store(clock, gam, deals, db=db)
    add_parties(store)
    headers = {"authorization": f"Bearer {mint_operator_key(db)}"}
    transport = httpx.ASGITransport(app=create_app(store))
    async with httpx.AsyncClient(transport=transport, base_url="http://s/admin/v1/", headers=headers) as c:
        entries = [{"id": "cfo", "name": "CFOs"}, {"id": "cto", "name": "CTOs", "buyers": ["alpha"]}]
        r = await c.post(
            "catalog/collections",
            json={"collection": "harbor/people", "entries": entries, "origin": "people.csv"},
        )
        assert r.status_code == 201 and r.json()["origin"] == "people.csv"
        line = template_input().line_items[0].model_dump(mode="json")
        line["audiences"] = {"available_from": {"catalog": "harbor/people", "version": 1}}
        r = await c.post("line-items", json=line)
        assert r.status_code == 201, r.text
        assert (r.json()["line_item_id"], r.json()["remaining_units"]) == ("disp", 5_000_000)

        body = template_input().model_dump(mode="json") | {"line_items": ["disp"]}
        t = (await c.post("templates", json=body)).json()
        assert t["line_items"][0]["library_id"] == "disp"
        bad = await c.post("templates", json={**body, "line_items": ["nope"]})
        assert bad.status_code == 404
        issue = {"audiences": [{"kind": "buyer", "id": "beta", "advertiser": "acme"}]}
        [p] = (await c.post(f"templates/{t['template_id']}/issue", json=issue)).json()["proposals"]

        # An entry's price is the catalog's next version, and the line moves to it.
        r = await c.put("catalog/harbor/people/prices", json={"cfo": {"delta_cpm": 3}})
        assert r.status_code == 200, r.text
        assert (r.json()["version"], r.json()["used_by"][0]["version"]) == (2, 2)
        seen = (await c.get("catalog/harbor/people", params={"reader": "beta"})).json()
        assert [e["id"] for e in seen["entries"]] == ["cfo"] and "cfo" in seen["pricing"]

        r = await c.put(
            "line-items/disp/price", json={"pricing": {"cpm": {"gross_rate": 25, "min_rate": 16}}}
        )
        assert r.status_code == 200, r.text
        assert r.json()["pricing"][0]["gross_rate"] == 25.0
        [copy] = r.json()["sent"]
        assert copy["changed"] and copy["audience"]["id"] == "beta"
        r = await c.post(f"proposals/{p['proposal_id']}/update")
        assert r.status_code == 200 and r.json()["version"] == 2
        assert (await c.get("line-items/disp")).json()["sent"][0]["changed"] is False
        assert (await c.post("line-items/disp/retire")).status_code == 409
        assert (await c.post("line-items/disp/duplicate")).json()["line_item_id"] == "disp-2"
        assert (await c.post("line-items/disp-2/retire")).json()["retired"] is True
