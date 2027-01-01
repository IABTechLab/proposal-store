"""The Audiences and Creatives modules at the book and supply hooks."""

from __future__ import annotations

import pytest
from conftest import add_parties, buyer, template_input, to

from proposal_store import ProposalStore, Settings
from proposal_store.adapters import GamAdapter
from proposal_store.errors import Invalid
from proposal_store.models import Commitment, Principal, SupplyRequest, TemplateInput
from proposal_store.modules import Activation, CreativeRules

AUDIENCES = {
    "available": [
        {
            "id": "hs:investors",
            "name": "Investors",
            "provenance": "first_party",
            "addressable_scale": 4_000_000,
            "activation": {"route": "ad_server", "ref": "gam-aud-1"},
        },
        {"id": "hs:cfo", "name": "CFOs", "provenance": "modeled", "addressable_scale": 600_000},
        {"id": "hs:smb", "name": "SMB", "provenance": "modeled", "addressable_scale": 900_000},
    ],
    "included": ["hs:investors"],
    "max_select": 3,
}
ROUTES = {"available": ["publisher_side", "clean_room"], "included": ["publisher_side"]}


def full_store(clock, gam, deals, **settings) -> ProposalStore:
    s = ProposalStore.create(
        Settings(
            db_path=":memory:",
            seller_id="reg:harbor",
            seller_name="Harbor",
            approval_threshold=None,
            **settings,
        ),
        execution=GamAdapter(gam),
        demand={"deals_api": deals},
        clock=clock,
    )
    add_parties(s)
    return s


@pytest.fixture
def store(clock, gam, deals):  # every launch module installed
    return full_store(clock, gam, deals)


async def issue(store, audience=("buyer", "alpha"), **disp_changes):
    body = template_input().model_dump(mode="json")
    body["line_items"][0].update(
        audiences=AUDIENCES,
        activation_route=ROUTES,
        buyer_supplied={"segments_allowed": True, "suppression_allowed": True, "match_rate_expected": 0.5},
        formats={"available": ["display/300x250", "display/728x90"], "included": ["display/300x250"]},
        **disp_changes,
    )
    t = await store.book.shelve(TemplateInput.model_validate(body), "operator:test")
    [p] = await store.distribution.issue(t.template_id, [to(*audience)], "operator:test")
    return p


def commit(key, amount=20_000, **kw) -> Commitment:
    return Commitment(
        amount=amount,
        flight_start="2026-12-01",
        flight_end="2026-12-31",
        idempotency_key=key,
        line_item_ids=["disp"],
        **kw,
    )


def gam_line(gam, external_id="disp"):
    return next(li for li in gam.line_items.values() if li["externalId"] == external_id)


class TestAudiencesAtBooking:
    async def test_chosen_audiences_activate_by_map_or_option_and_unmapped_ones_are_flagged(self, store, gam):
        store.module("audiences").set("hs:cfo", Activation(route="bidstream", ref="iab-aud:612"))
        p = await issue(store)
        b = await store.gateway.accept(
            p,
            buyer(),
            commit("aud-0001", selections={"disp": {"audiences": ["hs:investors", "hs:cfo", "hs:smb"]}}),
        )
        acts = {a["segment_id"]: (a["route"], a["ref"]) for a in b.lines[0].activations}
        assert acts == {
            "hs:investors": ("ad_server", "gam-aud-1"),
            "hs:cfo": ("bidstream", "iab-aud:612"),
            "hs:smb": ("unmapped", None),
        }
        assert gam_line(gam)["targeting"]["audienceSegmentTargeting"] == {
            "include": ["gam-aud-1"],
            "exclude": [],
        }

    async def test_bidstream_segments_ride_on_the_deal(self, store, deals):
        store.module("audiences").set("hs:cfo", Activation(route="bidstream", ref="iab-aud:612"))
        p = await issue(store, audience=("route", "ssp"))
        route = Principal(kind="route", id="ssp")
        await store.gateway.accept(
            p, route, commit("aud-0002", selections={"disp": {"audiences": ["hs:cfo"]}})
        )
        [deal] = [o for o in deals.outbox if o["path"] == "/deals"]
        assert deal["body"]["ext"]["segments"] == ["iab-aud:612"]

    async def test_mapping_later_and_pushing_targeting(self, store, gam):
        p = await issue(store)
        b = await store.gateway.accept(
            p, buyer(), commit("aud-0003", selections={"disp": {"audiences": ["hs:smb"]}})
        )
        assert (
            b.lines[0].activations[0]["route"] == "unmapped"
            and "audienceSegmentTargeting" not in gam_line(gam)["targeting"]
        )
        store.module("audiences").set("hs:smb", Activation(route="ad_server", ref="gam-aud-9"))
        b = await store.gateway.retarget(b.booking_id, "operator:ops")
        assert b.lines[0].activations[0]["ref"] == "gam-aud-9"
        assert gam_line(gam)["targeting"]["audienceSegmentTargeting"]["include"] == ["gam-aud-9"]
        assert gam_line(gam)["targeting"]["adUnitIds"] == [
            "au-article-mrec"
        ]  # the rest of the targeting stays
        assert any(e.kind == "targeting.updated" for e in store.book.events(p.proposal_id))


