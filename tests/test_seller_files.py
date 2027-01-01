"""ads.txt, sellers.json and the supply chain on each deal (spec §4.1.4 and §5.2.1)."""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from conftest import buyer, template_input, to

from proposal_store.adapters.connections import Connection
from proposal_store.api import create_app
from proposal_store.errors import Invalid
from proposal_store.models import Commitment, LineItem, RouteNode
from proposal_store.seller_files import AdsTxt, SellerFiles

ADS = "google.com, pub-1, DIRECT, f08c47fec0942fa0\nssp.example, 42, DIRECT\n"
OURS = {"seller_id": "42", "name": "Harbor", "domain": "harbor.example", "seller_type": "PUBLISHER"}


def sellers(*rows):
    return json.dumps({"version": "1.0", "contact_email": "a@b.example", "sellers": list(rows)})


class Web:
    """What each address answers: text, a status, or a place it sends you on to."""

    def __init__(self, store):
        self.pages = {
            "https://harbor.example/ads.txt": ADS,
            "https://ssp.example/sellers.json": sellers({"seller_id": "7", "ext": {"a": {}}}, OURS),
        }
        self.asked = []
        store.settings.seller_domain = "harbor.example"
        store.files.transport = httpx.MockTransport(self.answer)

    def answer(self, request):
        self.asked.append(str(request.url))
        found = self.pages.get(str(request.url), 404)
        if isinstance(found, Exception):
            raise found
        if isinstance(found, int):
            return httpx.Response(found)
        if isinstance(found, str) and found.startswith(("https://", "http://", "//")):
            return httpx.Response(302, headers={"location": found})
        return found if isinstance(found, httpx.Response) else httpx.Response(200, text=found)


@pytest.fixture
def web(store):
    return Web(store)


def prop(value="harbor.example", right="owner", type="domain"):
    ids = [{"type": type, "value": value}]
    return {"id": value, "name": value, "seller_relationship": right, "child_audience": "general", "ids": ids}


def proposal_on(*props):
    body = template_input().model_dump(mode="json", exclude_none=True)
    for li in body["line_items"]:
        li["properties"] = {"available": list(props), "included": [p["id"] for p in props]}
    return template_input(line_items=body["line_items"])


def set_account(store, sid="42", **more):
    route = store.distribution.route("ssp")
    account = {"asi": "ssp.example", "sid": sid} if sid else {}
    node = RouteNode(domain="ssp.example", role="reseller", name="SSP", **account)
    return store.distribution.save_route(route.model_copy(update={"nodes": [node], **more}))


async def listed(store, *props):
    t = await store.book.shelve(proposal_on(*(props or [prop()])), "op")
    [p] = await store.distribution.issue(t.template_id, [to("route", "ssp")], "op")
    return p


# --- reading ads.txt ------------------------------------------------------------------------


def test_reading_an_ads_txt():
    text = """\ufeff# our sellers
    Google.com , pub-1 , direct , f08c # main
    ssp.example, 42, RESELLER
    ssp.example, 42, DIRECT; ext=1
    ssp.example, 42, RESELLER
    broken line
    other.example, 9
    contact=ads@harbor.example
    OWNERDOMAIN=Harbor.example
    MANAGERDOMAIN=manager.example, US
    """
    ads = AdsTxt.parse(text)
    assert ads.accounts == {"google.com/pub-1": "DIRECT", "ssp.example/42": "DIRECT"}
    assert (ads.owner, ads.managers) == ("harbor.example", ["manager.example"])


# --- listing on a marketplace --------------------------------------------------------------------


async def test_a_listing_the_files_support_goes_out(store, web):
    set_account(store)
    p = await listed(store)
    assert p.route_ref
    assert sorted(web.asked) == ["https://harbor.example/ads.txt", "https://ssp.example/sellers.json"]


@pytest.mark.parametrize(
    ("url", "page", "says"),
    [
        ("https://harbor.example/ads.txt", "other.example, 1, DIRECT", "harbor.example/ads.txt doesn't list"),
        ("https://ssp.example/sellers.json", sellers({"seller_id": "420"}), "sellers.json doesn't list 42"),
    ],
)
async def test_a_listing_a_file_leaves_out_is_refused(store, web, deals, url, page, says):
    set_account(store)
    web.pages[url] = page
    with pytest.raises(Invalid) as exc:
        await listed(store)
    assert says in exc.value.details["problems"][0]
    assert store.book.proposals() == [] and deals.outbox == []
    t = store.book.templates()[0]
    moved = await store.distribution.set_lists("ssp", "op", [t.template_id])
    assert moved["sent"] == 0 and says in moved["problems"][0]["why"]


