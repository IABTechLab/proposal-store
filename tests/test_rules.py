"""Pure rules: lifecycle transitions, money arithmetic, floor matching, identity."""

from __future__ import annotations

from datetime import date

import pytest

from proposal_store.core import pricing
from proposal_store.core.identity import hash_key
from proposal_store.core.lifecycle import TRANSITIONS, advance, replay
from proposal_store.core.rates import less
from proposal_store.errors import Conflict, Unauthorized
from proposal_store.models import Buyer, Commitment, LineItem, Stage


def line(rate: float = 20.0, floor: float | None = 16.0, method: str = "CPM") -> LineItem:
    return LineItem.model_validate(
        {
            "line_item_id": "l",
            "name": "L",
            "channel": "display",
            "pricing": [{"gross_rate": rate, "floor": floor, "cost_method": method}],
        }
    )


class TestLifecycle:
    def test_happy_path_replays_to_live(self):
        kinds = [
            "proposal.issued",
            "proposal.countered",
            "proposal.revised",
            "proposal.accepted",
            "booking.booked",
            "delivery.reported",
        ]
        assert replay(kinds) == Stage.LIVE

    def test_cannot_accept_twice(self):
        stage = replay(["proposal.issued", "proposal.accepted", "booking.booked"])
        with pytest.raises(Conflict):
            advance(stage, "proposal.accepted")

    def test_failed_booking_can_be_accepted_again(self):
        assert (
            advance(replay(["proposal.issued", "proposal.accepted", "booking.failed"]), "proposal.accepted")
            == Stage.APPROVAL
        )

    def test_declined_is_terminal(self):
        stage = replay(["proposal.issued", "proposal.declined"])
        for kind in TRANSITIONS:
            if kind != "proposal.issued":
                with pytest.raises(Conflict):
                    advance(stage, kind)


class TestPricing:
    def test_units_round_down(self):
        assert pricing.units_for_spend("CPM", 21.0, 120_000) == 5_714_285

    def test_even_split_keeps_every_cent(self):
        c = Commitment(
            amount=100.0,
            flight_start=date(2026, 12, 1),
            flight_end=date(2026, 12, 2),
            idempotency_key="k" * 8,
        )
        shares = pricing.split(c.basis, c.amount, c.allocation, ["a", "b", "c"])
        assert shares == {"a": 33.34, "b": 33.33, "c": 33.33}

    def test_allocation_must_add_up(self):
        c = Commitment(
            amount=100.0,
            flight_start=date(2026, 12, 1),
            flight_end=date(2026, 12, 2),
            idempotency_key="k" * 8,
            allocation={"a": 60, "b": 30},
        )
        with pytest.raises(Exception, match="add up"):
            pricing.split(c.basis, c.amount, c.allocation, ["a", "b"])

    @pytest.mark.parametrize(("ask", "expected"), [(10.0, 16.0), (17.5, 17.5), (25.0, 20.0)])
    def test_counter_is_clamped_between_floor_and_rate(self, ask, expected):
        assert pricing.counter_rate(line(), ask) == expected

    def test_a_unit_price_under_a_dollar_is_not_rounded_up(self):
        assert pricing.counter_rate(line(rate=0.035, floor=0.03), 0.01) == 0.03
        assert pricing.counter_rate(line(rate=0.035, floor=0.01), 0.01, None, 10) == 0.0315

    def test_no_floor_means_no_discount(self):
        assert pricing.counter_rate(line(floor=None), 5.0) == 20.0


class TestDiscount:
    @pytest.mark.parametrize(("off", "pays"), [(0, 20.0), (10, 18.0), (12.5, 17.5), (50, 16.0)])
    def test_it_comes_off_the_list_price_and_stops_at_the_floor(self, off, pays):
        assert less(line(), off, None).price().gross_rate == pays

    def test_a_client_can_have_its_own(self, store):
        b = store.identity.buyer("alpha").model_copy(update={"discount": 10, "client_discounts": {"volt": 0}})
        assert (b.discount_for(None), b.discount_for("kite"), b.discount_for("volt")) == (10, 10, 0)

    @pytest.mark.parametrize("off", [-5, 100])
    def test_it_is_a_percent_off(self, store, off):
        whole = store.identity.buyer("alpha").model_dump()
        for bad in ({"discount": off}, {"client_discounts": {"volt": off}}):
            with pytest.raises(ValueError):
                Buyer.model_validate({**whole, **bad})


class TestIdentity:
    def test_revoked_key_is_refused(self, store):
        key = store.identity.mint_key("route", "ssp")
        assert store.identity.authenticate({"authorization": f"Bearer {key}"}).id == "ssp"
        store.identity.revoke_key(key[:12])
        with pytest.raises(Unauthorized):
            store.identity.authenticate({"authorization": f"Bearer {key}"})

    def test_a_buyer_has_no_key(self, store):
        with pytest.raises(ValueError):
            store.identity.mint_key("buyer", "alpha")

    def test_a_key_made_for_a_buyer_before_passports_stops_working(self, store):
        key = "ps_b_from-before"
        row = {"key_hash": hash_key(key), "key_prefix": key[:12], "kind": "buyer", "subject": "alpha"}
        store.storage.put_key({**row, "label": None, "created_at": "2026-11-01T00:00:00+00:00"})
        with pytest.raises(Unauthorized, match="Buyer Passport"):
            store.identity.authenticate({"authorization": f"Bearer {key}"})

    def test_a_signed_request_without_a_passport_is_refused(self, store):
        headers = {"op-key-domain": "agency-alpha.example", "op-signature": "c2lnbmVk"}
        with pytest.raises(Unauthorized, match="Buyer Passport"):
            store.identity.authenticate(headers)

    def test_a_buyer_saved_with_a_signing_key_still_opens(self, store):
        saved = {**store.identity.buyer("alpha").model_dump(mode="json"), "public_key": None}
        store.storage.put("buyers", "alpha", saved)
        assert store.identity.buyer("alpha").name == "Agency Alpha"
