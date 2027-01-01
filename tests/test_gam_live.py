"""The live GAM transport against a fake GAM network that speaks the same SOAP (no network calls).

The fake keeps orders, line items, companies and creatives in memory and answers the calls the
transport makes; `FakeGam.fail` makes one method fail once, to test retries."""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any
from xml.etree import ElementTree as ET

import httpx
import pytest
from conftest import add_parties, make_store
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from proposal_store.adapters import BookLine, BookRequest, Connection, GamAdapter
from proposal_store.adapters.base import NotYet
from proposal_store.adapters.gam.live import NS, GamSoap, LiveGamTransport, ServiceAccount, many, parse, xml
from proposal_store.errors import AdapterError, Invalid
from proposal_store.models import BookedLine, Booking, BookingState, Commitment
from proposal_store.testing import check_execution_adapter

SOAP = "{http://schemas.xmlsoap.org/soap/envelope/}"


def key_json() -> str:
    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return json.dumps(
        {
            "type": "service_account",
            "client_email": "store@example.iam.gserviceaccount.com",
            "token_uri": "https://oauth2.example/token",
            "private_key": pem.decode(),
        }
    )


KEY = key_json()


class FakeGam:
    def __init__(self) -> None:
        self.next = 100
        self.orders: dict[str, dict[str, Any]] = {}
        self.line_items: dict[str, dict[str, Any]] = {}
        self.companies: dict[str, dict[str, Any]] = {}
        self.creatives: dict[str, dict[str, Any]] = {}
        self.licas: list[tuple[str, str]] = []
        self.calls: list[str] = []
        self.fail: dict[str, str] = {}  # method -> fault string, once
        self.tokens = 0
        self.report_queries: list[dict[str, Any]] = []
        self.report_csv = ""
        self.job_polls = 0
        self.units = [
            {"id": "1", "name": "root", "status": "ACTIVE"},
            {
                "id": "21",
                "parentId": "1",
                "name": "Homepage",
                "adUnitCode": "home",
                "adUnitSizes": [
                    {"fullDisplayString": "300x250", "environmentType": "BROWSER"},
                    {"fullDisplayString": "728x90", "environmentType": "BROWSER"},
                ],
            },
            {
                "id": "22",
                "parentId": "1",
                "name": "Video player",
                "adUnitSizes": [{"fullDisplayString": "640x480", "environmentType": "VIDEO_PLAYER"}],
            },
        ]

        self.segments: list[dict[str, Any]] = []
        self.segment_queries: list[str] = []

    def id(self) -> str:
        self.next += 1
        return str(self.next)

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "storage.example":  # a report download URL
            return httpx.Response(200, text=self.report_csv)
        if request.url.host == "oauth2.example":
            self.tokens += 1
            return httpx.Response(200, json={"access_token": f"token-{self.tokens}", "expires_in": 3600})
        assert request.headers["authorization"].startswith("Bearer token-")
        body = ET.fromstring(request.content).find(f"{SOAP}Body")
        call = list(body)[0]
        method = call.tag.split("}")[-1]
        self.calls.append(method)
        if method in self.fail:
            fault = self.fail.pop(method)
            text = f'<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body><soap:Fault><faultcode>soap:Server</faultcode><faultstring>{fault}</faultstring></soap:Fault></soap:Body></soap:Envelope>'  # noqa: E501
            return httpx.Response(500, text=text)
        args = {child.tag.split("}")[-1]: child for child in call}
        rval = getattr(self, method)({k: parse(v) for k, v in args.items()}, args)
        inner = "" if rval is None else xml("rval", rval)
        return httpx.Response(
            200,
            text=f'<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>'
            f'<{method}Response xmlns="{NS}">{inner}</{method}Response></soap:Body></soap:Envelope>',
        )

    @staticmethod
    def values(stmt: dict[str, Any]) -> dict[str, str]:
        return {v["key"]: v["value"]["value"] for v in many(stmt.get("values"))}

    @staticmethod
    def page(results: list[dict[str, Any]]) -> dict[str, Any]:
        return {"totalResultSetSize": len(results), "startIndex": 0, "results": results or None}

    # --- services ----------------------------------------------------------------------------

    def getCurrentNetwork(self, a, raw):  # noqa: N802
        return {"networkCode": "3790", "effectiveRootAdUnitId": "1", "timeZone": "America/New_York"}

    def getCurrentUser(self, a, raw):  # noqa: N802
        return {"id": "555", "roleName": "Administrator"}

    def getAdUnitsByStatement(self, a, raw):  # noqa: N802
        return self.page(self.units)

    def getAudienceSegmentsByStatement(self, a, raw):  # noqa: N802
        query = a["filterStatement"]["query"]
        self.segment_queries.append(query)
        at = int(query.rsplit("OFFSET ", 1)[1])
        assert self.values(a["filterStatement"]) == {"status": "ACTIVE", "type": "FIRST_PARTY"}
        return self.page(self.segments[at : at + 500])

    def getCompaniesByStatement(self, a, raw):  # noqa: N802
        name = self.values(a["filterStatement"])["name"]
        return self.page([c for c in self.companies.values() if c["name"] == name])

    def createCompanies(self, a, raw):  # noqa: N802
        c = {**a["companies"], "id": self.id()}
        self.companies[c["id"]] = c
        return c

    def getOrdersByStatement(self, a, raw):  # noqa: N802
        asked = self.values(a["filterStatement"])
        if "id" in asked:
            return self.page([o for o in self.orders.values() if o["id"] == asked["id"]])
        suffix = asked["name"].lstrip("%")
        return self.page([o for o in self.orders.values() if o["name"].endswith(suffix)])

    def createOrders(self, a, raw):  # noqa: N802
        o = {**a["orders"], "id": self.id(), "status": "DRAFT"}
        self.orders[o["id"]] = o
        return o

    def performOrderAction(self, a, raw):  # noqa: N802
        order = self.orders[self.values(a["filterStatement"])["id"]]
        if "ApproveOrders" in "".join(raw["orderAction"].attrib.values()):
            order["status"] = "APPROVED"
        elif "PauseOrders" in "".join(raw["orderAction"].attrib.values()):
            order["status"] = "PAUSED"
        else:
            order["isArchived"] = "true"
        return {"numChanges": 1}

    def createLineItems(self, a, raw):  # noqa: N802
        li = {**a["lineItems"], "id": self.id(), "status": "DRAFT"}
        self.line_items[li["id"]] = li
        return li

    def getLineItemsByStatement(self, a, raw):  # noqa: N802
        v = self.values(a["filterStatement"])
        if "oid" in v:
            return self.page([li for li in self.line_items.values() if li["orderId"] == v["oid"]])
        return self.page([li for li in self.line_items.values() if li["id"] == v["id"]])

    def updateLineItems(self, a, raw):  # noqa: N802
        li = a["lineItems"]
        self.line_items[li["id"]] = li
        return li

    def select(self, a, raw):  # noqa: N802
        query = a["selectStatement"]["query"]
        if "Geo_Target" in query:
            ids = {"US": "2840", "CA": "2124"}
            code = self.values(a["selectStatement"])["code"]
            rows = [{"values": [{"value": ids[code]}]}] if code in ids else []
        else:
            names = [
                ("30000", "Desktop"),
                ("30001", "Smartphone"),
                ("30002", "Tablet"),
                ("30004", "Connected TV"),
            ]
            rows = [{"values": [{"value": i}, {"value": n}]} for i, n in names]
        return {"rows": rows or None}

    def getCreativesByStatement(self, a, raw):  # noqa: N802
        v = self.values(a["filterStatement"])
        return self.page(
            [c for c in self.creatives.values() if (c["name"], c["advertiserId"]) == (v["name"], v["adv"])]
        )

    def createCreatives(self, a, raw):  # noqa: N802
        c = {**a["creatives"], "id": self.id()}
        self.creatives[c["id"]] = c
        return c

    def getLineItemCreativeAssociationsByStatement(self, a, raw):  # noqa: N802
        v = self.values(a["filterStatement"])
        hit = (v["li"], v["cr"]) in self.licas
        return self.page([{"lineItemId": v["li"], "creativeId": v["cr"]}] if hit else [])

    def runReportJob(self, a, raw):  # noqa: N802
        self.report_queries.append(a["reportJob"]["reportQuery"])
        return {"id": "9001", "reportQuery": a["reportJob"]["reportQuery"]}

    def getReportJobStatus(self, a, raw):  # noqa: N802
        self.job_polls += 1
        return "IN_PROGRESS" if self.job_polls == 1 else "COMPLETED"

    def getReportDownloadUrlWithOptions(self, a, raw):  # noqa: N802
        assert a["reportDownloadOptions"]["exportFormat"] == "CSV_DUMP"
        return "https://storage.example/report-9001.csv"

    def createLineItemCreativeAssociations(self, a, raw):  # noqa: N802
        lica = a["lineItemCreativeAssociations"]
        self.licas.append((lica["lineItemId"], lica["creativeId"]))
        return lica


