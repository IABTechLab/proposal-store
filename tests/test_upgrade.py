"""Templates, proposals and bookings saved before the store moved to OpenProposal 1.0 still load, as 1.0."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from conftest import buyer, template_input, to
from test_spec import commit

from proposal_store.models import BookedLine, LineItem, Proposal, TemplateInput, seller_declared

OLD = Path(__file__).parent / "fixtures" / "before-1.0"


def old(name: str) -> dict:
    """A line from the old example, less what the store derives and never takes from a file."""
    return seller_declared(yaml.safe_load((OLD / f"{name}.yaml").read_text()))


@pytest.fixture
def display() -> LineItem:
    return LineItem.model_validate(old("line-item-display"))


def test_prices_and_bounds(display):
    price = display.price()
    assert (price.pricing_id, price.gross_rate) == ("cpm", 24.0)
    assert display.spend_bound.min == 10_000
    assert display.transaction_mechanism.available == ["programmatic_guaranteed", "preferred_deal"]


def test_terms_take_their_new_names(display):
    assert display.hold_terms.model_dump(exclude_none=True) == {"available": True, "duration": "P7D"}
    assert display.guarantee.delivery_type == "guaranteed" and display.guarantee.metrics
    assert {o["id"] for o in display.selectable("measurement").available} >= {"seller"}
    assert display.creative_delivery.due is not None


def test_channel_keys_move_under_their_channel():
    ctv = LineItem.model_validate(old("line-item-ctv"))
    assert ctv.profile.serving_mode == "ssai"
    assert ctv.get("frequency_cap").allowed == {"basis": "household", "count": {"max": 4}, "period": "P1D"}


def test_geo_codes_become_entries():
    body = {"line_item_id": "x", "channel": "display", "pricing": {"gross_rate": 1}}
    line = LineItem.model_validate({**body, "geo": {"allowed": ["US", "CA-ON"]}})
    assert line.geo.allowed == [
        {"type": "country", "values": ["US"]},
        {"type": "region", "values": ["CA-ON"]},
    ]


def test_dooh_is_digital_out_of_home():
    line = LineItem.model_validate(
        {"line_item_id": "x", "channel": "dooh", "pricing": {"gross_rate": 18, "floor": 15}}
    )
    assert (line.channel, line.medium, line.price().min_rate) == ("ooh", "digital", 15)


def test_dates_and_notes_on_a_template():
    t = TemplateInput.model_validate(
        {
            "name": "Old",
            "description": "Display.",
            "best_for": ["Retail"],
            "not_suitable_for": ["Alcohol"],
            "seasonality_notes": "Busy in December.",
            "valid_from": "2026-10-01T00:00:00Z",
            "valid_until": "2027-01-31T00:00:00Z",
            "line_items": [{"line_item_id": "x", "channel": "display", "pricing": {"gross_rate": 1}}],
        }
    )
    assert t.offer_window.end.isoformat().startswith("2027-01-31")
    for said in ("Display.", "Retail", "Alcohol", "Busy in December."):
        assert said in t.description


async def test_a_proposal_and_its_booking(store):
    t = await store.book.shelve(template_input(), "operator:test")
    [p] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
    b = await store.gateway.accept(p, buyer(), commit("old-00001", 20_000, ["disp"]))
    body = store.book.proposal(p.proposal_id).model_dump(mode="json")
    del body["seller"], body["offer_window"], body["assent"]
    body |= {
        "seller_id": "reg:harbor",
        "seller_name": "Harbor Street Media",
        "valid_from": "2026-10-01T00:00:00Z",
        "valid_until": "2027-01-31T00:00:00Z",
        "assent": {"buyer": {"party": "alpha"}, "version": 1},
        "negotiation_history": [
            {"version": 1, "actor": "seller", "action": "proposed", "fields_changed": []},
            {"version": 1, "actor": "buyer", "action": "accepted", "fields_changed": []},
        ],
    }
    again = Proposal.model_validate(body)
    assert (again.seller.legal_name, again.seller.registry_id) == ("Harbor Street Media", "reg:harbor")
    assert again.offer_window.start is not None and again.assent == []
    assert again.negotiation_history[0].action == "published"
    store.storage.put("proposals", p.proposal_id, body)
    assert store.distribution.render(again)["status"] == "agreed"

    line = b.lines[0].model_dump(mode="json")
    line["selections"] = {"transaction_mechanism": ["PROGRAMMATIC_GUARANTEED"], "measurement_source": ["ias"]}
    line["settings"] = {"geo": ["US-NY"]}
    booked = BookedLine.model_validate(line)
    assert booked.selections["transaction_mechanism"] == ["programmatic_guaranteed"]
    assert booked.selections["measurement"] == ["ias"]


def test_nulls_saved_for_unset_fields_read_as_unset():
    """A store before 1.0 saved every unset field as null, so a database written by one is full of them."""
    body = {"line_item_id": "x", "channel": "display", "pricing": [{"cost_method": "CPM", "gross_rate": 1}]}
    nulls = dict.fromkeys(("specs", "formats", "measurement_source", "commitment_bounds", "min_spend", "geo"))
    assert LineItem.model_validate({**body, **nulls}) == LineItem.model_validate(body)


def test_a_cap_saved_as_max_reads_as_count():
    """1.0 as released names the most exposures `count` (§5.7.1); the draft before it had `max`."""
    cap = {"allowed": {"max": 5, "min": 2, "period": "P1D", "basis": "device"}, "default": {"max": 4}}
    body = {"line_item_id": "x", "channel": "display", "pricing": {"gross_rate": 1}}
    line = LineItem.model_validate({**body, "display": {"frequency_cap": cap}})
    cap = line.get("frequency_cap")
    assert cap.allowed == {"period": "P1D", "basis": "device", "count": {"min": 2, "max": 5}}
    assert cap.default == {"count": 4}
    booked = {"line_item_id": "x", "amount": 1, "units": 1, "agreed_rate": 1}
    booked = BookedLine.model_validate({**booked, "settings": {"frequency_cap": {"max": 3, "period": "P1D"}}})
    assert booked.settings["frequency_cap"] == {"count": 3, "period": "P1D"}
