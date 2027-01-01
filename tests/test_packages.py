"""Spec §4.1.7 `sold_as` (1.0 draft): how a proposal's line items are bought together.

`mode` whole needs every core line; separately lets core lines go one by one. A line named in an unlock's
`add_ons` is an add-on, committable only when an unlock naming it is met within the same commitment.
`minimum` is the floor for any commitment."""

from __future__ import annotations

import pytest
from conftest import buyer, template_input, to
from pydantic import ValidationError

from proposal_store.errors import Conflict, Invalid
from proposal_store.models import (
    BookingState,
    Commitment,
    HoldRequest,
    Promotion,
    Proposal,
    Template,
    TemplateInput,
)

CTV = {
    "line_item_id": "ctv",
    "name": "CTV",
    "channel": "ctv",
    "pricing": {"gross_rate": 50.0},
    "capacity_units": 5_000_000,
}
# CTV unlocks once the core lines reach $100k together.
SPEND_UNLOCK = {"id": "ctv-100k", "threshold": {"spend": 100_000}, "add_ons": ["ctv"]}


async def issue(store, sold_as=None, add_on=False, holds=False, **template):
    body = template_input().model_dump(mode="json")
    body["sold_as"] = sold_as if sold_as is not None else {"mode": "whole"}
    if add_on:
        body["line_items"].append(CTV)
    if holds:
        for li in body["line_items"]:
            li["hold_terms"] = {"available": True, "duration": "P7D"}
    body.update(template)
    t = await store.book.shelve(TemplateInput.model_validate(body), "operator:test")
    [p] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
    return t, p


def commit(key, amount=60_000, lines=None, **kw) -> Commitment:
    return Commitment(
        amount=amount,
        flight_start="2026-12-01",
        flight_end="2026-12-31",
        idempotency_key=key,
        line_item_ids=lines,
        **kw,
    )


def booked_lines(booking) -> list[str]:
    return [bl.line_item_id for bl in booking.lines]


class TestMode:
    async def test_new_templates_are_sold_whole(self, store):
        body = {k: v for k, v in template_input().model_dump(mode="json").items() if k != "sold_as"}
        t = await store.book.shelve(TemplateInput.model_validate(body), "operator:test")
        assert t.sold_as.mode == "whole"

    def test_templates_saved_before_sold_as_read_as_separately(self):
        body = {**template_input().model_dump(mode="json"), "template_id": "tpl_old"}
        body.pop("sold_as")
        assert Template.model_validate(body).sold_as.mode == "separately"

    async def test_proposals_saved_before_sold_as_read_as_separately(self, store):
        _, p = await issue(store)
        saved = p.model_dump(mode="json")
        saved.pop("sold_as")
        assert Proposal.model_validate(saved).sold_as.mode == "separately"

    async def test_whole_needs_every_core_line(self, store):
        _, p = await issue(store)
        with pytest.raises(Invalid) as exc:
            await store.gateway.accept(p, buyer(), commit("alpha-0001", lines=["disp"]))
        assert exc.value.details["reason"] == "not_committable"
        assert exc.value.details["missing"] == ["vid"]

    async def test_whole_books_every_core_line(self, store):
        _, p = await issue(store)
        booking = await store.gateway.accept(p, buyer(), commit("alpha-0001"))
        assert booking.state == BookingState.BOOKED and booked_lines(booking) == ["disp", "vid"]

    async def test_separately_books_one_core_line(self, store):
        _, p = await issue(store, sold_as={"mode": "separately"})
        booking = await store.gateway.accept(p, buyer(), commit("alpha-0001", lines=["disp"]))
        assert booked_lines(booking) == ["disp"]

    async def test_a_hold_on_a_whole_proposal_covers_every_core_line(self, store):
        _, p = await issue(store, holds=True)
        with pytest.raises(Invalid, match="sold whole"):
            await store.gateway.hold(p, buyer(), HoldRequest(amount=60_000, line_item_ids=["disp"]))
        hold = await store.gateway.hold(p, buyer(), HoldRequest(amount=60_000))
        assert sorted(hold.lines) == ["disp", "vid"]

    async def test_a_core_line_of_a_whole_proposal_is_not_withdrawn_alone(self, store):
        _, p = await issue(store, sold_as={"mode": "whole", "unlocks": [SPEND_UNLOCK]}, add_on=True)
        with pytest.raises(Conflict, match="withdraw the proposal"):
            await store.distribution.withdraw_line(p.proposal_id, "disp", "operator:test")
        after = await store.distribution.withdraw_line(p.proposal_id, "ctv", "operator:test")
        assert after.withdrawn_lines == ["ctv"]