@pytest.fixture
def fake() -> FakeGam:
    return FakeGam()


def adapter(fake: FakeGam, today: date = date(2026, 11, 18), **kw) -> tuple[GamAdapter, LiveGamTransport]:
    http = httpx.MockTransport(fake.handler)
    t = LiveGamTransport(GamSoap("3790", ServiceAccount(KEY, http), http), today=lambda: today, **kw)

    async def no_wait(seconds: float) -> None:
        return None

    t.sleep = no_wait
    return GamAdapter(t, "3790"), t


def request(key: str = "booking-key-1", **targeting) -> BookRequest:
    line = {
        "name": "Display",
        "channel": "display",
        "mechanism": "direct_io",
        "cost_method": "CPM",
        "agreed_rate": 12.5,
        "currency": "USD",
        "units": 100_000,
        "amount": 1250.0,
        "inventory_refs": ["21"],
    }
    return BookRequest(
        idempotency_key=key,
        correlation_id=f"c/{key}",
        proposal_id="prop_1",
        buyer_id="buyer_alpha",
        buyer_name="Alpha Agency",
        advertiser="Volt Motors",
        flight_start=date(2026, 12, 1),
        flight_end=date(2026, 12, 31),
        lines=[
            BookLine(line_item_id="disp", deal_id="OP-1", targeting=targeting, **line),
            BookLine(line_item_id="pg", deal_id="OP-2", **{**line, "mechanism": "programmatic_guaranteed"}),
        ],
    )


