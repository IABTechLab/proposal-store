"""Holds (spec §5.1.3), counters on guarantees and creative deadlines, per-line status (spec §5.1)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from conftest import buyer, template_input, to

from proposal_store.core.gateway import _duration
from proposal_store.errors import Conflict, Invalid
from proposal_store.models import (
    Commitment,
    Counter,
    HoldRequest,
    HoldState,
    Principal,
    SoldAs,
    Stage,
    TemplateInput,
)

HOLDABLE = {"available": True, "duration": "P7D"}
GUARANTEE = {
    "delivery_type": "guaranteed",
    "metrics": [{"metric": "viewable_rate", "level": 0.7, "direction": "at_least"}],
}


def with_lines(*changes: dict) -> TemplateInput:
    """The test template with fields changed per line, validated like any seller input."""
    body = template_input().model_dump(mode="json")
    for li, change in zip(body["line_items"], changes, strict=False):
        li.update(change)
    return TemplateInput.model_validate(body)


def holdable_template(**line_overrides):
    return with_lines(
        {
            "hold_terms": HOLDABLE,
            "guarantee": GUARANTEE,
            "creative_delivery": {"method": "tag", "due": "2026-11-25T23:59:59Z"},
            **line_overrides,
        }
    )


async def issue(store, template=None, audiences=None):
    t = await store.book.shelve(template or holdable_template(), "operator:test")
    return t, await store.distribution.issue(
        t.template_id, audiences or [to("buyer", "alpha"), to("buyer", "beta")], "operator:test"
    )


def hold_req(amount: float, lines=("disp",), **kw) -> HoldRequest:
    return HoldRequest(amount=amount, line_item_ids=list(lines), **kw)


def commit(key: str, amount: float, lines=("disp",)) -> Commitment:
    return Commitment(
        amount=amount,
        flight_start="2026-12-01",
        flight_end="2026-12-31",
        idempotency_key=key,
        line_item_ids=list(lines),
    )


def line(store, proposal_id: str, line_id: str) -> dict:
    body = store.distribution.render(store.book.proposal(proposal_id))
    return next(li for li in body["line_items"] if li["line_item_id"] == line_id)


class TestHolds:
    async def test_a_hold_reserves_shared_inventory_until_it_expires(self, store, clock):
        t, [a, b] = await issue(store)
        hold = await store.gateway.hold(a, buyer("alpha"), hold_req(60_000))  # 3M of 5M at $20
        assert hold.state == HoldState.HELD and hold.lines == {"disp": 3_000_000}
        assert hold.hold_expires_at == clock() + timedelta(days=7)
        assert store.gateway.remaining(t.template_id, t.line_items[0]) == 2_000_000
        held = line(store, a.proposal_id, "disp")["hold"]
        assert held["status"] == "held" and held["valid_until"] == hold.hold_expires_at.isoformat()
        assert held["version"] == 1 and held["record_digest"] == hold.record_digest
        with pytest.raises(Conflict, match="remain"):
            await store.gateway.accept(b, buyer("beta"), commit("beta-0001", 50_000))
        clock.set((clock() + timedelta(days=8)).isoformat())
        assert store.book.hold(hold.hold_id).state == HoldState.EXPIRED
        assert store.gateway.remaining(t.template_id, t.line_items[0]) == 5_000_000
        assert line(store, a.proposal_id, "disp")["hold"]["status"] == "expired"

    async def test_the_holder_can_book_what_they_held_and_the_hold_converts(self, store):
        t, [a, _] = await issue(store)
        await store.gateway.hold(a, buyer("alpha"), hold_req(90_000))  # 4.5M
        booking = await store.gateway.accept(a, buyer("alpha"), commit("alpha-0001", 90_000))
        assert booking.lines[0].units == 4_500_000
        [h] = store.book.holds(proposal_id=a.proposal_id)
        assert h.state == HoldState.CONVERTED
        assert store.book.used_units(t.template_id, "disp") == 4_500_000  # counted once, not twice

    async def test_release_frees_the_units(self, store):
        t, [a, _] = await issue(store)
        await store.gateway.hold(a, buyer("alpha"), hold_req(60_000))
        [released] = store.gateway.release_holds(a.proposal_id, "buyer:alpha", "changed plans")
        assert released.state == HoldState.RELEASED and released.reason == "changed plans"
        assert store.gateway.remaining(t.template_id, t.line_items[0]) == 5_000_000

    async def test_only_where_offered(self, store):
        _, [a, _] = await issue(store)
        with pytest.raises(Conflict, match="not offered on vid"):
            await store.gateway.hold(a, buyer(), hold_req(60_000, lines=("disp", "vid")))

    async def test_the_same_request_again_gets_the_same_hold(self, store, clock):
        _, [a, _] = await issue(store)
        first = await store.gateway.hold(a, buyer(), hold_req(20_000))
        clock.set((clock() + timedelta(days=2)).isoformat())
        assert await store.gateway.hold(a, buyer(), hold_req(20_000)) == first  # not extendable: as it stands
        assert len(store.book.holds(proposal_id=a.proposal_id)) == 1

    async def test_a_repeat_extends_a_hold_that_may_be_extended(self, store, clock):
        terms = {**HOLDABLE, "extendable": True, "max_total": "P10D"}
        _, [a, _] = await issue(store, holdable_template(hold_terms=terms))
        first = await store.gateway.hold(a, buyer(), hold_req(20_000))
        start = clock()
        clock.set((start + timedelta(days=2)).isoformat())
        again = await store.gateway.hold(a, buyer(), hold_req(20_000))
        assert (again.hold_id, again.version) == (first.hold_id, first.version)
        assert again.hold_expires_at == start + timedelta(days=9)
        clock.set((start + timedelta(days=8)).isoformat())
        again = await store.gateway.hold(a, buyer(), hold_req(20_000))
        assert again.hold_expires_at == start + timedelta(days=10)  # max_total, from the first grant
        kinds = [e.kind for e in store.book.events(a.proposal_id) if e.kind.startswith("hold.")]
        assert kinds == ["hold.requested", "hold.granted", "hold.extended", "hold.extended"]
        clock.set((start + timedelta(days=11)).isoformat())  # expired: the next request is a new hold
        assert (await store.gateway.hold(a, buyer(), hold_req(20_000))).hold_id != first.hold_id

    async def test_a_hold_released_meanwhile_is_not_brought_back(self, store, clock, monkeypatch):
        """A release runs on another thread. It must not land between reading a hold and extending it, so
        the hold is read inside the write lock."""
        terms = {**HOLDABLE, "extendable": True}
        _, [a, _] = await issue(store, holdable_template(hold_terms=terms))
        await store.gateway.hold(a, buyer(), hold_req(20_000))
        clock.set((clock() + timedelta(days=2)).isoformat())
        holds, locked = store.book.holds, []

        def watched(**where):
            locked.append(store.book.storage._depth > 0)
            return holds(**where)

        monkeypatch.setattr(store.book, "holds", watched)
        await store.gateway.hold(a, buyer(), hold_req(20_000))
        assert locked and all(locked)

    async def test_another_composition_replaces_the_hold_only_if_there_is_room(self, store):
        t, [a, b] = await issue(store)
        first = await store.gateway.hold(a, buyer("alpha"), hold_req(60_000))  # 3M of 5M
        second = await store.gateway.hold(a, buyer("alpha"), hold_req(80_000))  # 4M: its own 3M make room
        assert store.book.hold(first.hold_id).state == HoldState.RELEASED
        assert store.gateway.remaining(t.template_id, t.line_items[0]) == 1_000_000
        with pytest.raises(Conflict, match="only 5,000,000 units") as exc:
            await store.gateway.hold(a, buyer("alpha"), hold_req(120_000))
        assert exc.value.details["reason"] == "unavailable"
        assert store.book.hold(second.hold_id).state == HoldState.HELD  # declined: the current one stands
        assert store.gateway.remaining(t.template_id, t.line_items[0]) == 1_000_000

    async def test_lines_bought_apart_are_held_apart(self, store):
        both = with_lines({"hold_terms": HOLDABLE}, {"hold_terms": HOLDABLE})
        _, [a, _] = await issue(store, both)
        disp = await store.gateway.hold(a, buyer(), hold_req(20_000))
        vid = await store.gateway.hold(a, buyer(), hold_req(20_000, lines=("vid",)))
        assert store.book.hold(disp.hold_id).state == HoldState.HELD
        await store.gateway.accept(a, buyer(), commit("alpha-0001", 20_000))
        states = [store.book.hold(h.hold_id).state for h in (disp, vid)]
        assert states == [HoldState.CONVERTED, HoldState.RELEASED]

    async def test_one_of_two_holds_is_released_alone(self, store):
        both = with_lines({"hold_terms": HOLDABLE}, {"hold_terms": HOLDABLE})
        _, [a, b] = await issue(store, both)
        for p, who in ((a, "alpha"), (b, "beta")):
            disp = await store.gateway.hold(p, buyer(who), hold_req(20_000))
            vid = await store.gateway.hold(p, buyer(who), hold_req(20_000, lines=("vid",)))
            if p is a:
                store.gateway.release_holds(p.proposal_id, "operator:test", hold_id=vid.hold_id)
            else:
                await store.distribution.withdraw_line(p.proposal_id, "vid", "operator:test")
            assert store.book.hold(disp.hold_id).state == HoldState.HELD
            assert store.book.hold(vid.hold_id).state == HoldState.RELEASED

    async def test_a_routed_proposal_carries_no_holds(self, store):
        t = await store.book.shelve(holdable_template(), "operator:test")
        [p] = await store.distribution.issue(t.template_id, [to("route", "ssp")], "operator:test")
        with pytest.raises(Conflict) as exc:
            await store.gateway.hold(p, Principal(kind="route", id="ssp"), hold_req(20_000))
        assert exc.value.details["reason"] == "not_offered"
        assert store.book.holds(proposal_id=p.proposal_id) == []

    async def test_part_of_a_hold_is_not_replaced(self, store):
        _, [a, _] = await issue(store, with_lines({"hold_terms": HOLDABLE}, {"hold_terms": HOLDABLE}))
        await store.gateway.hold(a, buyer(), hold_req(60_000, lines=("disp", "vid")))
        with pytest.raises(Conflict, match="vid is held together"):
            await store.gateway.hold(a, buyer(), hold_req(20_000))

    async def test_a_proposal_sold_whole_is_held_whole(self, store):
        offered = {"hold_terms": HOLDABLE}
        whole = with_lines(offered, offered).model_copy(update={"sold_as": SoldAs(mode="whole")})
        _, [a, _] = await issue(store, whole)
        with pytest.raises(Invalid, match="whole"):
            await store.gateway.hold(a, buyer(), hold_req(20_000))
        hold = await store.gateway.hold(a, buyer(), hold_req(60_000, lines=("disp", "vid")))
        assert hold.scope == "proposal" and set(hold.lines) == {"disp", "vid"}

    async def test_holds_are_priced_on_the_buyers_composition(self, store):
        t = holdable_template(
            activation_route={
                "available": ["publisher_side", "clean_room"],
                "included": ["publisher_side"],
                "pricing": {"clean_room": {"delta_cpm": 5}},
            }
        )
        _, [a, _] = await issue(store, t)
        hold = await store.gateway.hold(
            a, buyer(), hold_req(50_000, selections={"disp": {"activation_route": ["clean_room"]}})
        )
        assert hold.lines == {"disp": 2_000_000}  # $50,000 at $25 CPM

    async def test_declining_or_withdrawing_releases_the_hold(self, store):
        from proposal_store.models import Decline

        _, [a, b] = await issue(store)
        await store.gateway.hold(a, buyer("alpha"), hold_req(20_000))
        await store.gateway.decline(a, buyer("alpha"), Decline())
        assert store.book.holds(proposal_id=a.proposal_id)[0].state == HoldState.RELEASED
        await store.gateway.hold(b, buyer("beta"), hold_req(20_000))
        await store.distribution.withdraw(b.proposal_id, "operator:test")
        assert store.book.holds(proposal_id=b.proposal_id)[0].state == HoldState.RELEASED

    async def test_a_hold_never_outlives_the_offer(self, store, clock):
        clock.set("2027-01-28T00:00:00+00:00")  # offer closes 2027-01-31
        _, [a, _] = await issue(store)
        hold = await store.gateway.hold(a, buyer(), hold_req(20_000))
        assert hold.hold_expires_at == a.valid_until

    @pytest.mark.parametrize(("text", "days"), [("P7D", 7), ("P2W", 14), ("PT48H", 2), ("P1DT12H", 1.5)])
    def test_hold_durations(self, text, days):
        assert _duration(text) == timedelta(days=days)

    def test_bad_duration(self):
        with pytest.raises(Invalid):
            _duration("7 days")


class TestRequestableFields:
    def limits(self, best=0.75, latest="2026-12-01"):
        return holdable_template(
            requestable_limits={
                "committed_metrics": {"viewable_rate": {"best": best}},
                "materials_due_latest": latest,
            }
        )

    async def test_metric_inside_the_limit_is_agreed(self, store):
        _, [a, _] = await issue(store, self.limits())
        p = await store.gateway.counter(
            a, buyer(), Counter(metrics=[{"line_item_id": "disp", "metric": "viewable_rate", "value": 0.72}])
        )
        assert p.line("disp").guarantee.metrics[0].level == 0.72
        # §4.1.8: an ask is `requested`, and the answer that meets it is `granted`
        asked, answered = p.negotiation_history[-2:]
        assert (asked.actor, asked.action, answered.action) == ("buyer", "requested", "granted")
        assert [x.model_dump() for x in answered.paths] == [
            {"line_item_id": "disp", "pointer": "/guarantee/metrics/0/level"}
        ]

    async def test_metric_beyond_the_limit_is_countered_at_the_limit(self, store):
        _, [a, _] = await issue(store, self.limits())
        p = await store.gateway.counter(
            a, buyer(), Counter(metrics=[{"line_item_id": "disp", "metric": "viewable_rate", "value": 0.85}])
        )
        assert p.line("disp").guarantee.metrics[0].level == 0.75
        assert p.negotiation_history[-1].action == "countered"

    async def test_without_a_limit_the_metric_stays(self, store):
        _, [a, _] = await issue(store)
        p = await store.gateway.counter(
            a, buyer(), Counter(metrics=[{"line_item_id": "disp", "metric": "viewable_rate", "value": 0.8}])
        )
        assert p.line("disp").guarantee.metrics[0].level == 0.7

    async def test_unknown_metric_is_refused(self, store):
        _, [a, _] = await issue(store)
        with pytest.raises(Invalid, match="does not commit to completion_rate"):
            await store.gateway.counter(
                a,
                buyer(),
                Counter(metrics=[{"line_item_id": "disp", "metric": "completion_rate", "value": 0.9}]),
            )

    @pytest.mark.parametrize(
        ("asked", "result", "met"),
        [
            ("2026-11-20", "2026-11-20", True),
            ("2026-11-29", "2026-11-29", True),
            ("2026-12-10", "2026-12-01", False),
        ],
    )
    async def test_materials_due(self, store, asked, result, met):
        _, [a, _] = await issue(store, self.limits())
        p = await store.gateway.counter(
            a, buyer(), Counter(materials_due=[{"line_item_id": "disp", "materials_due": asked}])
        )
        assert p.line("disp").creative_delivery.due.date().isoformat() == result
        assert (p.negotiation_history[-1].action == "granted") is met

    async def test_rates_metrics_and_dates_in_one_counter(self, store):
        _, [a, _] = await issue(store, self.limits())
        p = await store.gateway.counter(
            a,
            buyer(),
            Counter(
                asks=[{"line_item_id": "disp", "gross_rate": 18}],
                metrics=[{"line_item_id": "disp", "metric": "viewable_rate", "value": 0.74}],
                materials_due=[{"line_item_id": "disp", "materials_due": "2026-11-28"}],
            ),
        )
        disp = p.line("disp")
        assert (
            disp.price().agreed_rate,
            disp.guarantee.metrics[0].level,
            disp.creative_delivery.due.date().isoformat(),
        ) == (
            18.0,
            0.74,
            "2026-11-28",
        )
        assert p.version == 2 and p.negotiation_history[-1].action == "granted"

    async def test_a_metric_that_is_better_low_is_asked_for_downwards(self, store):
        ivt = {"metric": "ivt_rate", "level": 0.03, "direction": "at_most"}
        t = holdable_template(
            guarantee={"delivery_type": "guaranteed", "metrics": [ivt]},
            requestable_limits={"committed_metrics": {"ivt_rate": {"best": 0.02}}},
        )
        _, [a, b] = await issue(store, t)

        def ask(value):
            return Counter(metrics=[{"line_item_id": "disp", "metric": "ivt_rate", "value": value}])

        p = await store.gateway.counter(a, buyer(), ask(0.025))
        assert p.line("disp").guarantee.metrics[0].level == 0.025
        p = await store.gateway.counter(b, buyer("beta"), ask(0.01))
        assert p.line("disp").guarantee.metrics[0].level == 0.02

    async def test_limits_stay_with_the_seller(self, store):
        _, [a, _] = await issue(store, self.limits())
        assert "requestable_limits" not in str(store.distribution.render(a))

    def test_a_counter_must_ask_for_something(self):
        with pytest.raises(Exception, match="at least one"):
            Counter()


class TestLineStatus:
    async def test_withdrawing_one_line_leaves_the_rest_live(self, store):
        _, [a, _] = await issue(store)
        await store.distribution.withdraw_line(a.proposal_id, "vid", "operator:test")
        assert (
            line(store, a.proposal_id, "disp")["status"],
            line(store, a.proposal_id, "vid")["status"],
        ) == ("published", "withdrawn")
        booking = await store.gateway.accept(
            store.book.proposal(a.proposal_id), buyer(), commit("alpha-0001", 20_000, lines=())
        )
        assert [bl.line_item_id for bl in booking.lines] == ["disp"]  # the default skips withdrawn lines

    async def test_a_withdrawn_line_cannot_be_bought_or_quoted(self, store):
        from proposal_store.models import QuoteRequest

        _, [a, _] = await issue(store)
        a = await store.distribution.withdraw_line(a.proposal_id, "vid", "operator:test")
        with pytest.raises(Invalid) as quoted:
            store.gateway.quote(a, QuoteRequest(line_item_ids=["vid"]))
        with pytest.raises(Invalid) as accepted:
            await store.gateway.accept(a, buyer(), commit("alpha-0001", 20_000, lines=("vid",)))
        for exc in (quoted, accepted):
            assert exc.value.details["problems"] == ["vid has been withdrawn from this proposal"]

    async def test_withdrawing_every_line_withdraws_the_proposal(self, store):
        _, [a, _] = await issue(store)
        await store.distribution.withdraw_line(a.proposal_id, "vid", "operator:test")
        p = await store.distribution.withdraw_line(a.proposal_id, "disp", "operator:test")
        assert p.stage == Stage.WITHDRAWN

    async def test_lines_outside_the_agreed_subset(self, store):
        _, [a, _] = await issue(store)
        await store.gateway.accept(a, buyer(), commit("alpha-0001", 20_000))
        assert (
            line(store, a.proposal_id, "disp")["status"],
            line(store, a.proposal_id, "vid")["status"],
        ) == ("agreed", "withdrawn")

    async def test_lines_waiting_for_approval_are_under_review(self, store):
        _, [a, _] = await issue(store)
        await store.gateway.accept(a, buyer(), commit("alpha-0001", 150_000, lines=("disp", "vid")))
        assert line(store, a.proposal_id, "disp")["status"] == "under_review"

    async def test_a_line_whose_price_lapsed_is_expired_while_the_rest_stays_live(self, store, clock):
        lapses = {
            "pricing": [{"gross_rate": 20.0, "min_rate": 16.0, "price_valid_until": "2026-11-20T00:00:00Z"}]
        }
        _, [a, _] = await issue(store, with_lines(lapses))
        clock.set("2026-11-21T00:00:00+00:00")
        assert (
            line(store, a.proposal_id, "disp")["status"],
            line(store, a.proposal_id, "vid")["status"],
        ) == ("expired", "published")
