"""The core end to end, in process: shelve → issue → counter → accept → book → deliver."""

from __future__ import annotations

import sqlite3

import pytest
from conftest import buyer, template_input, to

from proposal_store.adapters import Account, ExecutionAdapter
from proposal_store.core.convert import convert
from proposal_store.core.hooks import HookContext, Module
from proposal_store.core.lifecycle import replay
from proposal_store.errors import Conflict, Forbidden, Invalid, NotFound
from proposal_store.models import BookingState, Commitment, Counter, Decline, PolicyRule, Principal, Stage


def commit(key: str, amount: float = 50_000, **kw) -> Commitment:
    return Commitment(
        amount=amount, flight_start="2026-12-01", flight_end="2026-12-31", idempotency_key=key, **kw
    )


async def shelve_and_issue(store, *audiences, **issue_kw):
    t = await store.book.shelve(template_input(), "operator:test")
    return t, await store.distribution.issue(
        t.template_id, list(audiences) or [to("buyer", "alpha")], "operator:test", **issue_kw
    )


class TestIssue:
    async def test_each_copy_gets_its_own_opaque_id(self, store):
        t, [a, b] = await shelve_and_issue(store, to("buyer", "alpha"), to("buyer", "beta"))
        assert a.proposal_id != b.proposal_id
        assert t.template_id not in a.proposal_id

    async def test_wire_form_hides_seller_only_fields(self, store):
        _, [p] = await shelve_and_issue(store)
        body = store.distribution.render(p)
        text = str(body)
        for secret in (
            "template_id",
            "inventory_refs",
            "capacity_units",
            "'min_rate'",
            "audience",
            "au-article-mrec",
        ):
            assert secret not in text, secret
        assert body["status"] == "published"
        assert body["line_items"][0]["availability"]["quantity"] == 5_000_000

    async def test_price_is_fixed_at_issue(self, store):
        t, [first] = await shelve_and_issue(store)
        store.book.library.reprice("disp", {"cpm": {"gross_rate": 30.0}}, "operator:test")
        [second] = await store.distribution.issue(t.template_id, [to("buyer", "beta")], "operator:test")
        assert store.book.proposal(first.proposal_id).line("disp").price().gross_rate == 20.0
        assert second.line("disp").price().gross_rate == 30.0

    async def test_subset_of_lines_for_one_route(self, store):
        _, [p] = await shelve_and_issue(store, to("route", "ssp"), line_item_ids=["vid"])
        assert [li.line_item_id for li in p.line_items] == ["vid"]

    async def test_issue_refuses_pending_buyers(self, store):
        store.identity.save_buyer(store.identity.buyer("beta").model_copy(update={"status": "pending"}))
        with pytest.raises(Conflict):
            await shelve_and_issue(store, to("buyer", "beta"))


class TestEntitlement:
    async def test_buyers_only_see_their_own_copies(self, store):
        _, [a, b] = await shelve_and_issue(store, to("buyer", "alpha"), to("buyer", "beta"))
        assert [p.proposal_id for p in store.distribution.visible_to(buyer("alpha"))] == [a.proposal_id]
        with pytest.raises(NotFound):
            store.distribution.get_for(buyer("alpha"), b.proposal_id)


class TestCounter:
    async def test_ask_below_floor_is_countered_at_floor(self, store):
        _, [p] = await shelve_and_issue(store)
        p = await store.gateway.counter(
            p, buyer(), Counter(asks=[{"line_item_id": "disp", "gross_rate": 10}])
        )
        assert p.stage == Stage.OPEN and p.version == 2
        assert p.line("disp").price().agreed_rate == 16.0
        assert [h.action for h in p.negotiation_history] == ["published", "requested", "countered"]

    async def test_ask_inside_the_envelope_is_accepted(self, store):
        _, [p] = await shelve_and_issue(store)
        p = await store.gateway.counter(
            p, buyer(), Counter(asks=[{"line_item_id": "disp", "gross_rate": 18}])
        )
        assert p.line("disp").price().agreed_rate == 18.0
        assert p.negotiation_history[-1].action == "granted"

    async def test_round_limit(self, store):
        _, [p] = await shelve_and_issue(store)
        for _ in range(3):
            p = await store.gateway.counter(
                p, buyer(), Counter(asks=[{"line_item_id": "disp", "gross_rate": 17}])
            )
        with pytest.raises(Conflict, match="limit"):
            await store.gateway.counter(
                p, buyer(), Counter(asks=[{"line_item_id": "disp", "gross_rate": 17}])
            )

    async def test_agent_answers_but_cannot_go_below_floor(self, clock, gam, deals):
        from conftest import add_parties, make_store

        class Greedy:
            name = "greedy"

            async def draft(self, request, templates):
                return None

            async def counter(self, proposal, counter):
                return {"disp": 1.0}

        store = make_store(clock, gam, deals, agent=Greedy())
        add_parties(store)
        _, [p] = await shelve_and_issue(store)
        p = await store.gateway.counter(
            p, buyer(), Counter(asks=[{"line_item_id": "disp", "gross_rate": 17}])
        )
        assert p.line("disp").price().agreed_rate == 16.0