def booking_for(req: BookRequest, refs) -> Booking:
    return Booking(
        booking_id="bkg_1",
        proposal_id=req.proposal_id,
        template_id="tpl",
        buyer_id=req.buyer_id,
        idempotency_key=req.idempotency_key,
        state=BookingState.BOOKED,
        commitment=Commitment(
            amount=2500,
            flight_start=req.flight_start,
            flight_end=req.flight_end,
            idempotency_key=req.idempotency_key,
        ),
        lines=[
            BookedLine(
                line_item_id=r.line_item_id,
                amount=1,
                units=1,
                agreed_rate=1,
                deal_id=r.deal_id,
                external_references=r.external_references,
            )
            for r in refs
        ],
        total=2500,
        correlation_id=req.correlation_id,
    )


async def test_books_a_draft_order_with_a_line_item_per_line(fake):
    gam, _ = adapter(fake)
    refs = await gam.book(
        request(geo={"allowed": ["US"], "blocked": ["CA"]}, frequency_cap={"max": 3, "period": "day"})
    )
    [order] = fake.orders.values()
    assert order["name"].startswith("OpenProposal prop_1 · Alpha Agency [op:") and order["status"] == "DRAFT"
    assert (order["traffickerId"], fake.companies[order["advertiserId"]]["name"]) == ("555", "Volt Motors")
    disp, pg = fake.line_items.values()
    assert (disp["externalId"], disp["lineItemType"], disp["costType"]) == ("disp", "STANDARD", "CPM")
    assert disp["costPerUnit"] == {"currencyCode": "USD", "microAmount": "12500000"}
    assert disp["primaryGoal"] == {"goalType": "LIFETIME", "unitType": "IMPRESSIONS", "units": "100000"}
    assert pg["lineItemType"] == "SPONSORSHIP" and pg["primaryGoal"]["goalType"] == "DAILY"
    assert disp["startDateTimeType"] == "USE_START_DATE_TIME" and disp["startDateTime"]["date"]["day"] == "1"
    assert [p["size"]["width"] for p in disp["creativePlaceholders"]] == ["300", "728"]
    assert disp["targeting"]["geoTargeting"] == {
        "targetedLocations": {"id": "2840"},
        "excludedLocations": {"id": "2124"},
    }
    assert disp["targeting"]["inventoryTargeting"]["targetedAdUnits"]["adUnitId"] == "21"
    assert disp["frequencyCaps"] == {"maxImpressions": "3", "numTimeUnits": "1", "timeUnit": "DAY"}
    assert disp["notes"] == "OpenProposal deal_id=OP-1"
    assert [(r.line_item_id, r.deal_id) for r in refs] == [("disp", "OP-1"), ("pg", "OP-2")]
    assert [x["role"] for x in refs[0].external_references] == ["order", "line_item"]

    again = await gam.book(
        request(geo={"allowed": ["US"], "blocked": ["CA"]}, frequency_cap={"max": 3, "period": "day"})
    )
    assert [r.model_dump() for r in again] == [r.model_dump() for r in refs]
    assert (len(fake.orders), len(fake.line_items), len(fake.companies)) == (1, 2, 1)


