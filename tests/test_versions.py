"""Spec §4.1.2: a frozen version does not change and stays retrievable by proposal_id + version."""

from __future__ import annotations

import httpx
import pytest
from buyer import Passported
from conftest import buyer
from test_negotiation import commit, hold_req, issue

from proposal_store.api.app import create_app
from proposal_store.core.digest import record_digest
from proposal_store.errors import NotFound
from proposal_store.models import Counter

METRIC = {"line_item_id": "disp", "metric": "viewable_rate", "value": 0.72}


async def revised(store):
    """A proposal at version 3: two counters the seller agreed by rule, and a hold asked for on version 1."""
    from test_negotiation import TestRequestableFields

    _, [a, _] = await issue(store, TestRequestableFields().limits())
    held = await store.gateway.hold(a, buyer(), hold_req(20_000))
    p = await store.gateway.counter(a, buyer(), Counter(metrics=[METRIC]))
    p = await store.gateway.counter(p, buyer(), Counter(metrics=[{**METRIC, "value": 0.74}]))
    return p, held


async def test_each_version_is_kept_as_it_stood(store):
    p, held = await revised(store)
    assert p.version == 3
    levels = [
        store.book.proposal_version(p.proposal_id, v).line("disp").guarantee.metrics[0].level
        for v in (1, 2, 3)
    ]
    assert levels == [0.7, 0.72, 0.74]
    v1 = store.distribution.render(store.book.proposal_version(p.proposal_id, 1))
    assert v1["version"] == 1 and v1["line_items"][0]["hold"]["reference"] == held.hold_id
    v2 = store.distribution.render(store.book.proposal_version(p.proposal_id, 2))
    assert "hold" not in v2["line_items"][0]  # an earlier version shows the holds asked for on it
    v3 = store.distribution.render(p)
    assert v3["line_items"][0]["hold"]["reference"] == held.hold_id  # the current one shows what is live


async def test_a_kept_version_never_changes(store):
    p, _ = await revised(store)
    before = store.book.proposal_version(p.proposal_id, 2)
    await store.gateway.accept(p, buyer(), commit("versions-0001", 20_000))  # stage and booking change on v3
    assert store.book.proposal_version(p.proposal_id, 2) == before
    assert store.book.proposal(p.proposal_id).version == 3


async def test_a_version_that_does_not_exist_is_not_found(store):
    p, _ = await revised(store)
    with pytest.raises(NotFound, match="no version 4; it is at version 3"):
        store.book.proposal_version(p.proposal_id, 4)
    store.storage._db.execute("DELETE FROM documents WHERE collection = 'proposal_versions'")  # saved before
    with pytest.raises(NotFound, match="not on record"):
        store.book.proposal_version(p.proposal_id, 1)


async def test_the_buyer_reads_a_version_over_http_and_can_check_its_digest(store):
    p, _ = await revised(store)
    transport = httpx.ASGITransport(app=create_app(store))
    async with httpx.AsyncClient(transport=transport, base_url="http://s", auth=Passported(store)) as c:
        url = f"/op/v1/proposals/{p.proposal_id}"
        assert (await c.get(url)).json()["version"] == 3
        old = (await c.get(url, params={"version": 2})).json()
        assert old["version"] == 2 and old["line_items"][0]["guarantee"]["metrics"][0]["level"] == 0.72
        assert (await c.get(url, params={"version": 3})).json() == (await c.get(url)).json()
        missing = await c.get(url, params={"version": 7})
        assert missing.status_code == 404 and missing.json()["details"] == {"version": 3}
        assert (await c.get(url, params={"version": 0})).status_code == 422
        # what a version says is fixed, so a digest worked out from it does not move
        assert record_digest(old, ["disp"]) == record_digest(
            (await c.get(url, params={"version": 2})).json(), ["disp"]
        )
    async with httpx.AsyncClient(
        transport=transport, base_url="http://s", auth=Passported(store, "beta")
    ) as c:
        assert (await c.get(f"/op/v1/proposals/{p.proposal_id}", params={"version": 1})).status_code == 404
