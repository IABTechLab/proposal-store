"""Alignment with OpenProposal 1.0: the spec's own examples, and composition (spec §3)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
import yaml
from conftest import buyer, template_input, to

from proposal_store.core.composition import compose
from proposal_store.core.digest import canonical, record_digest
from proposal_store.core.wire import summary
from proposal_store.errors import Conflict, Invalid
from proposal_store.models import (
    Commitment,
    Counter,
    HoldRequest,
    LineItem,
    QuoteRequest,
    SupplyRequest,
    TemplateInput,
    check_line_items,
)

SPEC = Path(__file__).parent / "fixtures" / "spec"
# What the store writes itself when it issues a proposal.
ISSUED = {"proposal_id", "version", "seller", "issued_to", "status", "negotiation_history", "assent"}
LINE = "business-daily-display"
CATALOG = "examplepub/audiences"


def spec_line(name: str) -> dict:
    line = yaml.safe_load((SPEC / f"line-item-{name}.yaml").read_text())
    if name == "audio":  # the example leaves out a key §5.7.5 requires; 1 is AdCOM's Music Service
        line["audio"]["placement"] = {"feed": 1}
    return line


def spec_template(**overrides) -> TemplateInput:
    proposal = yaml.safe_load((SPEC / "proposal.yaml").read_text())
    body = {
        **{k: v for k, v in proposal.items() if k not in ISSUED},
        "line_items": [spec_line(n) for n in ("display", "ctv", "audio")],
        "sold_as": {"mode": "separately"},
    }
    body.update(overrides)
    return TemplateInput.model_validate(body)


def entry(id: str, name: str, scale: int, provenance: str = "first_party", **kw) -> dict:
    return {"id": id, "name": name, "provenance": provenance, "addressable_scale": scale, **kw}


SMB = entry("ep:smb-decision-makers", "SMB decision makers", 1_600_000)
AUTO = entry(
    "ep:auto-intenders",
    "Auto intenders",
    2_400_000,
    "third_party",
    taxonomy_ref={"taxonomy": "iab-audience", "version": "1.1", "id": "1551"},
)


def spec_catalog(store) -> None:
    """The display example pins examplepub/audiences at version 3, so publish versions 1 to 3."""
    for scale in (1_200_000, 1_400_000, SMB["addressable_scale"]):
        store.book.catalog.publish(
            CATALOG,
            [
                {**SMB, "addressable_scale": scale},
                AUTO,
                entry("ep:travellers", "Frequent travellers", 900_000),
            ],
            {"ep:auto-intenders": {"delta_cpm": 5.0}},
        )


async def issue_spec(store, **overrides):
    spec_catalog(store)
    t = await store.book.shelve(spec_template(**overrides), "operator:test")
    [p] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
    return t, p


def commit(key: str, amount: float, lines: list[str], **kw) -> Commitment:
    return Commitment(
        amount=amount,
        flight_start="2026-12-01",
        flight_end="2026-12-21",
        idempotency_key=key,
        line_item_ids=lines,
        **kw,
    )


class TestSpecExamples:
    def test_every_example_loads_as_a_template(self):
        t = spec_template()
        display, ctv, audio = t.line_items
        assert [li.line_item_id for li in t.line_items] == [LINE, "weather-app-ctv", "streaming-audio"]
        assert check_line_items(t.line_items) == []
        assert display.selectable("audiences").max_select == 2
        assert display.selectable("audiences").available_from.model_dump() == {
            "catalog": CATALOG,
            "version": 3,
            "count": 1240,
        }
        assert display.guarantee.metrics[0].measurement == "ias"
        assert audio.medium == "streaming" and display.medium is None
        assert ctv.guarantee.delivery_type == "non_guaranteed"
        assert ctv.get("frequency_cap").allowed["basis"] == "household"
        assert t.case_studies[0].verification["level"] == "third_party_measured"

    def test_derived_and_buyer_fields_are_recomputed_not_trusted(self):
        display = spec_template().line_items[0]
        dumped = display.model_dump(mode="json")
        for derived in ("status", "availability", "external_references"):
            assert derived not in dumped
        assert set(dumped["commitment"]) == {"bounds"}
        assert dumped["audiences"]["selected"] is None and "value" not in dumped["geo"]
        assert display.price().agreed_rate is None  # 32.50 in the example is derived
        assert display.price().net_rate == 20.4  # 24.00 x (1 - 0.15)

    def test_pricing_is_an_array_and_one_object_still_works(self):
        assert len(spec_template().line_items[0].pricing) == 1
        legacy = LineItem.model_validate(
            {"line_item_id": "x", "channel": "display", "pricing": {"gross_rate": 10}}
        )
        assert legacy.price().gross_rate == 10 and legacy.name == "x"

    def test_unknown_fields_are_still_refused(self):
        with pytest.raises(Exception, match="audienses"):
            LineItem.model_validate(
                {"line_item_id": "x", "channel": "display", "pricing": [{"gross_rate": 1}], "audienses": {}}
            )

    async def test_wire_form_carries_the_spec_fields(self, store):
        _, p = await issue_spec(store)
        full = store.distribution.render(p)
        assert full["seller"]["legal_name"] == "Harbor Street Media"
        assert set(full["offer_window"]) == {"start", "end"} and full["assent"] == []
        line = full["line_items"][0]
        derived = {"availability", "external_references"}  # no capacity set; nothing booked
        for field in set(spec_line("display")) - derived:
            assert field in line, field
        assert "min_rate" not in line["pricing"][0]
        assert line["status"] == "published" and "commitment" in line

    async def test_summary_carries_the_spec_summary_fields(self, store):
        _, p = await issue_spec(store)
        body = summary(store.book.proposal(p.proposal_id))
        for field in ("proposal_id", "version", "seller", "status", "description", "offer_window", "sold_as"):
            assert field in body, field
        full = store.distribution.render(p)["line_items"]
        for line, whole in zip(body["line_items"], full, strict=True):
            for field in ("line_item_id", "channel", "properties", "formats", "pricing", "commitment"):
                assert field in line, field
            assert line["guarantee"]["delivery_type"] == whole["guarantee"]["delivery_type"]
            assert [(x["cost_method"], x["gross_rate"]) for x in line["pricing"]] == [
                (x["cost_method"], x["gross_rate"]) for x in whole["pricing"]
            ]
            for price in line["pricing"]:
                assert set(price) <= {"pricing_id", "cost_method", "gross_rate", "agreed_rate", "currency"}
        # §2.2: a field whose options come from a collection names it and does not list them
        assert body["line_items"][0]["audiences"]["available_from"]["catalog"] == CATALOG
        assert "ep:smb-decision-makers" not in str(body)


class TestComposition:
    def display(self) -> LineItem:
        return spec_template().line_items[0]

    def test_spec_worked_example(self):
        # The spec's display example: base 24.00 + 2.00 property + 6.50 audience = 32.50.
        picks = {
            "properties": ["business-daily", "markets-weekly"],
            "audiences": ["ep:smb-decision-makers", "ep:cfo-finance-leaders"],
        }
        c = compose(self.display(), picks)
        assert (c.base_rate, c.agreed_rate, c.problems) == (24.0, 32.5, [])

    def test_unset_selectables_take_included(self):
        c = compose(self.display())
        assert c.agreed_rate == 24.0
        assert c.selections["properties"] == ["business-daily"]
        assert c.selections["reporting"] == ["daily", "final"]

    def test_max_select_and_unknown_options(self):
        three = ["ep:smb-decision-makers", "ep:hnw-investors", "ep:cfo-finance-leaders"]
        assert any("at most 2" in p for p in compose(self.display(), {"audiences": three}).problems)
        unknown = compose(self.display(), {"formats": ["display/160x600"]})
        assert any("display/160x600" in p for p in unknown.problems)

    def test_flat_fees_and_report_feeds(self):
        c = compose(self.display(), {"reporting": ["daily", "logs"]})
        assert (c.agreed_rate, c.fees) == (24.0, 2500.0)

    def test_geo_stays_inside_what_the_line_allows(self):
        # A buyer may send codes or the spec's GeoValue; both are kept as a GeoValue (§5.3.2).
        ny = {"include": [{"type": "region", "values": ["US-NY"]}], "exclude": []}
        assert compose(self.display(), settings={"geo": ["US-NY"]}).settings["geo"] == ny
        assert compose(self.display(), settings={"geo": ny}).settings["geo"] == ny
        assert len(compose(self.display(), settings={"geo": ["US-WA"]}).problems) == 1
        everywhere = compose(self.display()).settings["geo"]["include"]
        assert everywhere == [{"type": "region", "values": ["US-NY", "US-CA", "US-IL", "US-TX"]}]

    @pytest.mark.parametrize(
        ("entry", "ok"),
        [
            ({"type": "region", "values": ["US-UT"]}, True),
            ({"type": "region", "values": ["CA-ON"]}, False),
            ({"type": "metro", "system": "nielsen_dma", "values": ["501"]}, True),
            ({"type": "postal", "country": "US", "values": ["10001"]}, True),
            ({"type": "postal", "country": "CA", "values": ["M5V"]}, False),
        ],
    )
    def test_places_nest_in_their_country(self, entry, ok):
        line = self.display()
        line = line.with_field(
            "geo", line.geo.model_copy(update={"allowed": [{"type": "country", "values": ["US"]}]})
        )
        assert (compose(line, settings={"geo": {"include": [entry]}}).problems == []) is ok

    def test_the_buyer_lowers_a_frequency_cap(self):
        ctv = spec_template().line_items[1]
        cap = compose(ctv, settings={"frequency_cap": 3}).settings["frequency_cap"]
        assert cap == {"basis": "household", "count": 3, "period": "P1D"}
        assert len(compose(ctv, settings={"frequency_cap": {"count": 9}}).problems) == 1
        [week] = compose(ctv, settings={"frequency_cap": {"count": 3, "period": "P7D"}}).problems
        assert "period 'P7D' is not offered" in week

    def test_bare_values_are_seller_set(self):
        line = LineItem.model_validate(
            {
                "line_item_id": "x",
                "channel": "display",
                "pricing": [{"gross_rate": 10}],
                "billing": {"invoice_period": "month"},
                "formats": ["display/300x250"],
            }
        )
        assert any("seller-set" in p for p in compose(line, {"formats": ["display/300x250"]}).problems)

    def test_percentage_delta(self):
        line = LineItem.model_validate(
            {
                "line_item_id": "x",
                "channel": "display",
                "pricing": [{"gross_rate": 20}],
                "exclusivity": {
                    "available": [{"id": "category", "scope": "category"}],
                    "included": [],
                    "pricing": {"category": {"delta_pct": 15}},
                },
            }
        )
        assert compose(line, {"exclusivity": ["category"]}).agreed_rate == 23.0

    def test_cost_method_choice(self):
        line = LineItem.model_validate(
            {
                "line_item_id": "x",
                "channel": "video",
                "pricing": [
                    {"cost_method": "CPM", "gross_rate": 30},
                    {"cost_method": "CPCV", "gross_rate": 0.04},
                ],
            }
        )
        assert compose(line, cost_method="CPCV").agreed_rate == 0.04
        assert compose(line, cost_method="CPC").problems


PICKS = {
    LINE: {
        "properties": ["business-daily", "markets-weekly"],
        "audiences": ["ep:smb-decision-makers", "ep:cfo-finance-leaders"],
    }
}


class TestBookingAComposition:
    async def test_quote_matches_accept_and_reserves_nothing(self, store):
        t, p = await issue_spec(store)
        q = store.gateway.quote(p, QuoteRequest(amount=80_000, line_item_ids=[LINE], selections=PICKS))
        # §5.5.2's example: 80,000 / 32.50 x 1,000
        assert q["lines"][0]["agreed_rate"] == 32.5 and q["lines"][0]["units"] == 2_461_538
        assert store.book.used_units(t.template_id, LINE) == 0
        b = await store.gateway.accept(p, buyer(), commit("spec-0001", 80_000, [LINE], selections=PICKS))
        assert (b.lines[0].agreed_rate, b.lines[0].units) == (32.5, 2_461_538)

    async def test_fees_come_out_of_spend_before_units(self, store):
        _, p = await issue_spec(store)
        logs = {LINE: {"reporting": ["daily", "logs"]}}
        b = await store.gateway.accept(p, buyer(), commit("spec-0002", 60_000, [LINE], selections=logs))
        assert (b.lines[0].fees, b.lines[0].units) == (2_500, 2_395_833)  # (60,000 − 2,500) ÷ 24 CPM

    async def test_spend_must_cover_fees(self, store):
        lines = [spec_line("display")]
        lines[0]["commitment"] = {"bounds": []}
        _, p = await issue_spec(store, line_items=lines)
        logs = {LINE: {"reporting": ["daily", "logs"]}}
        with pytest.raises(Invalid, match="fees"):
            await store.gateway.accept(p, buyer(), commit("spec-0003", 2_000, [LINE], selections=logs))

    @pytest.mark.parametrize(
        ("amount", "problem"),
        [(5_000, "below the minimum"), (505_000, "above the maximum"), (82_000, "not a step of")],
    )
    async def test_the_amount_fits_the_commitment_bounds(self, store, amount, problem):
        _, p = await issue_spec(store)
        with pytest.raises(Invalid, match=problem):
            await store.gateway.accept(p, buyer(), commit("spec-0006", amount, [LINE]))

    async def test_the_flight_fits_what_the_line_allows(self, store):
        _, p = await issue_spec(store)
        late = commit("spec-0007", 30_000, [LINE]).model_copy(update={"flight_end": date(2027, 1, 15)})
        with pytest.raises(Invalid, match="can run from 2026-10-01 to 2026-12-31"):
            await store.gateway.accept(p, buyer(), late)

    async def test_the_commitment_is_in_the_currency_of_the_price(self, store):
        _, p = await issue_spec(store)
        with pytest.raises(Invalid, match="priced in USD, not EUR"):
            await store.gateway.accept(p, buyer(), commit("spec-0008", 30_000, [LINE], currency="EUR"))

    async def test_every_problem_is_reported_at_once(self, store):
        _, p = await issue_spec(store)
        with pytest.raises(Invalid) as exc:
            await store.gateway.accept(
                p,
                buyer(),
                commit(
                    "spec-0004",
                    30_000,
                    [LINE],
                    selections={LINE: {"formats": ["nope"]}},
                    settings={LINE: {"geo": ["US-WA"]}},
                ),
            )
        assert len(exc.value.details["problems"]) == 2

    async def test_committed_line_carries_the_spec_commitment(self, store, gam):
        _, p = await issue_spec(store)
        settings = {LINE: {"geo": ["US-NY"]}}
        await store.gateway.accept(
            p, buyer(), commit("spec-0005", 80_000, [LINE], selections=PICKS, settings=settings)
        )
        line = store.distribution.render(store.book.proposal(p.proposal_id))["line_items"][0]
        assert line["status"] == "agreed" and line["pricing"][0]["agreed_rate"] == 32.5
        assert line["commitment"] == {
            "bounds": [{"unit": "spend", "min": 10_000, "max": 500_000, "step": 5_000, "per": "flight"}],
            "pricing_id": "cpm",
            "basis": "spend",
            "amount": 80_000,
            "currency": "USD",
            "derived": {"spend": 80_000, "units": 2_461_538},
        }
        assert line["audiences"]["selected"] == PICKS[LINE]["audiences"]
        assert line["geo"]["value"]["include"] == [{"type": "region", "values": ["US-NY"]}]
        # an Interval leaves out its end (§2.4): a flight through 21 December ends as the 22nd starts
        assert line["flight"]["value"]["end"] == "2026-12-22T00:00:00+00:00"
        assert {r["reference_type"] for r in line["external_references"]} == {"deal", "order", "line"}
        [gam_line] = gam.line_items.values()
        assert gam_line["targeting"]["geoTargeting"] == {"targetedLocations": ["US-NY"]}

    async def test_the_ad_server_gets_the_frequency_cap_in_its_own_terms(self, store, gam):
        line = spec_line("display")
        line["display"] = {
            "frequency_cap": {"allowed": {"basis": "device", "count": {"max": 5}, "period": "P1D"}}
        }
        _, p = await issue_spec(store, line_items=[line])
        await store.gateway.accept(
            p, buyer(), commit("spec-0009", 30_000, [LINE], settings={LINE: {"frequency_cap": 3}})
        )
        [gam_line] = gam.line_items.values()
        assert gam_line["targeting"]["frequencyCaps"] == [{"maxImpressions": 3, "timeUnit": "DAY"}]

    async def test_a_service_takes_its_own_price_and_the_media_the_rest(self, store, gam):
        build = {
            "line_item_id": "spot",
            "name": "Host-read spot",
            "channel": "service",
            "service": {
                "type": "creative_build",
                "provider": {"domain": "examplepub.example"},
                "deliverable": "report",
                "delivered_by": "P10D",
                "applies_to": [LINE],
            },
            "pricing": [{"cost_method": "FLAT", "gross_rate": 6_000}],
        }
        _, p = await issue_spec(store, line_items=[spec_line("display"), build])
        b = await store.gateway.accept(p, buyer(), commit("spec-0010", 36_000, [LINE, "spot"]))
        assert {bl.line_item_id: bl.amount for bl in b.lines} == {LINE: 30_000, "spot": 6_000}
        assert b.total == 36_000 and len(gam.line_items) == 1  # nothing to traffic for a service
        assert [bl.line_item_id for bl in b.lines if bl.deal_id] == [LINE]  # and no deal to bid on
        await store.reports.refresh()
        assert [r["line_item_id"] for r in store.reports.rows()["rows"]] == [LINE]

    async def test_negotiated_rate_survives_a_reload(self, store):
        _, p = await issue_spec(store)
        await store.gateway.counter(p, buyer(), Counter(asks=[{"line_item_id": LINE, "gross_rate": 22}]))
        line = store.book.proposal(p.proposal_id).line(LINE)
        assert line.price().agreed_rate == 22.0
        # deltas stack on the negotiated base: 22.00 + 2.00 + 6.50
        assert compose(line, PICKS[LINE]).agreed_rate == 30.5

    async def test_sold_out_lines_say_so(self, store):
        t = await store.book.shelve(template_input(), "operator:test")
        [a, b] = await store.distribution.issue(
            t.template_id, [to("buyer", "alpha"), to("buyer", "beta")], "operator:test"
        )
        # All 5M display units at $20 CPM; it waits for approval but holds the units.
        await store.gateway.accept(
            a,
            buyer(),
            Commitment(
                amount=100_000,
                flight_start="2026-12-01",
                flight_end="2026-12-02",
                idempotency_key="soldout-1",
                line_item_ids=["disp"],
            ),
        )
        statuses = {
            li["line_item_id"]: li["status"]
            for li in store.distribution.render(store.book.proposal(b.proposal_id))["line_items"]
        }
        assert statuses == {"disp": "sold_out", "vid": "published"}


class TestRecordDigest:
    """§4.1.5: both sides can work out what was agreed from the Full Representation."""

    async def agreed(self, store, **kw):
        _, p = await issue_spec(store)
        b = await store.gateway.accept(
            p, buyer(), commit("digest-01", 80_000, [LINE], selections=PICKS, **kw)
        )
        return store.book.proposal(p.proposal_id), b

    async def test_the_buyer_can_recompute_it(self, store):
        p, b = await self.agreed(store)
        full = json.loads(json.dumps(store.distribution.render(p)))
        assert [(a["role"], a["version"]) for a in full["assent"]] == [("commitment", 1), ("acceptance", 1)]
        assert {a["record_digest"] for a in full["assent"]} == {record_digest(full, [LINE]), b.record_digest}

    async def test_creative_after_the_agreement_does_not_change_it(self, store):
        p, b = await self.agreed(store)
        asset = {"format_ref": "display/300x250", "url_or_tag": "https://cdn.example/a.html"}
        await store.gateway.supply(p, buyer(), SupplyRequest(lines={LINE: {"assets": [asset]}}))
        full = store.distribution.render(store.book.proposal(p.proposal_id))
        assert full["line_items"][0]["assets"] and record_digest(full, [LINE]) == b.record_digest

    async def test_a_rate_after_the_agreement_would(self, store):
        p, b = await self.agreed(store)
        full = store.distribution.render(p)
        full["line_items"][0]["pricing"][0]["agreed_rate"] = 30.0
        assert record_digest(full, [LINE]) != b.record_digest

    async def test_a_commitment_to_something_else_is_refused(self, store):
        _, p = await issue_spec(store)
        with pytest.raises(Conflict) as exc:
            await store.gateway.accept(
                p, buyer(), commit("digest-02", 80_000, [LINE], record_digest="sha256:" + "0" * 64)
            )
        assert exc.value.details["reason"] == "record_mismatch"
        again = commit("digest-03", 80_000, [LINE], record_digest=exc.value.details["record_digest"])
        assert (await store.gateway.accept(p, buyer(), again)).state == "booked"

    async def test_a_hold_carries_the_digest_its_commitment_will(self, store):
        _, p = await issue_spec(store)
        flight = {"flight_start": "2026-12-01", "flight_end": "2026-12-21"}
        request = HoldRequest(amount=80_000, line_item_ids=[LINE], selections=PICKS, **flight)
        hold = await store.gateway.hold(p, buyer(), request)
        b = await store.gateway.accept(p, buyer(), commit("digest-04", 80_000, [LINE], selections=PICKS))
        assert hold.record_digest == b.record_digest

    @pytest.mark.parametrize(
        ("number", "text"),
        [
            (24.0, "24"),
            (0.7, "0.7"),
            (-0.0, "0"),
            (1e21, "1e+21"),
            (1e-7, "1e-7"),
            (123456789012345680000.0, "123456789012345680000"),
            (0.000001, "0.000001"),
            (1.5e-10, "1.5e-10"),
            (333333333.33333329, "333333333.3333333"),
        ],
    )
    def test_numbers_are_written_as_rfc_8785_does(self, number, text):
        assert canonical(number) == text

    def test_keys_sort_by_utf_16(self):
        assert canonical({"\ufb33": 1, "\U0001f600": 2, "a": [True, None, "é"]}) == (
            '{"a":[true,null,"é"],"\U0001f600":2,"\ufb33":1}'
        )