class TestUnlocks:
    async def test_a_line_named_in_add_ons_is_left_out_unless_named(self, store):
        _, p = await issue(store, sold_as={"mode": "whole", "unlocks": [SPEND_UNLOCK]}, add_on=True)
        booking = await store.gateway.accept(p, buyer(), commit("alpha-0001", 150_000))
        assert booked_lines(booking) == ["disp", "vid"]

    async def test_an_add_on_below_its_threshold_is_refused(self, store):
        _, p = await issue(store, sold_as={"mode": "whole", "unlocks": [SPEND_UNLOCK]}, add_on=True)
        # $90k across three lines puts $60k on the core lines, short of $100k.
        with pytest.raises(Invalid) as exc:
            await store.gateway.accept(p, buyer(), commit("alpha-0001", 90_000, ["disp", "vid", "ctv"]))
        assert exc.value.details == {"reason": "not_committable", "add_on": "ctv", "unlocks": ["ctv-100k"]}
        assert "100,000.00 USD spend on the core lines" in exc.value.message

    async def test_an_add_on_whose_threshold_is_met_books(self, store):
        _, p = await issue(store, sold_as={"mode": "whole", "unlocks": [SPEND_UNLOCK]}, add_on=True)
        booking = await store.gateway.accept(
            p, buyer(), commit("alpha-0001", 150_000, ["disp", "vid", "ctv"])
        )
        assert booked_lines(booking) == ["disp", "vid", "ctv"]  # may wait for approval on size

    async def test_lines_one_means_any_core_line(self, store):
        unlock = {"id": "any", "threshold": {"lines": 1}, "add_ons": ["ctv"]}
        _, p = await issue(store, sold_as={"mode": "separately", "unlocks": [unlock]}, add_on=True)
        with pytest.raises(Invalid, match="ctv is an add-on"):
            await store.gateway.accept(p, buyer(), commit("alpha-0001", lines=["ctv"]))
        booking = await store.gateway.accept(p, buyer(), commit("alpha-0002", lines=["vid", "ctv"]))
        assert booked_lines(booking) == ["vid", "ctv"]

    async def test_all_counts_only_the_lines_it_applies_to(self, store):
        unlock = {"id": "with-video", "threshold": {"all": True}, "applies_to": ["vid"], "add_ons": ["ctv"]}
        _, p = await issue(store, sold_as={"mode": "separately", "unlocks": [unlock]}, add_on=True)
        with pytest.raises(Invalid, match="every one of vid"):
            await store.gateway.accept(p, buyer(), commit("alpha-0001", lines=["disp", "ctv"]))
        booking = await store.gateway.accept(p, buyer(), commit("alpha-0002", lines=["vid", "ctv"]))
        assert booked_lines(booking) == ["vid", "ctv"]

    async def test_units_thresholds_count_units(self, store):
        unlock = {"id": "1m", "threshold": {"units": 1_000_000}, "add_ons": ["ctv"]}
        _, p = await issue(store, sold_as={"mode": "whole", "unlocks": [unlock]}, add_on=True)
        # $30k on display at $20 CPM is 1.5M impressions; plus $30k on video at $40 is 750k.
        allocation = {"disp": 30_000, "vid": 30_000, "ctv": 10_000}
        booking = await store.gateway.accept(
            p, buyer(), commit("alpha-0001", 70_000, ["disp", "vid", "ctv"], allocation=allocation)
        )
        assert "ctv" in booked_lines(booking)

    async def test_a_hold_with_an_add_on_needs_its_unlock(self, store):
        _, p = await issue(
            store, sold_as={"mode": "whole", "unlocks": [SPEND_UNLOCK]}, add_on=True, holds=True
        )
        with pytest.raises(Invalid, match="ctv is an add-on"):
            await store.gateway.hold(
                p, buyer(), HoldRequest(amount=90_000, line_item_ids=["disp", "vid", "ctv"])
            )
        hold = await store.gateway.hold(
            p, buyer(), HoldRequest(amount=150_000, line_item_ids=["disp", "vid", "ctv"])
        )
        assert sorted(hold.lines) == ["ctv", "disp", "vid"]