class TestAccept:
    async def test_books_once_and_retries_return_the_original(self, store, gam):
        _, [p] = await shelve_and_issue(store)
        first = await store.gateway.accept(p, buyer(acting_for="volt"), commit("alpha-0001"))
        again = await store.gateway.accept(store.book.proposal(p.proposal_id), buyer(), commit("alpha-0001"))
        assert first.state == BookingState.BOOKED
        assert again.booking_id == first.booking_id
        assert len(gam.orders) == 1
        assert all(bl.deal_id.startswith("OP-") for bl in first.lines)
        assert store.book.proposal(p.proposal_id).stage == Stage.BOOKED

    async def test_second_commitment_on_a_booked_proposal_is_refused(self, store):
        _, [p] = await shelve_and_issue(store)
        await store.gateway.accept(p, buyer(), commit("alpha-0001"))
        with pytest.raises(Conflict):
            await store.gateway.accept(store.book.proposal(p.proposal_id), buyer(), commit("alpha-0002"))

    async def test_copies_share_one_inventory_pool(self, store):
        _, [a, b] = await shelve_and_issue(store, to("buyer", "alpha"), to("buyer", "beta"))
        # 4.5M of 5M display units at $20 CPM = $90,000
        await store.gateway.accept(a, buyer("alpha"), commit("alpha-0001", 90_000, line_item_ids=["disp"]))
        with pytest.raises(Conflict, match="remain"):
            await store.gateway.accept(b, buyer("beta"), commit("beta-0001", 20_000, line_item_ids=["disp"]))
        assert (
            store.gateway.remaining(a.template_id, store.book.template(a.template_id).line_items[0])
            == 500_000
        )

    async def test_over_threshold_waits_for_a_person(self, store, gam):
        _, [p] = await shelve_and_issue(store)
        booking = await store.gateway.accept(p, buyer(), commit("alpha-0001", 150_000))
        assert booking.state == BookingState.PENDING_APPROVAL
        assert store.book.proposal(p.proposal_id).stage == Stage.APPROVAL
        assert not gam.orders
        booking = await store.gateway.approve(booking.booking_id, "operator:finance")
        assert booking.state == BookingState.BOOKED and booking.approved_by == "operator:finance"
        assert len(gam.orders) == 1

    async def test_rejected_booking_releases_inventory(self, store):
        t, [p] = await shelve_and_issue(store)
        booking = await store.gateway.accept(p, buyer(), commit("alpha-0001", 150_000))
        await store.gateway.reject(booking.booking_id, "operator:finance", "rate too low")
        assert store.book.proposal(p.proposal_id).stage == Stage.WITHDRAWN
        assert store.book.used_units(t.template_id, "disp") == 0

    async def test_no_msa_no_booking(self, store):
        store.accounts.set("alpha", Account(msa_signed=False))
        _, [p] = await shelve_and_issue(store)
        with pytest.raises(Forbidden, match="MSA"):
            await store.gateway.accept(p, buyer(), commit("alpha-0001"))

    async def test_credit_is_checked_and_charged(self, store):
        store.accounts.set("alpha", Account(msa_signed=True, credit_limit=60_000))
        _, [p, q] = await shelve_and_issue(store, to("buyer", "alpha"), to("buyer", "alpha"))
        await store.gateway.accept(p, buyer(), commit("alpha-0001", 50_000))
        with pytest.raises(Forbidden, match="credit"):
            await store.gateway.accept(q, buyer(), commit("alpha-0002", 20_000))

    async def test_bounds_and_min_spend(self, store):
        _, [p] = await shelve_and_issue(store)
        with pytest.raises(Invalid, match="minimum budget"):
            await store.gateway.accept(p, buyer(), commit("alpha-0001", 500, line_item_ids=["disp"]))

    async def test_market_policy_blocks_a_category(self, store):
        store.gateway.save_policy(PolicyRule(rule_id="ut", market="US-UT", blocked_categories=["alcohol"]))
        _, [p] = await shelve_and_issue(store)
        with pytest.raises(Invalid) as exc:
            await store.gateway.accept(
                p, buyer(), commit("alpha-0001", category="alcohol", line_item_ids=["disp"])
            )
        assert "US-UT" in str(exc.value.details)

    async def test_expired_offer_cannot_be_accepted(self, store, clock):
        _, [p] = await shelve_and_issue(store)
        clock.set("2027-02-01T00:00:00+00:00")
        p = store.book.proposal(p.proposal_id)
        assert p.stage == Stage.EXPIRED and p.status == "expired"
        with pytest.raises(Conflict):
            await store.gateway.accept(p, buyer(), commit("alpha-0001"))

    async def test_adapter_failure_fails_the_booking_and_a_new_key_retries(self, store, gam):
        _, [p] = await shelve_and_issue(store)
        real = gam.create_order

        async def down(order):
            raise RuntimeError("GAM is down")

        gam.create_order = down
        failed = await store.gateway.accept(p, buyer(), commit("alpha-0001"))
        assert failed.state == BookingState.FAILED and "GAM is down" in failed.error
        assert store.book.proposal(p.proposal_id).stage == Stage.FAILED
        gam.create_order = real
        ok = await store.gateway.accept(store.book.proposal(p.proposal_id), buyer(), commit("alpha-0002"))
        assert ok.state == BookingState.BOOKED

    async def test_decline(self, store):
        _, [p] = await shelve_and_issue(store)
        p = await store.gateway.decline(p, buyer(), Decline(reason="not this quarter"))
        assert p.stage == Stage.DECLINED and p.status == "withdrawn"


