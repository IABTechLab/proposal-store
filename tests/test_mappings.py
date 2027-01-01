"""Each vendor's store ⇄ ad server translations, as plain functions on fixed inputs. A vendor's API
change, or a slip in a table, shows up here before it reaches a booking."""

from __future__ import annotations

from datetime import date

from proposal_store.adapters import BookRequest
from proposal_store.adapters.freewheel import mapping as freewheel
from proposal_store.adapters.gam import mapping as gam
from proposal_store.adapters.opendirect import mapping as opendirect
from proposal_store.adapters.operative import mapping as operative

TARGETING = {
    "geo": {"allowed": ["US"], "blocked": ["CA"]},
    "device": ["desktop", "ctv"],
    "audiences": ["seg-1"],
    "excluded_audiences": ["seg-9"],
    "frequency_cap": {"max": 3, "period": "week"},
}


def request(template: str | None) -> BookRequest:
    return BookRequest(
        idempotency_key="key-12345",
        correlation_id="c",
        proposal_id="prop_1",
        template_name=template,
        buyer_id="alpha",
        buyer_name="Agency Alpha",
        flight_start=date(2026, 12, 1),
        flight_end=date(2026, 12, 31),
        lines=[],
    )


def test_gam():
    assert gam.LINE_ITEM_TYPE["programmatic_guaranteed"] == "SPONSORSHIP"
    assert gam.LINE_ITEM_TYPE["private_auction"] == "PRICE_PRIORITY"
    assert (
        gam.order_name(request("Markets & Money")) == "OpenProposal · Markets & Money · Agency Alpha · prop_1"
    )
    assert gam.order_name(request(None)) == "OpenProposal prop_1 · Agency Alpha"
    assert gam.targeting(TARGETING) == {
        "geoTargeting": {"targetedLocations": {"allowed": ["US"], "blocked": ["CA"]}},
        "technologyTargeting": {"deviceCategories": ["desktop", "ctv"]},
        "audienceSegmentTargeting": {"include": ["seg-1"], "exclude": ["seg-9"]},
        "frequencyCaps": [{"maxImpressions": 3, "timeUnit": "WEEK"}],
    }
    assert gam.targeting({}) == {}
    assert [gam.STATE[s] for s in ("DRAFT", "READY", "DELIVERING", "PAUSED", "COMPLETED", "CANCELED")] == [
        "pending",
        "ready",
        "delivering",
        "paused",
        "completed",
        "failed",
    ]
    assert gam.DEVICE["ctv"] == "Connected TV"
    csv = (
        "Dimension.DATE,Dimension.ORDER_ID,Dimension.LINE_ITEM_ID,Column.AD_SERVER_IMPRESSIONS,"
        "Column.AD_SERVER_CLICKS,Column.AD_SERVER_CPM_AND_CPC_REVENUE\n"
        "2026-12-01,11,22,3200,4,40125000\n"
    )
    assert gam.report_rows(csv) == [
        {
            "order_id": "11",
            "line_item_id": "22",
            "date": date(2026, 12, 1),
            "impressions": 3200,
            "clicks": 4,
            "revenue": 40.13,
        }
    ]
    assert gam.report_rows(csv.split("\n")[0] + "\n") == []


def test_freewheel():
    assert freewheel.DEAL_TYPE == {
        "programmatic_guaranteed": "programmatic_guaranteed",
        "preferred_deal": "preferred_deal",
        "private_auction": "private_auction",
    }
    assert "direct_io" not in freewheel.DEAL_TYPE  # direct-sold: not a Streaming Hub deal
    assert freewheel.state(None, 0) == "pending"
    assert freewheel.state({"status": "ACTIVE"}, 0) == "ready"
    assert freewheel.state({"status": "active"}, 10) == "delivering"
    assert freewheel.state({"status": "PAUSED"}, 10) == "paused"
    assert freewheel.state({"status": "ARCHIVED"}, 10) == "completed"
    assert freewheel.at(date(2026, 12, 1)) == "2026-12-01T00:00:00Z"
    assert freewheel.at(date(2026, 12, 31), end=True) == "2026-12-31T23:59:59Z"
    assert freewheel.targeting(TARGETING) == {
        "geography": {"allowed": ["US"], "blocked": ["CA"]},
        "device_types": ["desktop", "ctv"],
        "audience_segments": {"include": ["seg-1"], "exclude": ["seg-9"]},
        "frequency_cap": {"max": 3, "period": "week"},
    }


def test_operative():
    assert operative.COST_TYPE["FLAT"] == "Flat Fee" and operative.COST_TYPE["CPCV"] == "CPCV"
    assert [
        operative.STATE[s] for s in ("Proposal", "Reserved", "Booked", "Live", "Completed", "Cancelled")
    ] == [
        "pending",
        "pending",
        "ready",
        "delivering",
        "completed",
        "failed",
    ]
    assert operative.targeting(TARGETING) == {
        "geography": {"allowed": ["US"], "blocked": ["CA"]},
        "devices": ["desktop", "ctv"],
        "audiences": {"include": ["seg-1"], "exclude": ["seg-9"]},
        "frequency_cap": {"impressions": 3, "per": "week"},
    }


def test_opendirect():
    assert opendirect.RATE_TYPE == {"CPM": "CPM", "CPC": "CPC", "FLAT": "FlatRate"}  # no CPCV in OpenDirect
    assert opendirect.STATE["InFlight"] == "delivering" and opendirect.STATE["Declined"] == "failed"
    assert opendirect.at(date(2026, 12, 1)) == "2026-12-01T00:00:00Z"
    assert opendirect.targeting(TARGETING) == {
        "geo": {"allowed": ["US"], "blocked": ["CA"]},
        "devicetype": ["desktop", "ctv"],
        "segment": [{"id": "seg-1"}],
        "excludedsegment": [{"id": "seg-9"}],
        "frequencycount": 3,
        "frequencyinterval": "Week",
    }
