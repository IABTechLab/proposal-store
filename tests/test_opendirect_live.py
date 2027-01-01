"""The live OpenDirect client against a stand-in that keeps only what the 2.1 spec requires. No publisher's
OMS was used."""

from __future__ import annotations

import json
from datetime import date

import httpx
import pytest

from proposal_store.adapters.base import BookLine, BookRequest, NotSupported
from proposal_store.adapters.opendirect import LiveOpenDirectTransport, OpenDirectAdapter
from proposal_store.errors import AdapterError
from proposal_store.models import BookedLine, Booking, Commitment


class Oms:
    """Drops `ext`, makes its own ids, and answers a booking with PendingBooking."""

    def __init__(self) -> None:
        self.rows: dict[str, list[dict]] = {}
        self.fail_line = 0
        self.booked = "PendingBooking"

    def __call__(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["accesstoken"] == "tok"
        path = req.url.path.removeprefix("/v2.1")
        if path == "/products":
            return httpx.Response(200, json={"products": [{"id": "top", "name": "Top"}]})
        if path.endswith("/stats"):
            return httpx.Response(200, json={"stats": [{"impressions": 10}, {"impressions": 25}]})
        parent, _, last = path.rpartition("/")
        if req.method == "POST":
            if last == "lines" and self.fail_line == len(self.rows.get(path, [])) + 1:
                return httpx.Response(500)
            body = json.loads(req.content)
            body.pop("ext", None)
            body["id"] = 100 + sum(map(len, self.rows.values()))
            if last == "lines":
                body["bookingstatus"] = "Draft"
            self.rows.setdefault(path, []).append(body)
            return httpx.Response(200, json=body)
        if path in self.rows or last in ("organizations", "accounts", "orders", "lines", "creatives"):
            return httpx.Response(200, json={last: self.rows.get(path, [])})
        if last == "assignments":
            return httpx.Response(200, json={last: []})
        row = next(r for r in self.rows[parent] if str(r["id"]) == last)
        if req.method == "PATCH":
            action = req.url.query.decode()
            row["bookingstatus"] = {"book": self.booked, "reserve": "Reserved", "cancel": "Canceled"}[action]
            if self.booked == "Declined":
                row["statechangereason"] = "sold out"
        return httpx.Response(200, json=row)

    def of(self, kind: str) -> list[dict]:
        return [r for path, rows in self.rows.items() if path.endswith(kind) for r in rows]


@pytest.fixture
def server() -> Oms:
    return Oms()


@pytest.fixture
def oms(server) -> OpenDirectAdapter:
    live = LiveOpenDirectTransport("https://oms.example/v2.1", "tok", http=httpx.MockTransport(server))
    return OpenDirectAdapter(live, "pub-1")


def order(*lines: str) -> BookRequest:
    return BookRequest(
        idempotency_key="k",
        correlation_id="c",
        proposal_id="p",
        buyer_id="alpha",
        buyer_name="Agency Alpha",
        advertiser="volt",
        flight_start=date(2027, 1, 4),
        flight_end=date(2027, 1, 31),
        lines=[
            BookLine(
                line_item_id=x,
                name=x,
                channel="display",
                deal_id=f"OP-{x}",
                mechanism="direct_io",
                cost_method="CPM",
                agreed_rate=10.0,
                currency="USD",
                units=5000,
                amount=50.0,
                inventory_refs=["top"],
            )
            for x in lines
        ],
    )


async def test_an_order_is_placed_and_survives_an_oms_that_drops_ext(oms, server):
    refs = await oms.book(order("a", "b"))
    assert [r.line_item_id for r in refs] == ["a", "b"]
    assert {o["name"] for o in server.of("/organizations")} == {"Agency Alpha", "volt"}
    [placed] = server.of("/orders")
    assert placed["publisherid"] == "pub-1"
    line = server.of("/lines")[0]
    assert (line["qty"], line["rate"], line["cost"], line["ratetype"]) == (5000, 10.0, 50.0, "CPM")
    assert {li["bookingstatus"] for li in server.of("/lines")} == {"PendingBooking"}
    assert await oms.book(order("a", "b")) == refs and len(server.of("/lines")) == 2


async def test_a_retry_adds_only_the_line_that_is_missing(oms, server):
    server.fail_line = 2
    with pytest.raises(AdapterError, match="answered 500"):
        await oms.book(order("a", "b"))
    server.fail_line = 0
    refs = await oms.book(order("a", "b"))
    assert [r.line_item_id for r in refs] == ["a", "b"]
    assert len(server.of("/orders")) == 1 and len(server.of("/lines")) == 2


async def test_a_declined_line_fails_with_the_reason(oms, server):
    server.booked = "Declined"
    with pytest.raises(AdapterError, match="left a Declined: sold out"):
        await oms.book(order("a"))


async def test_cancel_works_and_a_change_is_made_in_the_oms(oms, server):
    await oms.book(order("a"))
    with pytest.raises(NotSupported, match="make this change there"):
        await oms.change(order("a"))
    await oms.cancel(order("a"))
    await oms.cancel(order("a"))
    assert server.of("/lines")[0]["bookingstatus"] == "Canceled"


async def test_creative_and_delivery(oms, server):
    await oms.book(order("a"))
    booking = Booking(
        booking_id="b",
        proposal_id="p",
        template_id="t",
        state="booked",
        buyer_id="alpha",
        idempotency_key="k",
        correlation_id="c",
        commitment=Commitment(
            amount=50, flight_start="2027-01-04", flight_end="2027-01-31", idempotency_key="booking-k"
        ),
        lines=[
            BookedLine(
                line_item_id="a", amount=50, units=5000, agreed_rate=10, cost_method="CPM", deal_id="OP-a"
            )
        ],
        total=50,
    )
    creative = {
        "asset_id": "x1",
        "line_item_id": "a",
        "format_ref": "display/300x250",
        "url_or_tag": "https://cdn.example/x",
    }
    refs = await oms.traffic(booking, [creative])
    [made] = server.of("/creatives")
    assert refs == {"x1": str(made["id"])}
    assert made["ad"] == {"display": {"adm": "https://cdn.example/x", "w": 300, "h": 250}}
    [status] = await oms.status(booking)
    assert status.delivered_units == 25  # the latest count, not the sum
