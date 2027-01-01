"""/mcp: the buyer API as MCP tools over Streamable HTTP, driven by the SDK's own client."""

from __future__ import annotations

from contextlib import asynccontextmanager

import httpx
import httpx2
import pytest
from buyer import Passported
from conftest import template_input, to
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from proposal_store.api import create_app
from proposal_store.api.mcp_server import TOOLS, commitment_key

BASE = "http://store.test"


@pytest.fixture
async def env(store):
    t = await store.book.shelve(template_input(), "operator:test")
    alpha, beta = await store.distribution.issue(
        t.template_id, [to("buyer", "alpha"), to("buyer", "beta")], "operator:test"
    )
    app = create_app(store)
    keys = {
        "alpha": Passported(store),
        "beta": Passported(store, "beta"),
        "operator": store.identity.mint_key("operator", "admin"),
        "route": store.identity.mint_key("route", "ssp"),
    }
    return app, keys, alpha.proposal_id, beta.proposal_id


@asynccontextmanager
async def connect(app, auth: Passported):
    """An MCP client for one buyer's passport, with the app running (its lifespan runs the MCP sessions)."""
    http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), auth=auth)
    async with app.router.lifespan_context(app), http:
        async with Client(streamable_http_client(f"{BASE}/mcp", http_client=http)) as client:
            yield client


async def post(app, **headers: str) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as c:
        return await c.post(
            "/mcp",
            headers={"accept": "application/json, text/event-stream", **headers},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )


async def test_offers_the_shared_tools_with_their_descriptions_and_hints(env):
    app, keys, _, _ = env
    async with connect(app, keys["alpha"]) as c:
        tools = (await c.list_tools()).tools
        assert sorted(t.name for t in tools) == sorted(TOOLS["tools"])
        accept = next(t for t in tools if t.name == "accept")
        assert accept.description == TOOLS["tools"]["accept"]["description"]
        assert accept.annotations.destructive_hint is True
        assert sorted(accept.input_schema["required"]) == [
            "amount",
            "flight_end",
            "flight_start",
            "proposal_id",
            "version",
        ]
        props = accept.input_schema["properties"]
        assert props["flight_start"]["description"] == TOOLS["tools"]["accept"]["params"]["flight_start"]
        assert "ctx" not in props
        assert next(t for t in tools if t.name == "get_proposal").annotations.read_only_hint is True
        assert "find_proposals" in (c.instructions or "")


async def test_finds_quotes_and_books_once_however_often_the_agent_retries(env, store):
    app, keys, alpha_id, _ = env
    async with connect(app, keys["alpha"]) as c:
        found = await c.call_tool("find_proposals", {"channels": ["display"]})
        assert [p["proposal_id"] for p in found.structured_content["proposals"]] == [alpha_id]
        assert found.structured_content["proposals"][0]["line_items"][0]["pricing"][0]["gross_rate"] == 20

        full = await c.call_tool("get_proposal", {"proposal_id": alpha_id})
        assert "floor" not in full.structured_content["line_items"][0]["pricing"][0], "floors stay hidden"

        quote = await c.call_tool(
            "quote", {"proposal_id": alpha_id, "amount": 50_000, "line_item_ids": ["disp"]}
        )
        assert not quote.is_error
        assert quote.structured_content["lines"][0]["line_item_id"] == "disp"

        args = {
            "proposal_id": alpha_id,
            "amount": 50_000,
            "flight_start": "2026-12-01",
            "flight_end": "2026-12-31",
            "line_item_ids": ["disp"],
            "version": full.structured_content["version"],
        }
        first = await c.call_tool("accept", args)
        again = await c.call_tool("accept", args)
        assert not first.is_error, first.content[0].text
        assert again.structured_content["booking_id"] == first.structured_content["booking_id"]
        assert len(store.book.bookings()) == 1

        status = await c.call_tool("proposal_status", {"proposal_id": alpha_id})
        assert status.structured_content["booking"]["booking_id"] == first.structured_content["booking_id"]


async def test_explains_refusals_the_way_the_api_gives_them(env):
    app, keys, alpha_id, beta_id = env
    async with connect(app, keys["alpha"]) as c:
        missing = await c.call_tool("get_proposal", {"proposal_id": beta_id})
        assert missing.is_error and missing.content[0].text.startswith("The store answered 404: ")
        small = await c.call_tool(
            "accept",
            {
                "proposal_id": alpha_id,
                "amount": 10,
                "flight_start": "2026-12-01",
                "flight_end": "2026-12-31",
                "version": 1,
            },
        )
        assert (
            small.content[0].text
            == "The store answered 422: disp: 5.00 is below the minimum budget of 1,000.00"
        )
        negative = await c.call_tool("quote", {"proposal_id": alpha_id, "amount": -5})
        assert negative.content[0].text.startswith(
            "The store answered 422: the request body is not valid — amount: "
        )


async def test_shows_each_buyer_only_its_own_proposals(env):
    app, keys, _, beta_id = env
    async with connect(app, keys["beta"]) as c:
        found = await c.call_tool("find_proposals", {})
        assert [p["proposal_id"] for p in found.structured_content["proposals"]] == [beta_id]


async def test_needs_a_passport_or_a_route_key(env):
    app, keys, _, _ = env
    none = await post(app)
    assert none.status_code == 401 and "Buyer Passport" in none.json()["message"]
    assert (await post(app, authorization="Bearer ps_b_nope")).status_code == 401
    assert (await post(app, authorization=f"Bearer {keys['operator']}")).status_code == 403
    http = httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), headers={"authorization": f"Bearer {keys['route']}"}
    )
    async with app.router.lifespan_context(app), http:
        async with Client(streamable_http_client(f"{BASE}/mcp", http_client=http)) as c:
            assert not (await c.call_tool("find_proposals", {})).is_error


def test_the_accept_key_is_stable():
    c = {
        "proposal_id": "prop_1",
        "amount": 3000.0,
        "flight_start": "2026-12-01",
        "flight_end": "2026-12-31",
        "line_item_ids": ["disp"],
        "selections": {"disp": {"formats": ["display/300x250"]}},
        "settings": None,
    }
    assert commitment_key(c) == commitment_key({**c, "amount": 3000})
    assert commitment_key(c) != commitment_key({**c, "amount": 3001})
    assert commitment_key(c) == "mcp-7fecb9e781c11d2295879009ccdfa136"