@pytest.mark.parametrize("url", ["https://harbor.example/ads.txt", "https://ssp.example/sellers.json"])
@pytest.mark.parametrize(
    "answer",
    [404, 500, httpx.ConnectError("no"), httpx.Response(200, html="<p>Not found</p>"), "https://a.example/x"],
)
async def test_a_file_that_cannot_be_read_never_stops_a_listing(store, web, url, answer):
    set_account(store)
    web.pages[url] = answer
    assert (await listed(store)).route_ref


async def test_without_an_account_or_for_a_direct_buyer_nothing_is_read(store, web):
    set_account(store, sid=None)
    assert (await listed(store)).route_ref
    set_account(store)
    web.pages["https://harbor.example/ads.txt"] = "x.example, 1, DIRECT"
    t = store.book.templates()[0]
    await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "op")
    assert web.asked == []


async def test_a_site_from_a_catalog_is_checked_unless_this_marketplace_cannot_see_it(store, web):
    set_account(store)
    secret = {**prop("secret.example"), "buyers": ["alpha"]}
    web.pages["https://secret.example/ads.txt"] = "x.example, 1, DIRECT"
    web.pages["https://extra.example/ads.txt"] = "x.example, 1, DIRECT"

    async def issue(*entries):
        made = store.book.catalog.publish("properties", list(entries))
        body = proposal_on(prop()).model_dump(mode="json", exclude_none=True)
        for li in body["line_items"]:
            source = {"catalog": made.catalog, "version": made.version}
            li["properties"] = {"available_from": source, "included": ["harbor.example"]}
        t = await store.book.shelve(template_input(line_items=body["line_items"]), "op")
        return await store.distribution.issue(t.template_id, [to("route", "ssp")], "op")

    await issue(prop(), secret)
    with pytest.raises(Invalid) as exc:
        await issue(prop(), prop("extra.example"))
    assert "extra.example/ads.txt" in exc.value.details["problems"][0]


# --- what each answer means ----------------------------------------------------------------------


async def look(store, **kw):
    await store.book.shelve(proposal_on(*kw.pop("props", [prop()])), "op")
    return await store.files.overview(read=True, **kw)


@pytest.mark.parametrize(
    ("entry", "answer", "why"),
    [
        (OURS, "yes", ""),
        ({**OURS, "domain": "www.HARBOR.example"}, "yes", ""),
        ({**OURS, "seller_id": 42}, "yes", ""),
        ({**OURS, "domain": "other.example"}, "unknown", "Listed as other.example, not harbor.example"),
        ({"seller_id": "42", "is_confidential": 1}, "unknown", "Listed, but without a name"),
        ({"seller_id": "4"}, "no", "ssp.example/sellers.json doesn't list 42"),
    ],
)
async def test_what_sellers_json_says(store, web, entry, answer, why):
    set_account(store)
    web.pages["https://ssp.example/sellers.json"] = sellers(entry)
    [account] = (await look(store))["accounts"]
    assert account["sellers_json"] == {"answer": answer, "why": why}


@pytest.mark.parametrize(
    ("right", "text", "answer"),
    [
        ("owner", "OWNERDOMAIN=harbor.example", "yes"),
        ("owner", "OWNERDOMAIN=other.example", "unknown"),
        ("owner", "ssp.example, 42, DIRECT", "unknown"),
        ("direct", "MANAGERDOMAIN=harbor.example", "yes"),
        ("owner", "MANAGERDOMAIN=harbor.example", "unknown"),
        ("reseller", "harbor.example, 5, RESELLER", "yes"),
        ("reseller", "ssp.example, 42, RESELLER", "unknown"),
    ],
)
async def test_the_sellers_own_right_to_someone_elses_site(store, web, right, text, answer):
    web.pages["https://news.example/ads.txt"] = text
    [site] = (await look(store, props=[prop("news.example", right)]))["sites"]
    assert site["owner"]["answer"] == answer


async def test_a_sub_site_uses_its_parents_file_and_apps_are_not_checked(store, web):
    set_account(store)
    found = await look(store, props=[prop("news.harbor.example"), prop("com.harbor.app", type="app")])
    site, app = found["sites"]
    assert site["owner"]["answer"] == site["accounts"][0]["answer"] == "yes"
    assert app["owner"]["why"] == app["accounts"][0]["why"] == "Apps aren't checked"


