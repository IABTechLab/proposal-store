"""Picking from a catalog (spec §2.2): who sees which entries, and writing picks out before committing."""

from __future__ import annotations

import httpx
import pytest
from buyer import Passported
from conftest import buyer, template_input, to
from test_mcp import connect

from proposal_store.api import create_app
from proposal_store.errors import Conflict, Invalid
from proposal_store.models import Commitment, QuoteRequest, SelectRequest, TemplateInput

CATALOG = "harbor/people"


def entry(id: str, name: str, taxonomy: str, provenance: str, scale: int, **kw) -> dict:
    ref = {"taxonomy": "iab-audience", "version": "1.1", "id": taxonomy}
    return {
        "id": id,
        "name": name,
        "taxonomy_ref": ref,
        "provenance": provenance,
        "addressable_scale": scale,
        **kw,
    }


PEOPLE = [
    entry("cars", "Auto intenders", "433", "first_party", 4_000_000),
    entry("news", "News viewers", "520", "first_party", 6_000_000),
    entry("homes", "Home movers", "461", "third_party", 900_000),
    entry("vip", "Alpha's own list", "433", "first_party", 100_000, buyers=["alpha"]),
    entry(
        "trips",
        "Travel planners",
        "602",
        "modeled",
        2_000_000,
        buyer_pricing={"alpha": {"delta_cpm": 3}},
        activation={"route": "ad_server", "ref": "gam-7"},
    ),
]
PRICES = {
    "cars": {"delta_cpm": 4},
    "homes": {"delta_pct": 10, "delta_flat": 500},
    "vip": {"delta_cpm": 9},
    "trips": {"delta_cpm": 5},
}


def drawing_from(**audiences) -> TemplateInput:
    body = template_input().model_dump(mode="json")
    body["line_items"][0]["audiences"] = {
        "available_from": {"catalog": CATALOG, "version": 1},
        "max_select": 3,
        **audiences,
    }
    return TemplateInput.model_validate(body)


async def issued(store, *ids: str, **audiences):
    if not store.book.catalog.versions(CATALOG):
        store.book.catalog.publish(CATALOG, PEOPLE, PRICES)
    t = await store.book.shelve(drawing_from(**audiences), "operator:test")
    return await store.distribution.issue(
        t.template_id, [to("buyer", i) for i in ids or ("alpha",)], "operator:test"
    )


def picks(*ids: str) -> dict:
    return {"disp": {"audiences": list(ids)}}


def quoted(store, p, *ids: str) -> dict:
    return store.gateway.quote(p, QuoteRequest(line_item_ids=["disp"], selections=picks(*ids)))["lines"][0]


def select(store, p, *ids: str):
    return store.gateway.select(p, buyer(), SelectRequest(selections=picks(*ids)))


def accept(store, p, *ids: str, **kw):
    c = Commitment(
        amount=30_000,
        flight_start="2026-12-01",
        flight_end="2026-12-21",
        idempotency_key="collection-1",
        line_item_ids=["disp"],
        selections=picks(*ids) if ids else {},
        **kw,
    )
    return store.gateway.accept(p, buyer(), c)


def browse(store, p, **query) -> dict:
    return store.book.catalog.browse(p, "disp", "audiences", **query)


def read(store, p) -> dict:
    return store.distribution.render(store.book.proposal(p.proposal_id))


