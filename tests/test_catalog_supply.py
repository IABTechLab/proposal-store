"""Catalog collections (spec §2.2) and what the buyer supplies after accepting (spec §5.4.4, §5.7.1)."""

from __future__ import annotations

import pytest
from conftest import buyer, template_input, to
from test_spec import AUTO, CATALOG, LINE, SMB, commit, issue_spec, spec_catalog, spec_template

from proposal_store.core.catalog import LEGACY, Catalog
from proposal_store.core.digest import record_digest
from proposal_store.errors import Conflict, Invalid, NotFound
from proposal_store.models import QuoteRequest, SelectRequest, SupplyRequest, TemplateInput

SOURCE = {"catalog": CATALOG, "version": 3}


class TestCatalog:
    def test_a_version_never_changes(self, store):
        cat = store.book.catalog
        v1 = cat.put("audiences", "hs:investors", {"name": "Investors", "addressable_scale": 1})
        v2 = cat.put("audiences", "hs:investors", {"name": "Investors", "addressable_scale": 2})
        v3 = cat.put("audiences", "hs:cfo", {"name": "CFOs"}, {"delta_cpm": 4})
        assert [v.key for v in (v1, v2, v3)] == [f"harbor/audiences@{n}" for n in (1, 2, 3)]
        assert cat.get("harbor/audiences", 1).entries[0]["addressable_scale"] == 1
        assert [e["id"] for e in cat.get("audiences").entries] == ["hs:investors", "hs:cfo"]
        assert [c.key for c in cat.collections()] == ["harbor/audiences@3"]

    def test_bad_collections_are_refused(self, store):
        cat = store.book.catalog
        with pytest.raises(Invalid, match="namespace/collection"):
            cat.publish("a/b/c", [SMB])
        with pytest.raises(Invalid, match="with an id"):
            cat.publish("audiences", [{"name": "no id"}])
        with pytest.raises(Invalid, match="unique"):
            cat.publish("audiences", [SMB, SMB])
        with pytest.raises(Invalid, match="not in the collection"):
            cat.publish("audiences", [SMB], {"hs:other": {"delta_cpm": 1}})
        with pytest.raises(NotFound):
            cat.get("harbor/nothing", 1)

    def test_search_by_taxonomy_provenance_and_scale(self, store):
        spec_catalog(store)
        cat = store.book.catalog
        found = cat.get(CATALOG)

        def ids(**kw):
            return [e["id"] for e in cat.search(found, **kw)[0]]

        assert ids(taxonomy_id="1551") == ids(provenance="third_party") == ["ep:auto-intenders"]
        assert ids(min_scale=1_500_000) == ["ep:smb-decision-makers", "ep:auto-intenders"]
        assert ids(q="decision smb") == ["ep:smb-decision-makers"]
        page, total = cat.search(found, offset=1, limit=1)
        assert ([e["id"] for e in page], total) == (["ep:auto-intenders"], 3)

    @pytest.mark.parametrize(
        ("change", "problem"),
        [
            ({"available_from": {"catalog": CATALOG, "version": 9}}, "version 9 not found"),
            ({"available_from": {"catalog": "examplepub/none", "version": 1}}, "not found"),
            ({"included": ["ep:unheard-of"]}, "ep:unheard-of not in"),
            ({"pricing": {"ep:unheard-of": {"delta_cpm": 1}}}, "ep:unheard-of not in"),
        ],
    )
    async def test_a_template_only_shelves_when_its_collections_exist(self, store, change, problem):
        spec_catalog(store)
        body = spec_template().model_dump(mode="json")
        body["line_items"][0]["audiences"].update(change)
        with pytest.raises(Invalid) as exc:
            await store.book.shelve(TemplateInput.model_validate(body), "operator:test")
        assert problem in str(exc.value.details["problems"])

    async def test_the_line_names_its_collection_and_how_many_it_holds(self, store):
        t, p = await issue_spec(store)
        assert t.line_items[0].audiences.available_from.count == 3  # counted, whatever was declared
        audiences = store.distribution.render(p)["line_items"][0]["audiences"]
        assert audiences["available_from"] == {**SOURCE, "count": 3}
        assert "ep:auto-intenders" not in str(audiences)  # in the collection, not listed on the line

    async def test_a_buyer_searches_it_for_the_line_and_sees_prices(self, store):
        store.book.catalog.put(CATALOG, "x", {"name": "Not in version 3"})
        spec_catalog(store)
        t = await store.book.shelve(spec_template(line_items=[self.priced_line(version=4)]), "operator:test")
        [p] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
        found = store.book.catalog.browse(p, LINE, "audiences", q="intenders")
        assert found["entries"] == [AUTO] and found["version"] == 4
        assert found["pricing"] == {"ep:auto-intenders": {"delta_cpm": 5.0}}
        with pytest.raises(NotFound, match="does not come from a catalog"):
            store.book.catalog.browse(p, LINE, "formats")

    def priced_line(self, version):
        line = spec_template().model_dump(mode="json")["line_items"][0]
        line["audiences"]["available_from"]["version"] = version
        return line

    async def test_an_entry_is_picked_by_id_and_priced(self, store):
        _, p = await issue_spec(store)
        picks = {LINE: {"audiences": ["ep:smb-decision-makers", "ep:auto-intenders"]}}
        q = store.gateway.quote(p, QuoteRequest(line_item_ids=[LINE], selections=picks))
        assert q["lines"][0]["agreed_rate"] == 29.0  # 24.00 + 5.00 from the collection
        picks[LINE]["audiences"] = ["ep:not-there"]
        with pytest.raises(Invalid) as exc:
            store.gateway.quote(p, QuoteRequest(line_item_ids=[LINE], selections=picks))
        assert "ep:not-there" in str(exc.value.details)

    async def test_the_agreed_record_needs_no_lookup(self, store):
        _, p = await issue_spec(store)
        picks = {LINE: {"audiences": ["ep:auto-intenders"]}}
        p = store.gateway.select(p, buyer(), SelectRequest(selections=picks))
        await store.gateway.accept(p, buyer(), commit("cat-0001", 30_000, [LINE], selections=picks))
        stored = store.book.proposal(p.proposal_id)
        assert stored.stage.value == "booked"
        written = {**AUTO, "source": SOURCE}
        assert written in stored.line(LINE).audiences.available
        audiences = store.distribution.render(stored)["line_items"][0]["audiences"]
        assert audiences["selected"] == ["ep:auto-intenders"] and written in audiences["available"]

    async def test_no_buyer_sees_how_an_audience_is_activated(self, store):
        secret = {"id": "hs:a", "name": "A", "provenance": "modeled", "activation": {"ref": "gam-aud-1"}}
        store.book.catalog.publish("audiences", [secret])
        line = template_input().model_dump(mode="json")["line_items"][0]
        line["audiences"] = {
            "available_from": {"catalog": "harbor/audiences", "version": 1},
            "included": ["hs:a"],
        }
        t = await store.book.shelve(template_input(line_items=[line]), "operator:test")
        [p] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
        assert "gam-aud-1" not in str(store.distribution.render(p))
        assert "gam-aud-1" not in str(store.book.catalog.browse(p, "disp", "audiences"))