async def test_a_retry_adds_only_the_line_items_the_first_try_missed(fake):
    gam, _ = adapter(fake)
    real = fake.createLineItems
    made = []

    def second_fails(a, raw):
        if made:
            raise AssertionError("unreachable")
        made.append(1)
        return real(a, raw)

    fake.createLineItems = second_fails  # type: ignore[method-assign]
    fake.fail = {}
    with pytest.raises(Exception):  # noqa: B017 - the second line item fails
        await gam.book(request())
    fake.createLineItems = real  # type: ignore[method-assign]
    refs = await gam.book(request())
    assert [r.line_item_id for r in refs] == ["disp", "pg"]
    assert len(fake.orders) == 1 and sorted(li["externalId"] for li in fake.line_items.values()) == [
        "disp",
        "pg",
    ]


async def test_targeting_creative_and_status_after_booking(fake):
    gam, _ = adapter(fake)
    req = request()
    refs = await gam.book(req)
    booking = booking_for(req, refs)
    assert [(s.line_item_id, s.state) for s in await gam.status(booking)] == [
        ("disp", "pending"),
        ("pg", "pending"),
    ]
    fake.line_items[refs[0].external_references[1]["id"]].update(
        status="DELIVERING", stats={"impressionsDelivered": "4200"}
    )
    assert (await gam.status(booking))[0].model_dump() == {
        "line_item_id": "disp",
        "state": "delivering",
        "delivered_units": 4200,
    }

    await gam.update_targeting(booking, {"disp": {"geo": {"allowed": ["CA"]}, "device": ["desktop", "ctv"]}})
    disp = fake.line_items[refs[0].external_references[1]["id"]]
    assert disp["name"] == "Display [disp]" and disp["costType"] == "CPM"  # the rest of the line item is kept
    assert disp["targeting"]["geoTargeting"] == {"targetedLocations": {"id": "2124"}}
    cats = disp["targeting"]["technologyTargeting"]["deviceCategoryTargeting"]["targetedDeviceCategories"]
    assert [c["id"] for c in cats] == ["30000", "30004"]

    asset = {
        "line_item_id": "disp",
        "asset_id": "a1",
        "format_ref": "display/300x250",
        "url_or_tag": "https://cdn/a1.html",
    }
    first = await gam.traffic(booking, [asset])
    assert await gam.traffic(booking, [asset]) == first
    [creative] = fake.creatives.values()
    assert creative["snippet"].startswith('<iframe src="https://cdn/a1.html" width="300" height="250"')
    assert fake.licas == [(refs[0].external_references[1]["id"], creative["id"])]
    with pytest.raises(AdapterError, match="size like 300x250"):
        await gam.traffic(booking, [{**asset, "asset_id": "v1", "format_ref": "video/30s"}])