class TestWhoSeesWhat:
    async def test_each_buyer_sees_its_own_entries_and_prices(self, store):
        alpha, beta = await issued(store, "alpha", "beta")
        a, b = browse(store, alpha), browse(store, beta)
        assert (a["count"], b["count"], b["matches"]) == (5, 4, 4)
        assert "vip" in [e["id"] for e in a["entries"]] and "vip" not in str(b)
        assert [x["pricing"]["trips"]["delta_cpm"] for x in (a, b)] == [3, 5]
        for seller_only in ("buyers", "buyer_pricing", "activation", "gam-7"):
            assert seller_only not in str(a) + str(b)
        counts = [
            read(store, p)["line_items"][0]["audiences"]["available_from"]["count"] for p in (alpha, beta)
        ]
        assert counts == [5, 4]

    async def test_an_entry_for_someone_else_is_like_one_that_does_not_exist(self, store):
        alpha, beta = await issued(store, "alpha", "beta")
        assert quoted(store, alpha, "vip")["agreed_rate"] == 29.0
        assert [quoted(store, p, "trips")["agreed_rate"] for p in (alpha, beta)] == [23.0, 25.0]
        for p, bad in ((beta, "vip"), (alpha, "nobody")):
            with pytest.raises(Invalid) as exc:
                quoted(store, p, bad)
            assert exc.value.details["problems"] == [f"disp: '{bad}' is not an option for audiences"]

    @pytest.mark.parametrize("on_the_line", [{"included": ["vip"]}, {"available": [{"id": "vip"}]}])
    async def test_a_line_cannot_show_every_buyer_an_entry_for_some(self, store, on_the_line):
        with pytest.raises(Invalid) as exc:
            await issued(store, **on_the_line)
        assert "vip is for some buyers only" in str(exc.value.details["problems"])

    @pytest.mark.parametrize(
        ("change", "problem"),
        [
            ({"buyers": "alpha"}, "buyers is a list"),
            ({"buyer_pricing": {"alpha": {"delta": 1}}}, "buyer_pricing gives"),
            ({"buyer_pricing": ["alpha"]}, "buyer_pricing gives"),
            ({"source": {}}, "cannot carry source"),
        ],
    )
    def test_entries_that_say_it_wrong_are_refused(self, store, change, problem):
        with pytest.raises(Invalid) as exc:
            store.book.catalog.publish(CATALOG, [{**PEOPLE[0], **change}])
        assert problem in str(exc.value.details["problems"])