class TestBuyerAudiences:
    async def booked(self, store, routes=("clean_room",)):
        p = await issue(store)
        b = await store.gateway.accept(
            p, buyer(), commit("aud-1000", selections={"disp": {"activation_route": list(routes)}})
        )
        return store.book.proposal(p.proposal_id), b

    def segments(self, **line):
        return SupplyRequest(lines={"disp": line})

    async def test_refused_on_a_line_bought_publisher_side(self, store):
        p, _ = await self.booked(store, routes=("publisher_side",))
        with pytest.raises(Invalid) as exc:
            await store.gateway.supply(
                p, buyer(), self.segments(segments=[{"id": "crm", "provider": "liveramp"}])
            )
        assert "need clean_room or id_partner" in exc.value.details["problems"][0]

    async def test_matched_through_the_clean_room_and_sent_to_the_ad_server(self, store, gam):
        p, _ = await self.booked(store)
        b = await store.gateway.supply(
            p,
            buyer(),
            self.segments(
                segments=[{"id": "crm-loyal", "provider": "liveramp", "size": 400_000}],
                suppression_list={"provider": "liveramp", "size": 100_000},
            ),
        )
        acts = [a for a in b.lines[0].activations if a["source"] == "buyer"]
        assert [(a["segment_id"], a["kind"], a["matched_size"]) for a in acts] == [
            ("crm-loyal", "include", 200_000),
            ("suppress-disp", "exclude", 50_000),
        ]
        targeting = gam_line(gam)["targeting"]["audienceSegmentTargeting"]
        # the included publisher audience stays targeted alongside the buyer's own
        assert targeting == {
            "include": ["gam-aud-1", "liveramp:harbor:crm-loyal"],
            "exclude": ["liveramp:harbor:suppress-disp"],
        }

    async def test_a_provider_is_required(self, store):
        p, _ = await self.booked(store)
        with pytest.raises(Invalid) as exc:
            await store.gateway.supply(p, buyer(), self.segments(segments=[{"id": "crm"}]))
        assert "needs a provider" in exc.value.details["problems"][0]

    async def test_suppression_alone_keeps_earlier_segments(self, store):
        p, _ = await self.booked(store)
        await store.gateway.supply(
            p, buyer(), self.segments(segments=[{"id": "crm", "provider": "habu", "size": 10}])
        )
        b = await store.gateway.supply(
            p, buyer(), self.segments(suppression_list={"provider": "habu", "size": 4})
        )
        assert sorted(a["kind"] for a in b.lines[0].activations if a["source"] == "buyer") == [
            "exclude",
            "include",
        ]


class TestCreatives:
    async def booked(self, store, **disp):
        p = await issue(store, **disp)
        b = await store.gateway.accept(p, buyer(), commit("cre-0001"))
        return store.book.proposal(p.proposal_id), b

    def asset(self, asset_id="a1", url="https://cdn.example/a1.html", **attrs):
        return SupplyRequest(
            lines={
                "disp": {
                    "assets": [
                        {"asset_id": asset_id, "format_ref": "display/300x250", "url_or_tag": url, **attrs}
                    ]
                }
            }
        )

    async def test_specs_are_checked_where_the_buyer_says_what_the_asset_is(self, store):
        p, _ = await self.booked(store)
        with pytest.raises(Invalid) as exc:
            await store.gateway.supply(
                p, buyer(), self.asset(mime_type="video/mp4", width=320, height=50, file_size_kb=400)
            )
        problems = " ".join(exc.value.details["problems"])
        assert (
            "video/mp4 is not accepted" in problems
            and "width 320 should be 300" in problems
            and "over the 150KB" in problems
        )
        b = await store.gateway.supply(p, buyer(), self.asset())  # no attributes: nothing to check against
        assert b.lines[0].assets[0].approval_status == "pending"

    async def test_the_lines_own_specs_win(self, store):
        p, _ = await self.booked(
            store, specs={"display/300x250": {"width": 300, "height": 250, "max_file_kb": 80}}
        )
        with pytest.raises(Invalid, match="does not fit") as exc:
            await store.gateway.supply(p, buyer(), self.asset(file_size_kb=100))
        assert "over the 80KB limit" in exc.value.details["problems"][0]

    async def test_creative_policy_blocks_categories_and_domains(self, store):
        p, _ = await self.booked(
            store, creative_policy={"blocked_categories": ["gambling"], "blocked_domains": ["bad.example"]}
        )
        with pytest.raises(Invalid) as exc:
            await store.gateway.supply(
                p, buyer(), self.asset(category="gambling", landing_domain="go.bad.example")
            )
        assert len(exc.value.details["problems"]) == 2

    async def test_trusted_buyers_passing_creative_is_approved_by_rule_and_trafficked(self, store, gam):
        store.module("creatives").set_rules(CreativeRules(trusted_buyers=["alpha"]))
        p, _ = await self.booked(store)
        b = await store.gateway.supply(p, buyer(), self.asset(mime_type="text/html", width=300, height=250))
        [a1] = b.lines[0].assets
        assert (
            a1.approval_status == "approved"
            and a1.review_note.startswith("approved by rule")
            and a1.trafficked_at
        )
        assert len(gam.creatives) == 1

    async def test_submit_once_then_reuse_by_id(self, store, gam):
        p, first = await self.booked(store)
        await store.gateway.supply(p, buyer(), self.asset())
        await store.gateway.review_asset(first.booking_id, "a1", True, "operator:traffic")
        # a second deal with the same seller
        p2 = await issue(store)
        await store.gateway.accept(
            p2,
            buyer(),
            Commitment(
                amount=20_000,
                flight_start="2027-01-02",
                flight_end="2027-01-20",
                idempotency_key="cre-0002",
                line_item_ids=["disp"],
            ),
        )
        reused = SupplyRequest(
            lines={"disp": {"assets": [{"asset_id": "a1", "format_ref": "display/300x250"}]}}
        )
        b = await store.gateway.supply(store.book.proposal(p2.proposal_id), buyer(), reused)
        [a1] = b.lines[0].assets
        assert (a1.url_or_tag, a1.approval_status) == ("https://cdn.example/a1.html", "approved")
        assert a1.review_note == "approved by rule: approved before" and a1.trafficked_at

    async def test_changed_content_under_an_old_id_needs_review_again(self, store):
        p, first = await self.booked(store)
        await store.gateway.supply(p, buyer(), self.asset())
        await store.gateway.review_asset(first.booking_id, "a1", True, "operator:traffic")
        p2 = await issue(store)
        await store.gateway.accept(
            p2,
            buyer(),
            Commitment(
                amount=20_000,
                flight_start="2027-01-02",
                flight_end="2027-01-20",
                idempotency_key="cre-0003",
                line_item_ids=["disp"],
            ),
        )
        b = await store.gateway.supply(
            store.book.proposal(p2.proposal_id), buyer(), self.asset(url="https://cdn.example/a1-v2.html")
        )
        assert b.lines[0].assets[0].approval_status == "pending"

    async def test_reuse_of_an_unknown_id_is_refused(self, store):
        p, _ = await self.booked(store)
        with pytest.raises(Invalid) as exc:
            await store.gateway.supply(
                p,
                buyer(),
                SupplyRequest(
                    lines={"disp": {"assets": [{"asset_id": "never-sent", "format_ref": "display/300x250"}]}}
                ),
            )
        assert "is not an asset you sent before" in exc.value.details["problems"][0]