@pytest.mark.parametrize(
    ("targeting", "error"),
    [
        ({"audiences": ["seg-1"]}, "seg-1 is not the id of a Google audience segment"),
        ({"daypart": ["mornings"]}, "cannot map dayparts targeting yet"),
        ({"geo": {"allowed": ["US-NY"]}}, "maps country codes so far, not 'US-NY'"),
        ({"device": ["fridge"]}, "no device category for 'fridge'"),
    ],
)
async def test_refuses_targeting_it_cannot_map(fake, targeting, error):
    gam, _ = adapter(fake)
    with pytest.raises(AdapterError, match=error):
        await gam.book(request(**targeting))
    assert fake.line_items == {}


async def test_refuses_lines_gam_cannot_book_as_given(fake):
    gam, _ = adapter(fake)
    with pytest.raises(AdapterError, match="CPM or CPC lines, not FLAT"):
        await gam.book(
            request().model_copy(
                update={"lines": [request().lines[0].model_copy(update={"cost_method": "FLAT"})]}
            )
        )
    with pytest.raises(AdapterError, match="no active GAM ad unit 99"):
        await gam.book(
            request("booking-key-2").model_copy(
                update={"lines": [request().lines[0].model_copy(update={"inventory_refs": ["99"]})]}
            )
        )


async def test_inventory_skips_the_root_and_tells_video_from_display(fake):
    gam, t = adapter(fake, name_prefix="OpenProposal TEST · ")
    units = await gam.source()
    assert [(u.id, u.channel, u.formats) for u in units] == [
        ("21", "display", ["300x250", "728x90"]),
        ("22", "video", ["640x480"]),
    ]
    await gam.book(request())
    [order] = fake.orders.values()
    assert order["name"].startswith("OpenProposal TEST · OpenProposal prop_1")
    await t.archive_order(order["id"])
    assert order["isArchived"] == "true"


async def test_an_order_is_approved_only_when_the_seller_asks_for_it(fake):
    gam, t = adapter(fake)
    await gam.book(request())
    [order] = fake.orders.values()
    assert order["status"] == "DRAFT"
    gam = GamAdapter(t, "3790", approve=True)
    fake.fail["performOrderAction"] = "[ServerError.SERVER_BUSY @ ]"
    with pytest.raises(AdapterError):
        await gam.book(request())
    await gam.book(request())  # the retry approves the same order, once its lines are in
    assert [o["status"] for o in fake.orders.values()] == ["APPROVED"]
    before = fake.calls.count("performOrderAction")
    await gam.book(request())
    assert fake.calls.count("performOrderAction") == before


async def test_faults_and_sign_in_errors_become_adapter_errors(fake):
    gam, _ = adapter(fake)
    fake.fail["getCurrentNetwork"] = "[AuthenticationError.NETWORK_NOT_FOUND @ ]"
    with pytest.raises(AdapterError, match="NETWORK_NOT_FOUND"):
        await gam.source()
    refused = httpx.MockTransport(lambda r: httpx.Response(400, json={"error": "invalid_grant"}))
    soap = GamSoap("3790", ServiceAccount(KEY, refused), refused)
    with pytest.raises(AdapterError, match="Google refused the GAM service account") as caught:
        await GamAdapter(LiveGamTransport(soap)).source()
    assert "PRIVATE KEY" not in caught.value.message
    with pytest.raises(AdapterError, match="not a valid JSON key") as bad:
        ServiceAccount('{"private_key": "nope"}')
    assert "nope" not in bad.value.message


async def test_the_live_transport_conforms(fake):
    gam, _ = adapter(fake)
    assert await check_execution_adapter(gam) == []


# --- the GAM connection ------------------------------------------------------------------------