class TestWritingPicksOut:
    async def test_a_pick_is_written_out_in_a_new_version_before_the_buyer_commits(self, store):
        [p] = await issued(store)
        with pytest.raises(Conflict) as exc:
            await accept(store, p, "cars")
        assert exc.value.details == {
            "reason": "record_mismatch",
            "version": 1,
            "unwritten": {"disp": ["cars"]},
        }
        assert store.book.proposal(p.proposal_id) == p  # refused whole

        v2 = select(store, p, "cars")
        last = v2.negotiation_history[-1]
        assert (v2.version, last.version, last.actor, last.action) == (2, 2, "seller", "granted")
        assert [x.pointer for x in last.paths] == ["/audiences/available", "/audiences/selected"]
        assert [o["name"] for o in v2.line("disp").audiences.available] == ["Auto intenders"]
        assert (v2.stage, v2.rounds) == (p.stage, 0)  # picking is not a counter
        assert quoted(store, v2, "cars") == quoted(store, p, "cars")

        assert select(store, v2, "cars").version == 2  # nothing left to write
        v3 = select(store, v2, "news")
        assert [o["id"] for o in v3.line("disp").audiences.available] == ["cars", "news"]
        with pytest.raises(Conflict):
            await accept(store, v3, "news", "homes")
        await accept(store, v3, "news")
        agreed = store.book.proposal(p.proposal_id)
        assert {a.version for a in agreed.assent} == {3}
        with pytest.raises(Conflict, match="only open proposals"):
            select(store, agreed, "homes")

    async def test_the_buyer_agrees_to_exactly_what_it_read(self, store):
        [p] = await issued(store)
        v2 = select(store, p, "trips", "cars")
        offered = v2.line("disp").audiences
        choice = [store.book.catalog.write_out(v2.line("disp"), picks("trips", "cars")["disp"], "alpha")]
        assert choice[0].audiences == offered
        await accept(store, v2, "trips", "cars", version=2)
        stored = store.book.proposal(p.proposal_id)
        assert stored.line("disp").audiences == offered  # booking changes nothing in what was read
        assert len({a.record_digest for a in stored.assent}) == 1
        assert offered.available[0]["activation"]["ref"] == "gam-7"  # the seller still targets with it
        audiences = read(store, p)["line_items"][0]["audiences"]
        source = {"catalog": CATALOG, "version": 1}
        assert [(o["id"], o["source"]) for o in audiences["available"]] == [
            ("trips", source),
            ("cars", source),
        ]
        assert {k: v["delta_cpm"] for k, v in audiences["pricing"].items()} == {"trips": 3, "cars": 4}
        assert "activation" not in str(audiences) and "buyer_pricing" not in str(audiences)

    async def test_selected_is_the_buyers_and_included_stays_the_sellers(self, store):
        [p] = await issued(store, included=["news"])
        assert "selected" not in read(store, p)["line_items"][0]["audiences"]  # absent: what is included
        v2 = select(store, p, "news", "cars")
        audiences = read(store, p)["line_items"][0]["audiences"]
        assert (audiences["included"], audiences["selected"]) == (["news"], ["news", "cars"])
        v3 = select(store, v2, "news", "trips")  # cars stays written out, but is no longer chosen
        assert "cars" in [o["id"] for o in v3.line("disp").audiences.available]
        plain = store.gateway.quote(v3, QuoteRequest(line_item_ids=["disp"]))["lines"][0]
        assert plain["agreed_rate"] == quoted(store, v3, "news", "trips")["agreed_rate"]  # it is the default
        v4 = select(store, v3, "news")  # back to the base set
        assert (v4.version, v4.line("disp").audiences.selected) == (4, None)
        await accept(store, v4, "news", "cars")  # what the commitment says wins
        assert read(store, p)["line_items"][0]["audiences"]["selected"] == ["news", "cars"]

    async def test_what_a_line_includes_needs_no_select(self, store):
        [p] = await issued(store, included=["news"])
        assert (await accept(store, p)).state == "booked"

    async def test_only_picks_on_offer_are_written_out(self, store):
        _, beta = await issued(store, "alpha", "beta")
        for ids, problem in (
            (["vip"], "'vip' is not an option"),
            (["cars", "news", "homes", "trips"], "at most 3"),
        ):
            with pytest.raises(Invalid) as exc:
                store.gateway.select(beta, buyer("beta"), SelectRequest(selections=picks(*ids)))
            assert problem in str(exc.value.details["problems"])
        assert store.book.proposal(beta.proposal_id).version == 1

    async def test_a_sold_custom_proposal_still_promotes(self, store):
        store.book.catalog.publish(CATALOG, PEOPLE, PRICES)
        t = await store.book.shelve(drawing_from(), "operator:test")
        req = await store.distribution.submit_request(buyer(), "display", {})
        p = await store.distribution.answer(req.request_id, t.template_id, "operator:test", None, None)
        await accept(store, select(store, p, "trips", "vip"), "trips", "vip")
        promoted = await store.book.promote(p.proposal_id, "operator:test")
        audiences = next(li for li in promoted.line_items if li.line_item_id == "disp").audiences
        assert (audiences.available, audiences.pricing, audiences.selected) == ([], {}, None)
        assert audiences.available_from.count == 5


class TestApi:
    async def test_selecting_over_http(self, store):
        [p] = await issued(store)
        alpha, beta = Passported(store), Passported(store, "beta")
        at = f"/op/v1/proposals/{p.proposal_id}/select"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(store)), base_url="http://s"
        ) as c:

            async def send(who: Passported, body: dict):
                return await c.post(at, auth=who, json=body)

            v2 = (await send(alpha, {"selections": picks("trips")})).json()
            audiences = v2["line_items"][0]["audiences"]
            assert (v2["version"], audiences["selected"]) == (2, ["trips"])
            assert "activation" not in audiences["available"][0]
            assert (await send(alpha, {})).status_code == 422
            assert (await send(beta, {"selections": picks("trips")})).status_code == 404

    async def test_an_agent_selects_over_mcp(self, store):
        [p] = await issued(store)
        async with connect(create_app(store), Passported(store)) as c:
            asked = {"proposal_id": p.proposal_id, "line_item_id": "disp", "taxonomy_id": "433"}
            r = await c.call_tool("search_catalog", asked)
            assert [e["id"] for e in r.structured_content["entries"]] == ["cars", "vip"]
            r = await c.call_tool("select", {"proposal_id": p.proposal_id, "selections": picks("vip")})
            assert r.structured_content["version"] == 2
