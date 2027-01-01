"""The live FreeWheel client against a stand-in of its documented V4 API. No FreeWheel account was used."""

from __future__ import annotations

import json
from datetime import date

import httpx
import pytest
from conftest import make_store

from proposal_store.adapters import EXECUTION_TYPES, Connection
from proposal_store.adapters.base import BookLine, BookRequest
from proposal_store.adapters.freewheel import FreeWheelAdapter, LiveFreeWheelTransport
from proposal_store.errors import AdapterError, Invalid

ZONE = "(GMT-05:00) America - New York"


class FreeWheel:
    def __init__(self) -> None:
        self.deals: dict[int, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.fail: set[str] = set()

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        self.calls.append((req.method, path))
        if path == "/auth/token":
            assert req.headers["authorization"].startswith("Basic ")
            assert b"grant_type=client_credentials" in req.content
            return httpx.Response(200, json={"access_token": "t", "expires_in": 604800})
        assert req.headers["authorization"] == "Bearer t"
        if path.endswith("/inventory_packages"):
            return httpx.Response(200, json={"inventory_packages": [{"id": 77, "name": "News"}], "total": 1})
        if path.endswith("/buyers"):
            items = [
                {"id": "9", "external_seat_id": "s1", "buyer_platform": "TTD", "status": "ACTIVE"},
                {"id": "10", "external_seat_id": "s2", "buyer_platform": "TTD", "status": "ACTIVE"},
                {"id": "11", "external_seat_id": "s2", "buyer_platform": "DV360", "status": "ACTIVE"},
            ]
            return httpx.Response(200, json={"data": {"items": items, "total": 3}})
        tail = path.removeprefix("/services/v4/programmatic/deals").strip("/").split("/")
        if tail == [""] and req.method == "GET":
            rows = [d for d in self.deals.values() if d["name"] == req.url.params["name"]]
            return httpx.Response(200, json={"data": {"items": rows, "total": len(rows)}})
        if tail == [""]:
            made = {**json.loads(req.content), "id": str(500 + len(self.deals)), "status": "INACTIVE"}
            made["external_deal_id"] = "FW-generated"
            self.deals[int(made["id"])] = made
            return httpx.Response(200, json={"data": made})
        deal = self.deals[int(tail[0])]
        verb = tail[1] if len(tail) > 1 else req.method
        if verb in self.fail:
            return httpx.Response(400, json={"error": {"message": "pricing is required"}})
        if verb == "PATCH":
            deal |= json.loads(req.content)
        elif verb in ("activate", "deactivate"):
            deal["status"] = "ACTIVE" if verb == "activate" else "INACTIVE"
        return httpx.Response(200, json={"data": deal})


def adapter(fake: FreeWheel, **kw) -> FreeWheelAdapter:
    live = LiveFreeWheelTransport("id", "shh", ["31"], ZONE, http=httpx.MockTransport(fake), **kw)
    return FreeWheelAdapter(live, "4242")


def order(seats=("s1",), units=1000, **line) -> BookRequest:
    fields = {
        "line_item_id": "ctv",
        "name": "News CTV",
        "channel": "ctv",
        "deal_id": "OP-1",
        "mechanism": "programmatic_guaranteed",
        "cost_method": "CPM",
        "agreed_rate": 30.0,
        "currency": "USD",
        "units": units,
        "amount": 30.0,
        "inventory_refs": ["77"],
        **line,
    }
    return BookRequest(
        idempotency_key="k",
        correlation_id="c",
        proposal_id="p",
        buyer_id="b",
        buyer_name="Volt",
        buyer_seats=list(seats),
        flight_start=date(2027, 1, 4),
        flight_end=date(2027, 1, 31),
        lines=[BookLine(**fields)],
    )


async def test_a_line_becomes_an_active_deal_under_the_stores_id():
    fake = FreeWheel()
    fw = adapter(fake)
    [ref] = await fw.book(order(targeting={"frequency_cap": {"max": 3, "period": "day"}}))
    [deal] = fake.deals.values()
    assert ref.deal_id == "OP-1" and ref.external_references[0]["id"] == deal["id"]
    assert (deal["external_deal_id"], deal["status"]) == ("OP-1", "ACTIVE")
    assert deal["deal_type"] == "PROGRAMMATIC_GUARANTEED_DEAL"
    assert deal["buyers"] == {"valid": True, "value": [9]}
    assert deal["pricing"] == {"model": "FIXED", "price": 30.0, "currency_override": "USD"}
    assert deal["schedule"] == {
        "start_time": "2027-01-04T00:00",
        "end_time": "2027-01-31T23:59",
        "time_zone": ZONE,
    }
    assert deal["volume"]["impression_goal"] == "1000"
    assert deal["content_targeting"] == {"inventory_packages": {"include": [77]}}
    assert deal["frequency_caps"] == {"items": [{"value": 3, "period": 1440, "type": "TIME"}]}
    assert fake.calls.count(("POST", "/auth/token")) == 1  # the token is kept

    await fw.book(order())
    assert len(fake.deals) == 1


async def test_a_retry_finishes_a_half_made_deal():
    fake = FreeWheel()
    fw = adapter(fake)
    fake.fail = {"PATCH"}
    with pytest.raises(AdapterError, match="400: pricing is required"):
        await fw.book(order())
    fake.fail = set()
    await fw.book(order())
    [deal] = fake.deals.values()
    assert (deal["external_deal_id"], deal["status"]) == ("OP-1", "ACTIVE")


async def test_change_and_cancel():
    fake = FreeWheel()
    fw = adapter(fake)
    await fw.book(order())
    changed = order(units=2000, agreed_rate=31.0)
    await fw.change(changed)
    [deal] = fake.deals.values()
    assert (deal["volume"]["impression_goal"], deal["pricing"]["price"]) == ("2000", 31.0)
    await fw.cancel(changed)
    await fw.cancel(changed)
    assert deal["status"] == "INACTIVE"
    assert sum(path.endswith("deactivate") for _, path in fake.calls) == 1


@pytest.mark.parametrize(
    ("request_", "error"),
    [
        (order(seats=()), "no DSP seat"),
        (order(seats=("nope",)), "no active buyer with seat nope"),
        (order(seats=("s2",)), "more than one buyer platform"),
        (order(inventory_refs=["78"]), "no FreeWheel inventory"),
        (order(targeting={"geo": ["US"]}), "places cannot be targeted"),
    ],
)
async def test_what_it_cannot_book_is_refused_before_a_deal_is_made(request_, error):
    fake = FreeWheel()
    with pytest.raises(AdapterError, match=error):
        await adapter(fake).book(request_)
    assert fake.deals == {}


async def test_the_platform_setting_picks_the_seat():
    fake = FreeWheel()
    await adapter(fake, platform="dv360").book(order(seats=("s2",)))
    [deal] = fake.deals.values()
    assert deal["buyers"]["value"] == [11]


def test_live_settings_go_together(clock, gam, deals):
    store = make_store(clock, gam, deals)
    conn = Connection(connection_id="fw", name="FW", type="freewheel", config={"client_id": "x"})
    with pytest.raises(Invalid, match="client secret and ad unit ids and time zone"):
        store.connections.save(conn)
    assert EXECUTION_TYPES["freewheel"].live_available