class TestMinimum:
    @pytest.mark.parametrize(
        ("minimum", "ok", "short"),
        [
            ({"spend": 100_000}, commit("alpha-0002", 120_000), commit("alpha-0001", 60_000)),
            ({"lines": 2}, commit("alpha-0002", lines=["disp", "vid"]), commit("alpha-0001", lines=["disp"])),
        ],
    )
    async def test_a_commit_below_the_minimum_is_refused(self, store, minimum, ok, short):
        _, p = await issue(store, sold_as={"mode": "separately", "minimum": minimum})
        with pytest.raises(Invalid) as exc:
            await store.gateway.accept(p, buyer(), short)
        assert exc.value.details["reason"] == "below_minimum"
        assert "minimum commitment" in exc.value.details["problems"][0]
        assert (await store.gateway.accept(p, buyer(), ok)).lines  # not refused


class TestOnTheWire:
    async def test_buyers_read_sold_as_in_full_and_summary(self, store):
        sold_as = {"mode": "whole", "minimum": {"spend": 50_000}, "unlocks": [SPEND_UNLOCK]}
        _, p = await issue(store, sold_as=sold_as, add_on=True)
        expected = {
            "mode": "whole",
            "minimum": {"spend": {"amount": 50_000.0, "currency": "USD"}},
            "unlocks": [
                {
                    "id": "ctv-100k",
                    "threshold": {"spend": {"amount": 100_000.0, "currency": "USD"}},
                    "add_ons": ["ctv"],
                }
            ],
        }
        full = store.distribution.render(p)
        assert full["sold_as"] == expected
        assert store.distribution.render(p, summary=True)["sold_as"] == expected
        assert "min_commitment" not in full and all("role" not in li for li in full["line_items"])

    async def test_a_promoted_proposal_keeps_its_package_on_the_lines_it_keeps(self, store):
        sold_as = {"mode": "whole", "minimum": {"lines": 1}, "unlocks": [SPEND_UNLOCK]}
        t = await store.book.shelve(
            TemplateInput.model_validate(
                {**template_input().model_dump(mode="json"), "sold_as": sold_as}
                | {"line_items": [*template_input().model_dump(mode="json")["line_items"], CTV]}
            ),
            "operator:test",
        )
        req = await store.distribution.submit_request(buyer(), "finance readers", {})
        p = await store.distribution.answer(req.request_id, t.template_id, "operator:test", None, None)
        kept = await store.book.promote(
            p.proposal_id, "operator:test", Promotion(line_item_ids=["disp", "vid"])
        )
        assert kept.sold_as.mode == "whole" and kept.sold_as.minimum.lines == 1
        assert kept.sold_as.unlocks == []  # its only add-on stayed behind


