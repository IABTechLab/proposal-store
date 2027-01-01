"""/openapi.json and /docs: every route described, nothing described that isn't a route, each route's
key as documented."""

from __future__ import annotations

import httpx
import pytest
from fastapi.routing import APIRoute

from proposal_store.api import admin, buyer, create_app
from proposal_store.api.deps import counterparty, operator
from proposal_store.api.openapi import METHODS, key, meta, operation_id

BASE = "http://store.test"


@pytest.fixture
def doc(store):
    return create_app(store).openapi()


def routes() -> dict[str, APIRoute]:
    """Every buyer and admin route by its operations.json key."""
    return {
        key(m, r.path_format): r
        for router in (buyer.router, admin.router)
        for r in router.routes
        for m in r.methods
    }


def needs(route: APIRoute) -> str:
    calls = {d.call for d in route.dependant.dependencies}
    return "operator" if operator in calls else "buyer" if counterparty in calls else "none"


def test_every_route_is_described_and_only_routes(doc):
    served = {key(m, p) for p, item in doc["paths"].items() for m in item if m in METHODS}
    described = set(meta()["operations"])
    assert served - described == set(), "routes missing from api/docs/operations.json"
    assert described - served == set(), "described but not served"


def test_each_route_needs_the_key_it_documents():
    ops = meta()["operations"]
    for k, route in routes().items():
        assert ops[k]["auth"] == needs(route), k
    for k in ("GET /health", "GET /.well-known/openproposal"):
        assert ops[k]["auth"] == "none"


def test_every_query_parameter_is_described(doc):
    """Each query parameter is listed in operations.json."""
    ops = meta()["operations"]
    for path, item in doc["paths"].items():
        for m, op in item.items():
            query = {p["name"] for p in op.get("parameters", []) if p["in"] == "query"}
            assert query == set(ops[key(m, path)].get("params", {})), key(m, path)


def test_the_document_carries_the_shared_words(doc):
    m = meta()
    assert doc["info"]["title"] == "Proposal Store" and doc["tags"] == m["tags"]
    assert list(doc["components"]["securitySchemes"]) == ["bearer"]
    assert "HTTPValidationError" not in doc["components"]["schemas"]
    accept = doc["paths"]["/op/v1/proposals/{proposal_id}/accept"]["post"]
    assert accept["operationId"] == "post_op_v1_proposals_proposal_id_accept"
    assert accept["operationId"] == operation_id("post", "/op/v1/proposals/{proposal_id}/accept")
    assert accept["tags"] == ["Buyer · Proposals"] and accept["security"] == [{"bearer": []}]
    assert accept["summary"] == m["operations"]["POST /op/v1/proposals/{proposal_id}/accept"]["summary"]
    assert accept["requestBody"]["content"]["application/json"]["schema"]["$ref"].endswith("/Commitment")
    assert set(accept["responses"]) == {"201", "4XX"}
    assert doc["paths"]["/.well-known/openproposal"]["get"]["security"] == []
    assert "text/csv" in doc["paths"]["/admin/v1/reports.csv"]["get"]["responses"]["200"]["content"]


async def test_docs_are_served_without_a_key(store):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(store)), base_url=BASE) as c:
        r = await c.get("/openapi.json")
        assert r.status_code == 200 and r.json()["openapi"].startswith("3.1")
        page = await c.get("/docs")
        assert page.status_code == 200
        assert "/openapi.json" in page.text and "swagger-ui-dist@5.17.14" in page.text
        assert (await c.get("/redoc")).status_code == 404