class TestBefore10:
    """Entries saved one at a time, and lines that name them with catalog_ref."""

    def save(self, store, version: int, scale: int) -> str:
        ref = f"examplepub/audiences/smb@{version}"
        value = {**SMB, "addressable_scale": scale}
        row = {"namespace": "examplepub", "collection": "audiences", "entry_id": "smb", "version": version}
        store.storage.put(LEGACY, ref, {**row, "value": value})
        return ref

    def test_old_entries_become_version_1_of_their_collection(self, store):
        self.save(store, 1, 100)
        self.save(store, 2, 200)
        for _ in range(2):  # a second start changes nothing
            cat = Catalog(store.storage, lambda: "harbor")
        [made] = cat.collections()
        assert made.key == "examplepub/audiences@1"
        assert made.entries == [{**SMB, "addressable_scale": 200}]

    async def test_a_catalog_ref_reads_as_the_entry_it_named(self, store):
        ref = self.save(store, 1, 100)
        body = template_input().model_dump(mode="json")
        body["line_items"][0]["audiences"] = {"available": [{"catalog_ref": ref}], "included": [SMB["id"]]}
        t = await store.book.shelve(TemplateInput.model_validate(body), "operator:test")
        assert t.line_items[0].audiences.available == [{**SMB, "addressable_scale": 100}]
        body["line_items"][0]["audiences"]["available"] = [{"catalog_ref": "examplepub/audiences/no@1"}]
        with pytest.raises(Invalid, match="does not resolve"):
            await store.book.shelve(TemplateInput.model_validate(body), "operator:test")