class TestRoutesAndDelivery:
    async def test_route_publish_and_deal_sync(self, store, deals):
        _, [p] = await shelve_and_issue(store, to("route", "ssp"))
        assert deals.outbox[0]["path"] == "/openproposal/v1/proposals"
        assert "template_id" not in str(deals.outbox[0]["body"])
        route = Principal(kind="route", id="ssp")
        booking = await store.gateway.accept(store.book.proposal(p.proposal_id), route, commit("ssp-000001"))
        synced = [o for o in deals.outbox if o["path"] == "/deals"]
        assert {o["body"]["id"] for o in synced} == {bl.deal_id for bl in booking.lines}

    async def test_delivery_moves_booked_to_live(self, store, clock):
        _, [p] = await shelve_and_issue(store)
        booking = await store.gateway.accept(p, buyer(), commit("alpha-0001"))
        clock.set("2026-12-16T12:00:00+00:00")
        booking = await store.gateway.refresh(booking.booking_id)
        assert all(bl.delivered_units > 0 for bl in booking.lines)
        assert store.book.proposal(p.proposal_id).stage == Stage.LIVE

    async def test_withdraw_tells_the_route(self, store, deals):
        _, [p] = await shelve_and_issue(store, to("route", "ssp"))
        p = await store.distribution.withdraw(p.proposal_id, "operator:test")
        assert p.stage == Stage.WITHDRAWN
        assert deals.outbox[-1]["method"] == "DELETE"


class TestCustomRequests:
    async def test_team_answers_a_request_for_that_buyer_only(self, store):
        t = await store.book.shelve(template_input(), "operator:test")
        req = await store.distribution.submit_request(
            buyer(), "CTV in Texas, December", {"category": "beverages"}
        )
        assert req.status == "open"
        p = await store.distribution.answer(
            req.request_id, t.template_id, "operator:test", ["disp"], {"disp": 17.0}
        )
        assert p.request_id and (p.audience.kind, p.audience.id, p.advertiser) == ("buyer", "alpha", "volt")
        assert "brief_ref" not in store.distribution.render(p)  # gone in 1.0; the request carries it
        assert store.distribution.request(req.request_id).proposal_id == p.proposal_id
        assert store.distribution.request(req.request_id).status == "drafted"

    async def test_draft_below_floor_is_refused(self, store):
        t = await store.book.shelve(template_input(), "operator:test")
        req = await store.distribution.submit_request(buyer(), "cheap please", {})
        with pytest.raises(Invalid, match="checks"):
            await store.distribution.answer(
                req.request_id, t.template_id, "operator:test", ["disp"], {"disp": 9.0}
            )


