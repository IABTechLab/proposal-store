"""Promoting a custom proposal to a template: good custom work becomes shelf inventory."""

from __future__ import annotations

import httpx
import pytest
from conftest import buyer, template_input, to
from test_store import commit

from proposal_store.api import create_app
from proposal_store.core.lifecycle import replay
from proposal_store.errors import Invalid
from proposal_store.models import Counter, CreativeDelivery, Promotion, TemplateInput


async def sold_custom(store, accept=True):
    """A custom proposal for Agency Alpha: answered at 18 on display, countered to 17, booked."""
    t = await store.book.shelve(template_input(), "operator:test")
    req = await store.distribution.submit_request(buyer(), "display and video, December", {})
    p = await store.distribution.answer(req.request_id, t.template_id, "operator:test", None, {"disp": 18.0})
    disp = p.line_items[0].line_item_id
    p = await store.gateway.counter(p, buyer(), Counter(asks=[{"line_item_id": disp, "gross_rate": 17}]))
    if accept:
        await store.gateway.accept(p, buyer(acting_for="volt"), commit("alpha-promo-1"))
    return t, store.book.proposal(p.proposal_id)


def kinds(store, subject):
    return [e.kind for e in store.book.events(subject)]


class TestPromote:
    async def test_the_negotiated_rate_becomes_the_list_rate(self, store):
        source, p = await sold_custom(store)
        t = await store.book.promote(p.proposal_id, "operator:test")
        assert t.template_id != source.template_id and t.source_proposal_id == p.proposal_id
        price = next(li for li in t.line_items if li.line_item_id == "disp").price()
        assert (price.gross_rate, price.min_rate, price.agreed_rate, price.price_valid_until) == (
            17.0,
            16.0,
            None,
            None,
        )
        assert [li.line_item_id for li in t.line_items] == ["disp", "vid"]
        assert t.name == p.name and t.valid_until == p.valid_until

        promoted = store.book.proposal(p.proposal_id)
        assert promoted.promoted_to == [t.template_id] and promoted.stage == p.stage
        [event] = [e for e in store.book.events(t.template_id) if e.kind == "template.promoted"]
        assert event.data == {
            "source_proposal_id": p.proposal_id,
            "pricing": "agreed",
            "stage": "booked",
            "booked_total": 50_000.0,
            "currency": "USD",
        }
        assert "proposal.promoted" in kinds(store, p.proposal_id)
        assert replay(e.kind for e in store.book.events(p.proposal_id)) == promoted.stage

    async def test_the_new_template_sells_to_other_buyers(self, store):
        _, p = await sold_custom(store)
        t = await store.book.promote(p.proposal_id, "operator:test", Promotion(name="Markets, as sold"))
        [copy] = await store.distribution.issue(t.template_id, [to("buyer", "beta")], "operator:test")
        assert copy.request_id is None and copy.name == "Markets, as sold"
        assert copy.line("disp").price().gross_rate == 17.0
        assert copy.line("disp").price().agreed_rate is None  # nothing negotiated with Beta yet

    async def test_shelf_pricing_keeps_the_list_rate(self, store):
        _, p = await sold_custom(store)
        t = await store.book.promote(p.proposal_id, "operator:test", Promotion(pricing="shelf"))
        assert t.line_items[0].price().gross_rate == 20.0

    async def test_choose_lines_and_dates(self, store, clock):
        _, p = await sold_custom(store)
        t = await store.book.promote(
            p.proposal_id,
            "operator:test",
            Promotion(line_item_ids=["vid"], valid_until="2027-06-30T00:00:00Z", description="Video only"),
        )
        assert [li.line_item_id for li in t.line_items] == ["vid"]
        assert t.valid_until.isoformat().startswith("2027-06-30") and t.description == "Video only"
        with pytest.raises(Invalid, match="not on this proposal"):
            await store.book.promote(p.proposal_id, "operator:test", Promotion(line_item_ids=["nope"]))

    async def test_flight_details_stay_behind(self, store):
        _, p = await sold_custom(store)
        delivery = CreativeDelivery(method="tag", due="2026-11-28T23:59:59Z")
        p = p.model_copy(
            update={"line_items": [p.line_items[0].model_copy(update={"creative_delivery": delivery})]}
        )
        store.book.save(p)
        t = await store.book.promote(p.proposal_id, "operator:test")
        assert t.line_items[0].creative_delivery.due is None

    async def test_withdrawn_lines_are_not_promoted(self, store):
        _, p = await sold_custom(store, accept=False)
        await store.distribution.withdraw_line(p.proposal_id, "vid", "operator:test")
        t = await store.book.promote(p.proposal_id, "operator:test")
        assert [li.line_item_id for li in t.line_items] == ["disp"]

    async def test_only_custom_proposals_with_dates_left(self, store, clock):
        t = await store.book.shelve(template_input(), "operator:test")
        [standard] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
        with pytest.raises(Invalid, match="only proposals that answered a brief"):
            await store.book.promote(standard.proposal_id, "operator:test")

        _, p = await sold_custom(store, accept=False)
        clock.set("2027-02-15T00:00:00+00:00")
        with pytest.raises(Invalid, match="new valid_until"):
            await store.book.promote(p.proposal_id, "operator:test")
        later = await store.book.promote(
            p.proposal_id,
            "operator:test",
            Promotion(valid_from="2027-03-01T00:00:00Z", valid_until="2027-06-30T00:00:00Z"),
        )
        assert later.valid_from.isoformat().startswith("2027-03-01")

    async def test_revising_the_template_keeps_where_it_came_from(self, store):
        _, p = await sold_custom(store)
        t = await store.book.promote(p.proposal_id, "operator:test")
        data = TemplateInput.model_validate(t.model_dump(include=set(TemplateInput.model_fields)))
        revised = await store.book.revise_template(
            t.template_id, data.model_copy(update={"name": "Renamed"}), "operator:test"
        )
        assert revised.version == 2 and revised.source_proposal_id == p.proposal_id

    async def test_buyers_never_see_the_promotion(self, store):
        _, p = await sold_custom(store)
        await store.book.promote(p.proposal_id, "operator:test")
        wire = store.distribution.render(store.book.proposal(p.proposal_id))
        assert "promoted_to" not in wire and "template_id" not in wire