class TestSupply:
    def supply(self, **line) -> SupplyRequest:
        return SupplyRequest(lines={"business-daily-display": line})

    async def booked(self, store, amount=30_000, **kw):
        line = spec_template().model_dump(mode="json")["line_items"][0]
        line["display"] = {"activation_route": {"available": ["clean_room"], "included": ["clean_room"]}}
        _, p = await issue_spec(store, line_items=[line])
        booking = await store.gateway.accept(
            p, buyer(), commit("sup-0001", amount, ["business-daily-display"], **kw)
        )
        return store.book.proposal(p.proposal_id), booking

    async def test_nothing_to_supply_before_accepting(self, store):
        _, p = await issue_spec(store)
        with pytest.raises(Conflict, match="accept the proposal"):
            await store.gateway.supply(
                p, buyer(), self.supply(assets=[{"format_ref": "display/300x250", "url_or_tag": "https://x"}])
            )

    async def test_creative_must_fit_what_was_bought(self, store):
        p, _ = await self.booked(
            store, selections={"business-daily-display": {"formats": ["display/300x250"]}}
        )
        with pytest.raises(Invalid) as exc:
            await store.gateway.supply(
                p,
                buyer(),
                self.supply(
                    assets=[
                        {"format_ref": "display/728x90", "url_or_tag": "https://cdn.example/a.html"},
                        {
                            "format_ref": "display/300x250",
                            "url_or_tag": "<script src='http://cdn.example/a.js'></script>",
                        },
                    ]
                ),
            )
        problems = exc.value.details["problems"]
        assert any("not a format bought" in x for x in problems) and any("https" in x for x in problems)

    async def test_assets_are_pending_flagged_late_and_replaceable(self, store, clock):
        p, _ = await self.booked(store)
        clock.set("2026-11-27T00:00:00+00:00")  # due P5D before a 1 December start
        b = await store.gateway.supply(
            p,
            buyer(),
            self.supply(
                assets=[
                    {
                        "asset_id": "a1",
                        "format_ref": "display/300x250",
                        "url_or_tag": "https://cdn.example/v1.html",
                    }
                ]
            ),
        )
        [a1] = b.lines[0].assets
        assert (a1.approval_status, a1.late) == ("pending", True)
        b = await store.gateway.supply(
            p,
            buyer(),
            self.supply(
                assets=[
                    {
                        "asset_id": "a1",
                        "format_ref": "display/300x250",
                        "url_or_tag": "https://cdn.example/v2.html",
                    }
                ]
            ),
        )
        assert [a.url_or_tag for a in b.lines[0].assets] == ["https://cdn.example/v2.html"]
        assert b.lines[0].assets[0].revision == 2

    async def test_segments_and_suppression_only_where_the_line_takes_them(self, store):
        p, _ = await self.booked(store)
        b = await store.gateway.supply(
            p,
            buyer(),
            self.supply(
                segments=[{"id": "crm-high-value", "size": 250_000}],
                suppression_list={"source": "crm", "size": 340_000},
            ),
        )
        assert (
            b.lines[0].segments[0].id == "crm-high-value" and b.lines[0].suppression_list["size"] == 340_000
        )
        full = store.distribution.render(store.book.proposal(p.proposal_id))
        assert full["line_items"][0]["display"]["buyer_supplied"] == {
            "segments": [{"id": "crm-high-value", "size": 250_000}],
            "suppression_list": {"source": "crm", "size": 340_000},
        }
        assert record_digest(full, [LINE]) == b.record_digest  # §4.1.5 leaves the buyer's data out
        body = template_input().model_dump(mode="json")  # sold with no clean room or ID partner
        t = await store.book.shelve(TemplateInput.model_validate(body), "operator:test")
        [plain] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
        await store.gateway.accept(plain, buyer(), commit("sup-0002", 20_000, ["disp"]))
        with pytest.raises(Invalid) as exc:
            await store.gateway.supply(
                store.book.proposal(plain.proposal_id),
                buyer(),
                SupplyRequest(lines={"disp": {"segments": [{"id": "s"}], "suppression_list": {}}}),
            )
        assert len(exc.value.details["problems"]) == 2

    async def test_approved_creative_is_trafficked_and_shown(self, store, gam):
        p, booking = await self.booked(store)
        b = await store.gateway.supply(
            p,
            buyer(),
            self.supply(
                assets=[
                    {
                        "asset_id": "a1",
                        "format_ref": "display/300x250",
                        "url_or_tag": "https://cdn.example/a1.html",
                    }
                ]
            ),
        )
        b = await store.gateway.review_asset(booking.booking_id, "a1", True, "operator:traffic")
        [a1] = b.lines[0].assets
        assert a1.approval_status == "approved" and a1.trafficked_at is not None
        [creative] = gam.creatives.values()
        assert creative["snippet"] == "https://cdn.example/a1.html" and len(gam.lica) == 1
        wire = store.distribution.render(store.book.proposal(p.proposal_id))["line_items"][0]["assets"]
        assert wire[0]["approval"]["status"] == "approved" and "ad_server_ref" not in wire[0]
        with pytest.raises(Conflict, match="already approved"):
            await store.gateway.review_asset(booking.booking_id, "a1", False, "operator:traffic")

    async def test_rejected_creative_is_not_trafficked_and_approved_cannot_be_replaced(self, store, gam):
        p, booking = await self.booked(store)
        for aid in ("a1", "a2"):
            await store.gateway.supply(
                p,
                buyer(),
                self.supply(
                    assets=[
                        {
                            "asset_id": aid,
                            "format_ref": "display/300x250",
                            "url_or_tag": f"https://cdn.example/{aid}.html",
                        }
                    ]
                ),
            )
        await store.gateway.review_asset(
            booking.booking_id, "a1", False, "operator:traffic", "logo too small"
        )
        await store.gateway.review_asset(booking.booking_id, "a2", True, "operator:traffic")
        assert [c["externalId"] for c in gam.creatives.values()] == ["a2"]
        with pytest.raises(Invalid) as exc:
            await store.gateway.supply(
                p,
                buyer(),
                self.supply(
                    assets=[
                        {
                            "asset_id": "a2",
                            "format_ref": "display/300x250",
                            "url_or_tag": "https://cdn.example/v2.html",
                        }
                    ]
                ),
            )
        assert exc.value.details["problems"] == [
            "business-daily-display: a2 is already approved; send changes as a new asset"
        ]

    async def test_creative_approved_during_approval_goes_out_when_booked(self, store, gam):
        p, booking = await self.booked(store, amount=150_000)  # over the test threshold: waits for a person
        assert booking.state.value == "pending_approval"
        await store.gateway.supply(
            p,
            buyer(),
            self.supply(
                assets=[
                    {
                        "asset_id": "a1",
                        "format_ref": "display/300x250",
                        "url_or_tag": "https://cdn.example/a1.html",
                    }
                ]
            ),
        )
        await store.gateway.review_asset(booking.booking_id, "a1", True, "operator:traffic")
        assert not gam.creatives
        b = await store.gateway.approve(booking.booking_id, "operator:finance")
        assert b.lines[0].assets[0].trafficked_at is not None and len(gam.creatives) == 1

    async def test_a_traffic_failure_keeps_the_approval(self, store, gam):
        p, booking = await self.booked(store)
        await store.gateway.supply(
            p,
            buyer(),
            self.supply(
                assets=[
                    {
                        "asset_id": "a1",
                        "format_ref": "display/300x250",
                        "url_or_tag": "https://cdn.example/a1.html",
                    }
                ]
            ),
        )

        async def down(creative):
            raise RuntimeError("GAM is down")

        gam.create_creative = down
        b = await store.gateway.review_asset(booking.booking_id, "a1", True, "operator:traffic")
        assert (
            b.lines[0].assets[0].approval_status == "approved" and b.lines[0].assets[0].trafficked_at is None
        )
        assert any(e.kind == "asset.traffic_failed" for e in store.book.events(p.proposal_id))


async def test_conformance_catches_duplicate_creatives():
    from proposal_store.adapters import GamAdapter, SandboxGamTransport
    from proposal_store.testing import check_execution_adapter

    class Duplicating(SandboxGamTransport):
        async def create_creative(self, creative):
            c = {**creative, "id": self._id()}
            self.creatives[c["id"]] = c
            return c

    problems = await check_execution_adapter(GamAdapter(Duplicating()))
    assert problems == ["traffic() with the same asset_id created a second creative"]


async def test_sandbox_gam_keeps_orders_across_a_restart(clock):
    from conftest import add_parties

    from proposal_store import ProposalStore, Settings
    from proposal_store.adapters import SandboxGamTransport

    store = ProposalStore.create(Settings(db_path=":memory:", approval_threshold=None), clock=clock)
    add_parties(store)
    t = await store.book.shelve(template_input(), "operator:test")
    [p] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
    booking = await store.gateway.accept(p, buyer(), commit("restart-01", 20_000, ["disp"]))
    restarted = SandboxGamTransport(clock=clock, storage=store.storage)  # a new process on the same database
    assert await restarted.find_order(booking.idempotency_key)