async def test_a_direct_sale_listed_as_a_reseller_is_pointed_out(store, web):
    set_account(store)
    web.pages["https://harbor.example/ads.txt"] = "ssp.example, 42, RESELLER"
    [site] = (await look(store))["sites"]
    assert site["accounts"][0]["why"] == "Listed as a reseller"


# --- reading safely -------------------------------------------------------------------------------


async def test_answers_are_kept_for_a_day_and_failures_for_fifteen_minutes(store, web, clock):
    set_account(store)
    web.pages["https://ssp.example/sellers.json"] = 500
    await look(store)
    assert len(web.asked) == 2
    assert not (await store.files.overview())["waiting"]
    clock.at += timedelta(minutes=16)
    assert (await store.files.overview())["waiting"] and len(web.asked) == 2, "looking doesn't read"
    await store.files.overview(read=True)
    assert web.asked[2:] == ["https://ssp.example/sellers.json"]
    clock.at += timedelta(hours=24)
    await store.files.overview(read=True)
    assert len(web.asked) == 5
    await store.files.overview(read=True, again=True)
    assert len(web.asked) == 7


@pytest.mark.parametrize(
    ("first", "then", "answer"),
    [
        ("https://www.harbor.example/ads.txt", {"https://www.harbor.example/ads.txt": ADS}, "yes"),
        ("https://cdn.example/a", {"https://cdn.example/a": ADS}, "yes"),
        ("//www.harbor.example/a", {"https://www.harbor.example/a": ADS}, "yes"),
        ("http://cdn.example/a", {"https://cdn.example/a": ADS}, "yes"),
        (
            "https://cdn.example/a",
            {"https://cdn.example/a": "https://b.example/", "https://b.example/": ADS},
            "unknown",
        ),
        ("https://harbor.example/ads.txt", {}, "unknown"),
        ("https://10.0.0.1/ads.txt", {"https://10.0.0.1/ads.txt": ADS}, "unknown"),
        ("https://localhost/ads.txt", {"https://localhost/ads.txt": ADS}, "unknown"),
        ("https://cdn.example:8443/a", {"https://cdn.example:8443/a": ADS}, "unknown"),
    ],
)
async def test_where_a_file_may_send_the_store(store, web, first, then, answer):
    set_account(store)
    web.pages |= {"https://harbor.example/ads.txt": first, **then}
    [site] = (await look(store))["sites"]
    assert site["accounts"][0]["answer"] == answer


async def test_plain_http_and_private_addresses_are_never_asked(store, monkeypatch):
    import asyncio

    async def home(*a, **k):
        return [(2, 1, 6, "", ("192.168.1.10", 443))]

    files = SellerFiles(store)
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", home)
    from proposal_store.seller_files import Unreadable

    for url, host in (("https://a.example/ads.txt", "a.example"), ("http://a.example/", "a.example")):
        with pytest.raises(Unreadable, match="public https"):
            await files._public(url, host, "a.example/ads.txt")


async def test_a_large_sellers_json_is_read_as_it_arrives(store, web):
    set_account(store)
    rows = [{"seller_id": str(n), "name": 'é{["]},', "domain": "x.example"} for n in range(100, 30_000)]
    body = json.dumps({"sellers": [*rows, OURS]}, ensure_ascii=False).encode()

    async def parts():
        for i in range(0, len(body), 4001):
            yield body[i : i + 4001]

    web.pages["https://ssp.example/sellers.json"] = httpx.Response(200, content=parts())
    [account] = (await look(store))["accounts"]
    assert account["sellers_json"]["answer"] == "yes"


async def test_googles_file_is_read_where_google_keeps_it(store, web):
    gam = Connection(
        connection_id="g", name="GAM", type="gam", default=True, config={"seller_account": "pub-1"}
    )
    store.connections.save(gam)
    google = "https://realtimebidding.google.com/sellers.json"
    web.pages[google] = sellers({**OURS, "seller_id": "pub-1"})
    found = (await look(store))["accounts"][-1]
    assert (found["asi"], found["sellers_json"]["answer"]) == ("google.com", "yes") and google in web.asked


@pytest.mark.parametrize("text", ["{}", "nonsense", '{"sellers": [', '{"sellers": [{"seller_id"', "[1, 2]"])
async def test_a_broken_sellers_json_says_nothing(store, web, text):
    set_account(store)
    web.pages["https://ssp.example/sellers.json"] = text
    [account] = (await look(store))["accounts"]
    assert account["sellers_json"]["answer"] == "unknown"


