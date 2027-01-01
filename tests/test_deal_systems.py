"""Google private auctions, Magnite, PubMatic and the IAB Deals API: an order's programmatic lines, sent as
deals. Each live client runs against a stand-in of the vendor's documented API; no account was used."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from mcp.server.mcpserver import MCPServer

from proposal_store.adapters.base import BookLine, BookRequest, NotSupported
from proposal_store.adapters.deals import DealAdapter
from proposal_store.adapters.google_deals import LiveGoogleDeals
from proposal_store.adapters.http_api import Kept
from proposal_store.adapters.iab_deals import LiveDealsApi
from proposal_store.adapters.magnite import LiveClearLine
from proposal_store.adapters.pubmatic import LivePubMatic
from proposal_store.errors import AdapterError

START = date.today() + timedelta(days=10)
END = START + timedelta(days=20)


def line(lid="a", mechanism="programmatic_guaranteed", **kw) -> BookLine:
    fields = {
        "line_item_id": lid,
        "name": lid,
        "channel": "display",
        "deal_id": f"OP-{lid}",
        "mechanism": mechanism,
        "cost_method": "CPM",
        "agreed_rate": 12.5,
        "currency": "USD",
        "units": 1000,
        "amount": 12.5,
        "inventory_refs": ["31"],
        **kw,
    }
    return BookLine(**fields)


def order(*lines: BookLine, seats=("s1",)) -> BookRequest:
    return BookRequest(
        idempotency_key="k",
        correlation_id="c",
        proposal_id="p",
        buyer_id="b",
        buyer_name="Alpha",
        buyer_seats=list(seats),
        advertiser="volt",
        flight_start=START,
        flight_end=END,
        lines=list(lines),
    )


async def test_what_is_not_a_cpm_deal_is_left_out_or_refused():
    adapter = magnite(ClearLine())
    assert await adapter.record(order(line(mechanism="direct_io"))) == []
    with pytest.raises(AdapterError, match="priced CPM, not FLAT"):
        await adapter.record(order(line(cost_method="FLAT")))


# --- Magnite --------------------------------------------------------------------------


class ClearLine:
    def __init__(self) -> None:
        self.deals: dict[str, dict] = {}
        self.lose_answer = False

    def __call__(self, r: httpx.Request) -> httpx.Response:
        body = json.loads(r.content) if r.content else {}
        if r.url.path == "/api/v0/auth":
            ok = body == {"email": "ops@example.com", "password": "pw"}
            return httpx.Response(200, json={"token": "raw"}) if ok else httpx.Response(401)
        assert r.headers["authorization"] == "raw"  # no Bearer
        if r.method == "POST":
            ref = str(914 + len(self.deals))
            setting = {**body.pop("deal_setting_attributes"), "id": int(ref) + 1000}
            self.deals[ref] = {**body, "id": int(ref), "deal_setting": setting}
            if self.lose_answer:
                raise httpx.ReadTimeout("lost")
            return httpx.Response(200, json=self.deals[ref])
        deal = self.deals[r.url.path.rpartition("/")[2]]
        if r.method == "PUT":
            setting = body.pop("deal_setting_attributes", None)
            if setting:
                assert set(setting) == {"id", "external_deal_id", "auction_type", "gross_rate"}
                deal["deal_setting"] = setting
            deal |= body
        return httpx.Response(200, json=deal)


def magnite(fake: ClearLine, active=False) -> DealAdapter:
    live = LiveClearLine("ops@example.com", "pw", active, httpx.MockTransport(fake))
    return DealAdapter("magnite", "Magnite", live, Kept(), can_find=False)


async def test_magnite_makes_a_deal_that_is_off_and_says_what_is_left():
    fake = ClearLine()
    adapter = magnite(fake)
    [ref] = await adapter.record(order(line(targeting={"geo": ["US"]})))
    deal = fake.deals["914"]
    assert deal["is_active"] is False and f"{START} to {END}" in deal["note"]
    assert deal["deal_setting"]["external_deal_id"] == ref["deal_id"] == "OP-a"
    assert (deal["deal_setting"]["auction_type"], deal["deal_setting"]["gross_rate"]) == ("pg", "12.50")
    assert ref["by_hand"] == "dates, buyer, impressions, places (US), switch it on"
    assert await adapter.record(order(line(targeting={"geo": ["US"]}))) == [ref] and len(fake.deals) == 1

    await adapter.change(order(line(agreed_rate=13)))
    assert deal["deal_setting"]["gross_rate"] == "13.00"
    deal["is_active"] = True
    await adapter.cancel(order(line()))
    assert deal["is_active"] is False


async def test_a_lost_answer_from_a_system_that_cannot_be_searched_asks_a_person_to_look():
    fake = ClearLine()
    fake.lose_answer = True
    with pytest.raises(AdapterError, match="may have been made: look in Magnite for “a · Alpha · OP-a”"):
        await magnite(fake).record(order(line()))


# --- PubMatic --------------------------------------------------------------------------


def pubmatic(**info) -> tuple[DealAdapter, list[str]]:
    server, asked = MCPServer("pubmatic"), []

    @server.tool()
    def deal_management(query: str, message_history: list) -> dict:
        asked.append(query)
        return {"deal_info": info} if info else {"message": "Which advertiser do you mean?"}

    @server.tool()
    def deal_troubleshooting(deal_id: str) -> dict:
        assert deal_id == "PM-77"
        return {"status": "paused", "issues": [{"message": "No bids from the seat"}]}

    return DealAdapter(
        "pubmatic", "PubMatic", LivePubMatic("k", server=server), Kept(), can_find=False
    ), asked


async def test_pubmatic_is_asked_in_words_and_its_id_is_the_deal_id():
    adapter, asked = pubmatic(id="PM-77", cpm=12.5, start_date=START.isoformat())
    [ref] = await adapter.record(order(line()))
    assert "PG deal for advertiser volt with a 12.50 USD CPM" in asked[0]
    assert ref["deal_id"] == ref["id"] == "PM-77"
    assert ref["by_hand"] == "end date, buyer seat, impressions"  # what it did not confirm
    await adapter.record(order(line()))
    assert len(asked) == 1
    with pytest.raises(NotSupported, match="stop deal PM-77 in PubMatic"):
        await adapter.cancel(order(line()))


async def test_pubmatic_says_how_a_deal_stands_in_its_own_words():
    adapter, _ = pubmatic(id="PM-77", cpm=12.5, start_date=START.isoformat())
    await adapter.record(order(line()))
    [found] = await adapter.check_deals(order(line()))
    assert (found.deal_id, found.state, found.problems) == ("PM-77", "paused", ["No bids from the seat"])


async def test_pubmatic_answers_that_do_not_match_are_not_taken():
    with pytest.raises(AdapterError, match="did not say it made the deal: Which advertiser"):
        await pubmatic()[0].record(order(line()))
    with pytest.raises(AdapterError, match="made deal PM-1 with a different price"):
        await pubmatic(id="PM-1", cpm=1.25)[0].record(order(line()))


# --- IAB Deals API ----------------------------------------------------------------------


class DealsServer:
    def __init__(self) -> None:
        self.deals: list[dict] = []
        self.sent: list[tuple[str, str]] = []
        self.refuse_send = False
        server = self.server = MCPServer("deals")

        @server.tool()
        def deals_create(
            name: str,
            origin: str,
            seller: str,
            dealFloor: float,
            startDate: str,
            endDate: str,
            currency: str = "USD",
            priceType: int = 2,
            description: str = "",
            adTypes: list[int] = [],  # noqa: B006
            countries: list[str] = [],  # noqa: B006
            wseat: list[str] = [],  # noqa: B006
            guar: int = 0,
            units: int = 0,
            totalCost: float = 0,
        ) -> str:
            deal = {k: v for k, v in locals().items() if k not in ("self", "server")}
            n = len(self.deals)
            self.deals.append({**deal, "id": f"u{n}", "externalDealId": f"IAB-{n}", "sellerStatus": 2})
            return json.dumps({"success": True, "deal": self.deals[-1]})

        @server.tool()
        def deals_list(page: int = 1, pageSize: int = 20) -> str:
            return json.dumps({"success": True, "deals": self.deals[(page - 1) * pageSize :][:pageSize]})

        @server.tool()
        def deals_send(dealId: str, providerId: str, seatId: str) -> str:
            if self.refuse_send:
                return json.dumps({"success": False, "error": "Provider not available: ttd"})
            self.sent.append((dealId, seatId))
            return json.dumps({"success": True})

        @server.tool()
        def deals_status(dealId: str) -> str:
            return json.dumps({"success": True, "deal": self.deals[int(dealId[1:])]})

        @server.tool()
        def deals_pause(dealId: str, reason: str = "") -> str:
            self.deals[int(dealId[1:])]["sellerStatus"] = 1
            return json.dumps({"success": True})


def iab(fake: DealsServer, provider="ttd") -> DealAdapter:
    live = LiveDealsApi("", "harbor.example", "Harbor", provider=provider, server=fake.server)
    return DealAdapter("iab_deals", "IAB Deals API", live, Kept())


async def test_the_deals_api_deal_is_sent_to_the_buyers_seat():
    fake = DealsServer()
    adapter = iab(fake)
    [ref] = await adapter.record(order(line(targeting={"geo": ["US", "CA"], "device": ["mobile"]})))
    [deal] = fake.deals
    assert (deal["priceType"], deal["guar"], deal["countries"]) == (3, 1, ["USA", "CAN"])
    assert (ref["deal_id"], ref["by_hand"]) == ("IAB-0", "devices (mobile)")
    assert fake.sent == [("u0", "s1")]
    await adapter.cancel(order(line()))
    assert deal["sellerStatus"] == 1


async def test_a_retry_sends_the_deal_that_was_made_and_finds_one_whose_answer_was_lost():
    fake = DealsServer()
    adapter = iab(fake)
    fake.refuse_send = True
    with pytest.raises(AdapterError, match="refused deals_send: Provider not available"):
        await adapter.record(order(line()))
    fake.refuse_send = False
    [ref] = await adapter.record(order(line()))
    assert len(fake.deals) == 1 and fake.sent == [("u0", "s1")]
    assert await iab(fake).record(order(line())) == [ref]  # nothing kept, so found by name
    assert len(fake.deals) == 1


async def test_a_region_is_not_widened_to_its_country():
    fake = DealsServer()
    [ref] = await iab(fake).record(order(line(targeting={"geo": ["US-NY"]})))
    assert fake.deals[0]["countries"] == [] and ref["by_hand"] == "places (US-NY)"


# --- Google private auctions -----------------------------------------------------------------


class Token:
    async def token(self) -> str:
        return "g"


class Google:
    def __init__(self) -> None:
        self.auctions: list[dict] = []
        self.deals: list[dict] = []
        self.lose_answer = False

    def __call__(self, r: httpx.Request) -> httpx.Response:
        assert r.headers["authorization"] == "Bearer g"
        path, body = r.url.path.removeprefix("/v1/"), json.loads(r.content) if r.content else {}
        want = r.url.params.get("filter", "")
        if path == "networks/42":
            return httpx.Response(200, json={"timeZone": "America/New_York"})
        kind = path.split("/")[2]
        if kind == "programmaticBuyers":
            rows = [
                {"name": f"{path}/9", "buyerAccountId": "9", "displayName": "Alpha"},
                {"name": f"{path}/10", "partnerClientId": "s1", "displayName": "Alpha DV"},
            ]
            return httpx.Response(200, json={kind: rows})
        if kind == "geoTargets":
            assert want == 'regionCode = "US" AND type = "Country"'
            return httpx.Response(200, json={kind: [{"name": "networks/42/geoTargets/2840"}]})
        rows = self.auctions if kind == "privateAuctions" else self.deals
        if r.method == "GET" and path.count("/") == 2:
            return httpx.Response(
                200, json={kind: [x for x in rows if any(f'"{v}"' in want for v in x.values())]}
            )
        if r.method == "POST":
            rows.append({**body, "name": f"{path}/{len(rows) + 1}"})
            if kind == "privateAuctionDeals":
                rows[-1] |= {"externalDealId": f"98765{len(rows)}", "status": "PENDING"}
                if self.lose_answer:
                    self.lose_answer = False
                    raise httpx.ReadTimeout("lost")
            return httpx.Response(200, json=rows[-1])
        deal = next(x for x in rows if x["name"] == path)
        if r.method == "PATCH":
            assert set(r.url.params["updateMask"].split(",")) == set(body)
            deal |= body
        return httpx.Response(200, json=deal)


def google(fake: Google) -> DealAdapter:
    live = LiveGoogleDeals("42", Token(), httpx.MockTransport(fake))  # type: ignore[arg-type]
    return DealAdapter("google_deals", "Google private auctions", live, Kept(), ("private_auction",))


async def test_google_makes_an_auction_with_one_deal_under_its_own_id():
    fake = Google()
    adapter = google(fake)
    auction = line("b", "private_auction", targeting={"geo": ["US"], "daypart": {"x": 1}})
    [ref] = await adapter.record(order(line(), auction))
    assert ref["deal_id"] == "987651" and ref["line_item_id"] == "b"
    assert ref["by_hand"] == "dayparts"
    [deal] = fake.deals
    assert deal["programmaticBuyer"] == "networks/42/programmaticBuyers/10"
    assert deal["floorPrice"] == {"currencyCode": "USD", "units": "12", "nanos": 500_000_000}
    assert deal["targeting"]["inventoryTargeting"]["targetedAdUnits"][0]["adUnit"] == "networks/42/adUnits/31"
    assert deal["targeting"]["geoTargeting"] == {"targetedGeos": ["networks/42/geoTargets/2840"]}
    ends = datetime.fromisoformat(deal["endTime"])
    assert ends.minute == 59 and ends.date() == END + timedelta(days=1)  # late evening in New York, in UTC

    await adapter.change(order(line("b", "private_auction", agreed_rate=14)))
    assert deal["floorPrice"]["units"] == "14"
    await adapter.cancel(order(auction))
    assert datetime.fromisoformat(deal["endTime"]) < datetime.now(UTC) + timedelta(minutes=2)
    assert datetime.fromisoformat(deal["startTime"]) < datetime.fromisoformat(deal["endTime"])


async def test_google_finds_a_deal_whose_answer_was_lost():
    fake = Google()
    fake.lose_answer = True
    adapter = google(fake)
    with pytest.raises(AdapterError, match="could not be reached"):
        await adapter.record(order(line("b", "private_auction")))
    [ref] = await adapter.record(order(line("b", "private_auction")))
    assert ref["deal_id"] == "987651" and len(fake.deals) == len(fake.auctions) == 1


@pytest.mark.parametrize(
    ("request_", "error"),
    [
        (order(line("b", "private_auction"), seats=()), "no DSP seat"),
        (order(line("b", "private_auction"), seats=("x",)), "no buyer with seat x"),
        (order(line("b", "private_auction"), seats=("9", "s1")), r"more than one buyer \(Alpha, Alpha DV\)"),
        (order(line("b", "private_auction", inventory_refs=["au-home"])), "ad units in Ad Manager"),
    ],
)
async def test_google_refuses_before_making_anything(request_, error):
    fake = Google()
    with pytest.raises(AdapterError, match=error):
        await google(fake).record(request_)
    assert fake.auctions == fake.deals == []