class TestInstalling:
    def test_unknown_modules_are_refused(self, clock, gam, deals):
        with pytest.raises(ValueError, match="unknown modules"):
            full_store(clock, gam, deals, modules="creatives,magic")

    async def test_core_only_has_no_module_behaviour(self, clock, gam, deals):
        s = full_store(clock, gam, deals, modules="")
        assert s.info()["modules"] == [] and s.module("audiences") is None
        p = await issue(s)
        b = await s.gateway.accept(
            p, buyer(), commit("core-0001", selections={"disp": {"audiences": ["hs:smb"]}})
        )
        assert b.lines[0].activations == []


def test_module_hooks_are_listed():
    from proposal_store.core.hooks import HOOKS

    assert HOOKS == ("template", "issue", "price", "book", "deliver", "supply")


async def test_modules_over_http(clock, gam, deals):
    import httpx

    from proposal_store.api import create_app

    s = full_store(clock, gam, deals)
    key = s.identity.mint_key("operator", "admin")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(s)),
        base_url="http://t",
        headers={"authorization": f"Bearer {key}"},
    ) as c:
        assert (
            await c.put("/admin/v1/audiences/hs:smb", json={"route": "ad_server", "ref": "gam-aud-5"})
        ).status_code == 200
        body = (await c.get("/admin/v1/audiences")).json()
        assert body["map"] == [
            {"segment_id": "hs:smb", "route": "ad_server", "ref": "gam-aud-5", "name": None}
        ]
        assert "liveramp" in body["clean_room_providers"]
        assert (await c.put("/admin/v1/creatives/rules", json={"trusted_buyers": ["alpha"]})).json() == {
            "trusted_buyers": ["alpha"]
        }
        assert (
            await c.put(
                "/admin/v1/creatives/specs/display/300x250",
                json={"width": 300, "height": 250, "max_file_kb": 60},
            )
        ).status_code == 200
        assert (await c.get("/admin/v1/creatives/specs")).json()["specs"]["display/300x250"][
            "max_file_kb"
        ] == 60
        p = await issue(s)
        b = await s.gateway.accept(
            p, buyer(), commit("http-0001", selections={"disp": {"audiences": ["hs:smb"]}})
        )
        r = await c.post(f"/admin/v1/bookings/{b.booking_id}/retarget")
        assert r.status_code == 200 and r.json()["lines"][0]["activations"][0]["ref"] == "gam-aud-5"
    core = full_store(clock, gam, deals, modules="")
    key = core.identity.mint_key("operator", "admin")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(core)),
        base_url="http://t",
        headers={"authorization": f"Bearer {key}"},
    ) as c:
        assert (await c.get("/admin/v1/audiences")).status_code == 404