def test_a_gam_connection_goes_live_with_its_key(clock, gam, deals, tmp_path):
    store = make_store(clock, gam, deals)
    add_parties(store)

    def save(cid: str = "harbor-gam", **config: str) -> Connection:
        return store.connections.save(Connection(connection_id=cid, name=cid, type="gam", config=config))

    saved = save(network_code="3790", service_account_json=KEY)
    view = store.connections.view(saved)
    assert view["mode"] == "live" and view["config"]["service_account_json"] == "••••••"
    adapter_ = store.connections.adapter(saved)
    assert isinstance(adapter_.transport, LiveGamTransport) and adapter_.label == "Google Ad Manager"
    kept = save(
        network_code="3790", service_account_json="••••••", advertiser_id="77"
    )  # the saved key is kept
    assert kept.config["service_account_json"] == KEY

    path = tmp_path / "gam.json"
    path.write_text(KEY)
    assert store.connections.view(save("by-path", network_code="3790", key_path=str(path)))["mode"] == "live"
    with pytest.raises(Invalid, match="needs its network code"):
        save("x", key_path=str(path))
    with pytest.raises(Invalid, match="cannot read the GAM key file"):
        save("x", network_code="3790", key_path=str(tmp_path / "missing.json"))
    with pytest.raises(Invalid, match="not a valid JSON key"):
        save("x", network_code="3790", service_account_json='{"oops": 1}')
    with pytest.raises(Invalid, match="needs the service account key"):
        save("x", network_code="3790", advertiser_id="77")
    types = {t["key"]: t for t in store.connections.types_view()}
    assert [f["key"] for f in types["gam"]["fields"]] == [
        "network_code",
        "service_account_json",
        "key_path",
        "advertiser_id",
        "approve_orders",
        "seller_account",
    ]


async def test_the_delivery_report_covers_only_the_stores_orders(fake):
    gam, t = adapter(fake, today=date(2026, 12, 3))
    req = request()
    refs = await gam.book(req)
    disp_id, pg_id = (r.external_references[1]["id"] for r in refs)
    order_id = refs[0].external_references[0]["id"]
    fake.report_csv = (
        "Dimension.DATE,Dimension.ORDER_ID,Dimension.LINE_ITEM_ID,Column.AD_SERVER_IMPRESSIONS,"
        "Column.AD_SERVER_CLICKS,Column.AD_SERVER_CPM_AND_CPC_REVENUE\n"
        f"2026-12-01,{order_id},{disp_id},3200,4,40000000\n"
        f"2026-12-02,{order_id},{disp_id},3300,5,41250000\n"
        f"2026-12-02,{order_id},{pg_id},1600,1,32000000\n"
        "2026-12-02,999,888,50000,70,1000000000\n"  # another order's line: not ours, left out
    )
    out = await gam.report([booking_for(req, refs)], date(2026, 12, 1), date(2026, 12, 31))
    rows = out["bkg_1"]
    assert [(r.line_item_id, r.date.isoformat(), r.impressions, r.clicks, r.revenue) for r in rows] == [
        ("disp", "2026-12-01", 3200, 4, 40.0),
        ("disp", "2026-12-02", 3300, 5, 41.25),
        ("pg", "2026-12-02", 1600, 1, 32.0),
    ]
    [query] = fake.report_queries
    assert query["statement"]["query"] == f"WHERE ORDER_ID IN ({order_id})"
    assert query["dimensions"] == ["DATE", "ORDER_ID", "LINE_ITEM_ID"]
    assert query["endDate"] == {"year": "2026", "month": "12", "day": "3"}  # never past today
    assert fake.job_polls == 2  # waited for the job


async def test_the_report_window_stays_within_gams_three_years(fake):
    _, t = adapter(fake, today=date(2026, 12, 3))
    fake.report_csv = "Dimension.DATE,Dimension.ORDER_ID,Dimension.LINE_ITEM_ID\n"
    assert await t.report(["101"], date(2020, 1, 1), date(2026, 12, 3)) == []
    assert fake.report_queries[0]["startDate"] == {"year": "2023", "month": "12", "day": "4"}
    assert await t.report(["101"], date(2027, 1, 1), date(2027, 1, 31)) == []  # all in the future: no job
    assert len(fake.report_queries) == 1
    with pytest.raises(AdapterError, match="order ids are numbers"):
        await t.report(["1 OR 1=1"], date(2026, 12, 1), date(2026, 12, 3))