class TestTemplateRules:
    def body(self, **sold_as):
        return {
            **template_input().model_dump(mode="json"),
            "line_items": [*template_input().model_dump(mode="json")["line_items"], CTV],
            "sold_as": {"mode": "whole", **sold_as},
        }

    @pytest.mark.parametrize(
        ("sold_as", "says"),
        [
            (
                {"unlocks": [{"id": "u", "threshold": {"lines": 1}, "add_ons": ["nope"]}]},
                "not in this template",
            ),
            (
                {"unlocks": [{"id": "u", "threshold": {"lines": 1}, "add_ons": ["disp", "vid", "ctv"]}]},
                "at least one core line",
            ),
            ({"unlocks": [{"id": "u", "threshold": {"lines": 1}}]}, "must name add_ons or price_entries"),
            (
                {"unlocks": [{"id": "u", "threshold": {"lines": 1, "spend": 5}, "add_ons": ["ctv"]}]},
                "exactly one",
            ),
            ({"unlocks": [SPEND_UNLOCK, SPEND_UNLOCK]}, "unique"),
            ({"minimum": {}}, "exactly one"),
            ({"price": {"cost_method": "flat", "gross_rate": 100_000}}, "not supported yet"),
            (
                {"unlocks": [{"id": "u", "threshold": {"lines": 1}, "price_entries": ["p1"]}]},
                "not supported yet",
            ),
        ],
    )
    def test_a_template_that_breaks_a_rule_is_refused(self, sold_as, says):
        with pytest.raises(ValidationError, match=says):
            TemplateInput.model_validate(self.body(**sold_as))

    def test_a_bundle_price_is_for_whole_only(self):
        with pytest.raises(ValidationError, match="whole only"):
            TemplateInput.model_validate(
                {**self.body(), "sold_as": {"mode": "separately", "price": {"gross_rate": 1}}}
            )


class TestSellOut:
    """§4.1.7: under whole, sell-out applies to the core lines together."""

    def statuses(self, store, p) -> dict[str, str]:
        body = store.distribution.render(store.book.proposal(p.proposal_id))
        return {li["line_item_id"]: li["status"] for li in body["line_items"]}

    async def two_copies(self, store, **kw):
        t, mine = await issue(store, **kw)
        [other] = await store.distribution.issue(t.template_id, [to("buyer", "beta")], "operator:test")
        return mine, other

    # All 5M display units at $20, and 250k of the 5M video units at $40.
    ALL_DISPLAY = {"amount": 110_000, "allocation": {"disp": 100_000, "vid": 10_000}}

    async def test_core_lines_sold_whole_sell_out_together(self, store):
        mine, other = await self.two_copies(
            store, sold_as={"mode": "whole", "unlocks": [SPEND_UNLOCK]}, add_on=True
        )
        await store.gateway.accept(mine, buyer("alpha"), commit("out-00001", **self.ALL_DISPLAY))
        assert self.statuses(store, other) == {"disp": "sold_out", "vid": "sold_out", "ctv": "published"}
        assert set(self.statuses(store, mine).values()) <= {"agreed", "under_review", "withdrawn"}

    async def test_lines_sold_separately_sell_out_alone(self, store):
        mine, other = await self.two_copies(store, sold_as={"mode": "separately"})
        await store.gateway.accept(mine, buyer("alpha"), commit("out-00002", **self.ALL_DISPLAY))
        assert self.statuses(store, other) == {"disp": "sold_out", "vid": "published"}

    async def test_a_buyers_own_hold_does_not_sell_out_its_copy(self, store, clock):
        """§4.3: a line is not moved to sold_out while a hold on it is held."""
        mine, other = await self.two_copies(store, holds=True)
        await store.gateway.hold(mine, buyer("alpha"), HoldRequest(**self.ALL_DISPLAY))
        assert self.statuses(store, mine) == {"disp": "published", "vid": "published"}
        assert self.statuses(store, other) == {"disp": "sold_out", "vid": "sold_out"}
        await store.gateway.accept(mine, buyer("alpha"), commit("out-00003", **self.ALL_DISPLAY))
