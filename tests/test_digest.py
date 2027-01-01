"""record_digest and cost methods as the released 1.0 has them (spec §4.1.5, §5.5.1)."""

from __future__ import annotations

import hashlib
import json

import pytest
from conftest import buyer, template_input, to

from proposal_store.core import pricing
from proposal_store.core.digest import record_digest
from proposal_store.core.reports import _revenue_estimate
from proposal_store.errors import Invalid
from proposal_store.models import Commitment, LineItem

# Written after the deal, or the seller's own assignment list: none of it is in the binding record.
LATER = {
    "linear_tv": {"rotation": [{"creative": "a", "share": 1}]},
    "ooh": {"frames": ["f-1", "f-2"]},
    "print": {"material_reference": {"hub": "duon", "id": "9"}},
}


def test_what_arrives_after_the_deal_does_not_change_the_digest():
    kept = {"linear_tv": {"spot_length": 30}, "ooh": {"sov_share": 0.25}, "print": {}}
    lines = [{"line_item_id": k, "channel": k, k: v} for k, v in kept.items()]
    after = [{**li, li["channel"]: {**li[li["channel"]], **LATER[li["channel"]]}} for li in lines]
    ids = list(kept)
    # Written without the store's own code: sorted keys and no spaces is RFC 8785 for plain ASCII.
    text = json.dumps({"line_items": lines, "proposal_id": "p"}, sort_keys=True, separators=(",", ":"))
    expected = "sha256:" + hashlib.sha256(text.encode()).hexdigest()
    assert record_digest({"proposal_id": "p", "line_items": lines}, ids) == expected
    assert record_digest({"proposal_id": "p", "version": 2, "line_items": after}, ids) == expected
    named = [{**lines[1], "properties": {"selected": ["f-1"]}}]  # frames the buyer chose are properties
    assert record_digest({"line_items": named}, ids) != record_digest({"line_items": lines[1:2]}, ids)


def test_print_inserts_are_priced_per_thousand_copies():
    price = {"cost_method": "per_thousand_copies", "gross_rate": 80, "currency": "USD"}
    line = LineItem.model_validate(
        {"line_item_id": "insert", "channel": "print", "medium": "newspaper", "pricing": [price]}
    )
    method = line.price().cost_method
    assert pricing.units_for_spend(method, 80, 20_000) == 250_000
    assert pricing.spend_for_units(method, 80, 250_000) == 20_000
    assert pricing.UNIT[method] == "copies"


def test_delivery_is_valued_per_thousand_where_the_price_is():
    for method in ("CPM", "vCPM", "per_thousand_copies"):
        assert _revenue_estimate(method, 80, 250_000, 0, 0) == 20_000
    assert _revenue_estimate("CPC", 2, 100, 0, 0) == 200


async def test_a_price_the_line_does_not_have_is_named_as_such(store):
    """§4.1.8 `unknown_pricing_id`, for a commitment and for a quote alike."""
    t = await store.book.shelve(template_input(), "operator:test")
    [p] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
    line = p.line_items[0].line_item_id
    c = Commitment(
        amount=10_000,
        flight_start="2026-12-01",
        flight_end="2026-12-21",
        idempotency_key="pricing-0001",
        line_item_ids=[line],
        cost_methods={line: "nope"},
    )
    with pytest.raises(Invalid) as exc:
        await store.gateway.accept(p, buyer(), c)
    assert exc.value.details == {"reason": "unknown_pricing_id", "unknown": {line: "nope"}}
    assert store.book.proposal(p.proposal_id).booking_id is None
    known = p.line_items[0].pricing[0].pricing_id
    assert store.gateway.price(p, [line], cost_methods={line: known})