async def test_a_report_job_that_fails_or_runs_long_is_an_error(fake):
    _, t = adapter(fake, today=date(2026, 12, 3))
    fake.getReportJobStatus = lambda a, raw: "FAILED"  # type: ignore[method-assign]
    with pytest.raises(AdapterError, match="report job 9001 failed"):
        await t.report(["101"], date(2026, 12, 1), date(2026, 12, 3))
    fake.getReportJobStatus = lambda a, raw: "IN_PROGRESS"  # type: ignore[method-assign]
    t.report_polls = 3
    with pytest.raises(AdapterError, match="still running"):
        await t.report(["101"], date(2026, 12, 1), date(2026, 12, 3))


async def test_an_order_change_and_a_cancel_reach_gam(fake):
    gam, _ = adapter(fake)
    order = request()
    refs = await gam.book(order)
    li_id = refs[0].external_references[1]["id"]
    before = dict(fake.line_items[li_id])
    later = order.model_copy(
        update={
            "flight_end": order.flight_end + timedelta(days=5),
            "lines": [li.model_copy(update={"units": 900_000, "agreed_rate": 18.25}) for li in order.lines],
        }
    )
    await gam.change(later)
    li = fake.line_items[li_id]
    end = later.flight_end
    assert li["endDateTime"]["date"] == {"year": str(end.year), "month": str(end.month), "day": str(end.day)}
    assert li["primaryGoal"]["units"] == "900000" and li["costPerUnit"]["microAmount"] == "18250000"
    same = ("targeting", "name", "externalId", "creativePlaceholders", "startDateTimeType")
    assert {k: li.get(k) for k in same} == {k: before.get(k) for k in same}

    await gam.transport.approve_order(li["orderId"])
    fake.calls.clear()
    await gam.cancel(later)
    await gam.cancel(later)  # repeating it does no harm
    [o] = fake.orders.values()
    assert o["status"] == "PAUSED" and o["isArchived"] == "true"
    assert fake.calls.count("performOrderAction") == 2


async def test_audience_segments_are_read_page_by_page(fake):
    gam, _ = adapter(fake)
    fake.segments = [{"id": str(n), "name": f"Segment {n}", "size": str(n * 10)} for n in range(1, 502)]
    found = await gam.audiences()
    assert len(found) == 501 and len(fake.segment_queries) == 2
    assert (found[0].ref, found[0].name, found[0].size) == ("1", "Segment 1", 10)


async def test_audiences_reach_the_line_item(fake):
    gam, _ = adapter(fake)
    await gam.book(request(audiences=["11", "12"], excluded_audiences=["13"]))
    [li] = [li for li in fake.line_items.values() if "customTargeting" in li["targeting"]]
    custom = li["targeting"]["customTargeting"]
    assert custom["logicalOperator"] == "OR" and custom["children"]["logicalOperator"] == "AND"
    assert [(c["operator"], c["audienceSegmentIds"]) for c in custom["children"]["children"]] == [
        ("IS", ["11", "12"]),
        ("IS_NOT", "13"),
    ]


async def test_an_order_google_has_no_forecast_for_is_booked_and_approved_later(fake):
    gam, transport = adapter(fake)
    gam.approve = True
    no_forecast = {"performOrderAction": "[ForecastError.NO_FORECAST_YET @ lineItem[0]]"}  # once
    fake.fail = dict(no_forecast)
    refs = await gam.book(request())
    assert refs[0].waiting_for.startswith("a forecast")
    fake.fail = dict(no_forecast)
    with pytest.raises(NotYet):
        await gam.finish("booking-key-1")
    await gam.finish("booking-key-1")
    assert (await transport.find_order("booking-key-1"))["status"] == "APPROVED"
    await gam.finish("booking-key-1")  # already approved


async def test_a_live_network_is_asked_before_anything_is_sent(fake):
    gam, _ = adapter(fake)
    assert await gam.check(request()) == []
    bad = request(audiences=["seg-1"], geo=["US-NY"], daypart=["mornings"])
    said = " ".join(await gam.check(bad))
    assert "seg-1 is not a Google audience" in said and "US-NY" in said and "dayparts" in said
    assert fake.orders == {}