async def test_a_file_that_never_ends_is_cut_off(store, web, monkeypatch):
    monkeypatch.setattr("proposal_store.seller_files.ADS_TXT_MAX", 10_000)
    set_account(store)
    sent = []

    async def forever():
        while True:
            sent.append(1)
            yield b"#" * 1000

    web.pages["https://harbor.example/ads.txt"] = httpx.Response(200, content=forever())
    [site] = (await look(store))["sites"]
    assert site["accounts"][0]["why"] == "harbor.example/ads.txt is too long" and len(sent) < 20


# --- the supply chain on each deal ----------------------------------------------------------------


async def book(store, p, line="disp"):
    body = {"idempotency_key": "chain-00001", "flight_start": "2026-11-01", "flight_end": "2026-11-30"}
    c = Commitment(amount=10_000, line_item_ids=[line], **body)
    return await store.gateway.accept(p, buyer(), c)


CHAIN = {"ver": "1.0", "complete": 1, "nodes": [{"asi": "ssp.example", "sid": "42", "hp": 1}]}


async def deal(store, deals, *props, route=True):
    """A buyer's order, for a proposal it opened from the marketplace or was sent directly."""
    t = await store.book.shelve(proposal_on(*(props or [prop()])), "op")
    via = {"via": "ssp"} if route else {}
    [p] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "op", **via)
    booking = await book(store, p)
    assert booking.state == "booked", booking.error
    return booking, [o["body"] for o in deals.outbox if o["path"] == "/deals"]


def seen(store, booking):
    from proposal_store.api.buyer import order_view

    return order_view(store, booking)["lines"][0]


async def test_a_deal_through_a_marketplace_carries_its_chain(store, deals, web):
    set_account(store)
    booking, [sent] = await deal(store, deals)
    assert sent["ext"]["schain"] == seen(store, booking)["schain"] == CHAIN


@pytest.mark.parametrize(
    ("props", "nodes"),
    [
        ([prop(right="reseller")], []),
        ([prop()], [RouteNode(domain="next.example", role="reseller")]),
    ],
)
async def test_a_chain_with_a_company_missing_says_so(store, deals, web, props, nodes):
    route = set_account(store)
    store.distribution.save_route(route.model_copy(update={"nodes": [*route.nodes, *nodes]}))
    _, [sent] = await deal(store, deals, *props)
    assert sent["ext"]["schain"] == {**CHAIN, "complete": 0}


async def test_no_account_means_no_chain(store, deals, web):
    set_account(store, sid=None)
    booking, [sent] = await deal(store, deals)
    assert "schain" not in sent["ext"] and "schain" not in seen(store, booking)


async def test_a_direct_deal_carries_the_exchange_it_was_booked_in(store, deals, web):
    gam = Connection(
        connection_id="g", name="GAM", type="gam", default=True, config={"seller_account": "pub-1"}
    )
    store.connections.save(gam)
    booking, sent = await deal(store, deals, route=False)
    assert sent == []
    assert seen(store, booking)["schain"]["nodes"] == [{"asi": "google.com", "sid": "pub-1", "hp": 1}]


def test_a_line_bought_without_an_exchange_is_not_given_one():
    from proposal_store.core.supply import schain

    line = LineItem.model_validate(proposal_on(prop()).line_items[0].model_dump())
    assert schain([], line) is None


# --- the API --------------------------------------------------------------------------------------------


async def test_the_page_shows_what_is_saved_then_reads(store, web):
    set_account(store)
    store.connections.save(Connection(connection_id="g", name="GAM", type="gam", default=True))
    await store.book.shelve(proposal_on(prop()), "op")
    headers = {"authorization": f"Bearer {store.identity.mint_key('operator', 't')}"}
    transport = httpx.ASGITransport(app=create_app(store))
    async with httpx.AsyncClient(transport=transport, base_url="http://s", headers=headers) as http:
        before = (await http.get("/admin/v1/seller-files")).json()
        assert before["waiting"] and web.asked == []
        assert before["accounts"][0]["sellers_json"]["why"] == "Not checked yet"
        after = (await http.post("/admin/v1/seller-files/check")).json()
        assert not after["waiting"] and after["accounts"][0]["sellers_json"]["answer"] == "yes"
        ssp, gam = after["sites"][0]["accounts"]
        assert (ssp["answer"], ssp["sold"]) == ("yes", False), "nothing is listed there yet"
        assert (gam["why"], gam["sold"]) == ("Add your seller ID", True)
        assert after == (await http.get("/admin/v1/seller-files")).json()
    async with httpx.AsyncClient(transport=transport, base_url="http://s") as http:
        assert (await http.get("/admin/v1/seller-files")).status_code == 401