class TestModulesAndAudit:
    async def test_module_runs_at_its_hook(self, clock, gam, deals):
        from conftest import add_parties, make_store

        class Tagger(Module):
            name = "tagger"

            def on_issue(self, proposal, ctx: HookContext):
                said = f"{proposal.description} off:{ctx.discount:g}"
                return proposal.model_copy(update={"description": said})

        store = make_store(clock, gam, deals, modules=[Tagger()])
        add_parties(store)
        _, [p] = await shelve_and_issue(store)
        assert "off:0" in p.description

    async def test_event_log_is_append_only_and_explains_the_stage(self, store):
        _, [p] = await shelve_and_issue(store)
        await store.gateway.counter(p, buyer(), Counter(asks=[{"line_item_id": "disp", "gross_rate": 17}]))
        await store.gateway.accept(store.book.proposal(p.proposal_id), buyer(), commit("alpha-0001"))
        events = store.book.events(p.proposal_id)
        assert (
            replay(e.kind for e in events if not e.kind.startswith(("route.", "deal.")))
            == store.book.proposal(p.proposal_id).stage
        )
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            store.storage._db.execute("DELETE FROM events")
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            store.storage._db.execute("UPDATE events SET kind = 'x'")

    async def test_store_runs_with_no_agent_and_no_modules(self, store):
        _, [p] = await shelve_and_issue(store)
        assert (await store.gateway.accept(p, buyer(), commit("alpha-0001"))).state == BookingState.BOOKED


class TestConformance:
    async def test_sandbox_gam_passes(self, gam):
        from proposal_store.adapters import GamAdapter
        from proposal_store.testing import check_execution_adapter

        assert await check_execution_adapter(GamAdapter(gam)) == []

    async def test_a_non_idempotent_adapter_fails(self):
        from proposal_store.adapters.base import BookedRef, InventoryUnit
        from proposal_store.testing import check_execution_adapter

        class Sloppy(ExecutionAdapter):
            n = 0

            async def source(self):
                return [InventoryUnit(id="u", name="U", channel="display")]

            async def book(self, request):
                self.n += 1
                return [
                    BookedRef(
                        line_item_id="li-1",
                        deal_id=f"OP-CONFORMANCE-{self.n}",
                        external_references=[{"id": str(self.n)}],
                    )
                ]

            async def status(self, booking):
                return []

        problems = await check_execution_adapter(Sloppy())
        assert any("same idempotency_key" in p for p in problems)
        assert any("status()" in p for p in problems)


class TestUpgradingStoredRecords:
    async def test_reads_records_saved_before_pricing_became_an_array(self, store):
        t, [p] = await shelve_and_issue(store)
        booking = await store.gateway.accept(p, buyer(), commit("alpha-0001"))

        # Rewrite them the way store 0.1.0 saved them: pricing as one object, no composition fields.
        def old(li):
            return {**li, "pricing": li["pricing"][0]}

        tpl = store.storage.get("templates", t.template_id)
        store.storage.put(
            "templates",
            t.template_id,
            {**tpl, "line_items": [old(li.model_dump(mode="json")) for li in t.line_items]},
        )
        for name in ("line_items", "rates"):
            for body in store.storage.list(name):
                store.storage.delete(name, body["line_item_id"])
        convert(store.storage, store.clock)
        prop = store.storage.get("proposals", p.proposal_id)
        prop.pop("assent")
        store.storage.put(
            "proposals", p.proposal_id, {**prop, "line_items": [old(li) for li in prop["line_items"]]}
        )
        bk = store.storage.get("bookings", booking.booking_id)
        drop = ("cost_method", "fees", "selections", "settings", "addressable_scale")
        bk["lines"] = [{k: v for k, v in line.items() if k not in drop} for line in bk["lines"]]
        store.storage.put("bookings", booking.booking_id, bk)

        body = store.distribution.render(store.book.proposal(p.proposal_id))
        assert isinstance(body["line_items"][0]["pricing"], list)
        assert body["line_items"][0]["commitment"]["derived"]["units"] == booking.lines[0].units
        assert store.book.template(t.template_id).line_items[0].price().gross_rate == 20.0