class TestCandidates:
    async def test_custom_work_that_sold_biggest_first(self, store):
        _, sold = await sold_custom(store)
        _, unsold = await sold_custom(store, accept=False)
        candidates = store.book.promotion_candidates()
        assert [c["proposal_id"] for c in candidates] == [sold.proposal_id]
        assert candidates[0]["booked_total"] == 50_000.0 and candidates[0]["promoted_to"] == []
        t = await store.book.promote(sold.proposal_id, "operator:test")
        assert store.book.promotion_candidates()[0]["promoted_to"] == [t.template_id]


async def test_promote_over_http(clock, gam, deals, tmp_path):
    from conftest import add_parties, make_store
    from test_api_e2e import mint_operator_key

    db = str(tmp_path / "s.db")
    store = make_store(clock, gam, deals, db=db)
    add_parties(store)
    _, p = await sold_custom(store)
    headers = {"authorization": f"Bearer {mint_operator_key(db)}"}
    transport = httpx.ASGITransport(app=create_app(store))
    async with httpx.AsyncClient(transport=transport, base_url="http://s", headers=headers) as c:
        [cand] = (await c.get("/admin/v1/promotion-candidates")).json()["candidates"]
        assert cand["proposal_id"] == p.proposal_id
        r = await c.post(f"/admin/v1/proposals/{p.proposal_id}/promote", json={"name": "Markets, as sold"})
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["name"] == "Markets, as sold" and body["source_proposal_id"] == p.proposal_id
        r = await c.post(f"/admin/v1/proposals/{p.proposal_id}/promote", json={"pricing": "list"})
        assert r.status_code == 422 and r.json()["error"] == "invalid"
        assert (
            await c.post(f"/admin/v1/proposals/{p.proposal_id}/promote")
        ).status_code == 201  # body optional


class TestSharedInventory:
    """A promoted template sells the same ad-server inventory as its source, so they share one pool."""

    async def test_the_promoted_line_sells_from_the_source_pool(self, store):
        source, p = await sold_custom(store)
        t = await store.book.promote(p.proposal_id, "operator:test")
        assert t.line_items[0].capacity_pool == "disp"
        src_line = source.line_items[0]
        new_line = t.line_items[0]
        left = store.gateway.remaining(source.template_id, src_line)
        assert left < 5_000_000  # the custom deal already used some
        assert store.gateway.remaining(t.template_id, new_line) == left

        [copy] = await store.distribution.issue(t.template_id, [to("buyer", "beta")], "operator:test")
        await store.gateway.accept(copy, buyer("beta"), commit("beta-pool-1", amount=10_000))
        assert (
            store.gateway.remaining(source.template_id, src_line)
            == store.gateway.remaining(t.template_id, new_line)
            < left
        )

    async def test_the_pool_cannot_be_oversold_across_templates(self, store):
        from proposal_store.errors import Conflict

        source, p = await sold_custom(store)
        t = await store.book.promote(p.proposal_id, "operator:test", Promotion(line_item_ids=["disp"]))
        [copy] = await store.distribution.issue(t.template_id, [to("buyer", "beta")], "operator:test")
        with pytest.raises(Conflict, match="units remain"):
            # 80,000 at 17 CPM needs about 4.7M units; the source deal already holds part of the 5M.
            await store.gateway.accept(copy, buyer("beta"), commit("beta-pool-2", amount=80_000))
        # A copy of the source template sees the same shortfall.
        left = store.gateway.remaining(source.template_id, source.line_items[0])
        assert left == store.gateway.remaining(t.template_id, t.line_items[0]) < 80_000 / 17 * 1000

    async def test_pools_must_name_a_line_that_owns_one(self, store):
        source, p = await sold_custom(store)
        t = await store.book.promote(p.proposal_id, "operator:test")
        bad = template_input()
        bad.line_items[0].capacity_pool = "nope"
        with pytest.raises(Invalid) as exc:
            await store.book.shelve(bad, "operator:test")
        assert "not a line item" in exc.value.details["problems"][0]
        chained = template_input()
        chained.line_items[0].capacity_pool = store.book.library.key(t.template_id, "disp")
        with pytest.raises(Invalid) as exc:
            await store.book.shelve(chained, "operator:test")
        assert "owns the pool" in exc.value.details["problems"][0]
        ok = template_input()
        ok.line_items[0].capacity_pool = f"{source.template_id}/disp"
        made = await store.book.shelve(ok, "operator:test")
        assert made.line_items[0].capacity_pool == "disp"  # "template/line" still names the line item

    async def test_buyers_never_see_the_pool(self, store):
        _, p = await sold_custom(store)
        t = await store.book.promote(p.proposal_id, "operator:test")
        [copy] = await store.distribution.issue(t.template_id, [to("buyer", "beta")], "operator:test")
        wire = store.distribution.render(copy)
        assert all("capacity_pool" not in li for li in wire["line_items"])
