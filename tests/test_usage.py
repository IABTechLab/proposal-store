"""Lists read each pool once (`Usage`), and answer the same as working out every line on its own."""

from __future__ import annotations

import httpx
import pytest
from conftest import buyer, template_input, to

from proposal_store.api import create_app
from proposal_store.core.usage import Usage
from proposal_store.models import Commitment, HoldRequest, TemplateInput
from proposal_store.seed import load_demo


def pooled(pool: str) -> TemplateInput:
    body = template_input().model_dump(mode="json")
    body["line_items"][0] |= {"capacity_pool": pool, "hold_terms": {"available": True, "duration": "P7D"}}
    return TemplateInput.model_validate(body)


@pytest.fixture
async def shared(store):
    """Two templates on one 5M pool: 1M of it booked through the first, 2M held through the second."""
    owner = await store.book.shelve(template_input(), "operator:test")
    member = await store.book.shelve(pooled(f"{owner.template_id}/disp"), "operator:test")
    [a] = await store.distribution.issue(owner.template_id, [to("buyer", "alpha")], "operator:test")
    [b] = await store.distribution.issue(member.template_id, [to("buyer", "beta")], "operator:test")
    commit = Commitment(
        amount=20_000,
        flight_start="2026-12-01",
        flight_end="2026-12-21",
        idempotency_key="usage-0001",
        line_item_ids=["disp"],
    )
    await store.gateway.accept(a, buyer("alpha"), commit)
    hold = HoldRequest(
        amount=40_000, flight_start="2026-12-01", flight_end="2026-12-21", line_item_ids=["disp"]
    )
    await store.gateway.hold(b, buyer("beta"), hold)
    return owner, member, b


async def test_a_pool_counts_bookings_and_holds_of_every_template_on_it(store, shared):
    owner, member, held = shared
    for t in (owner, member):
        assert store.book.used_units(t.template_id, "disp") == 3_000_000
        assert Usage(store.book).remaining(t.template_id, t.line_items[0]) == 2_000_000
        # the holder may book what it holds
        assert store.gateway.remaining(t.template_id, t.line_items[0], held.proposal_id) == 4_000_000


async def test_one_reading_answers_as_of_when_it_was_made_and_a_new_one_sees_changes(store, shared):
    owner, _, held = shared
    line = owner.line_items[0]
    usage = Usage(store.book)
    assert usage.remaining(owner.template_id, line) == 2_000_000
    store.gateway.release_holds(held.proposal_id, "buyer:beta", "changed plans")
    assert usage.remaining(owner.template_id, line) == 2_000_000
    assert store.gateway.remaining(owner.template_id, line) == 4_000_000  # what accept and hold use


async def test_the_lists_say_what_each_record_says_and_do_not_read_more_per_line(store, monkeypatch):
    await load_demo(store)
    headers = {"authorization": f"Bearer {store.identity.mint_key('operator', 'test')}"}
    transport = httpx.ASGITransport(app=create_app(store))
    async with httpx.AsyncClient(transport=transport, base_url="http://s", headers=headers) as c:

        async def get(path: str) -> httpx.Response:
            r = await c.get(f"/admin/v1/{path}")
            assert r.status_code == 200
            return r

        reads: list[str] = []
        real = store.storage.list
        monkeypatch.setattr(store.storage, "list", lambda name, **w: reads.append(name) or real(name, **w))
        listed = await get("templates")
        assert (reads.count("templates"), reads.count("proposals")) == (1, 1)
        reads.clear()
        proposals = await get("proposals")
        assert reads.count("templates") == 0
        monkeypatch.undo()

        for t in listed.json()["templates"]:
            assert t == (await get(f"templates/{t['template_id']}")).json()
        for p in proposals.json()["proposals"]:
            one = (await get(f"proposals/{p['proposal_id']}")).json()
            assert p["line_status"] == one["line_status"]

        assert proposals.headers["content-encoding"] == "gzip"
        assert "content-encoding" not in (await c.get("/health")).headers
        plain = await c.get("/admin/v1/proposals", headers={"accept-encoding": "identity"})
        assert "content-encoding" not in plain.headers and plain.json() == proposals.json()
