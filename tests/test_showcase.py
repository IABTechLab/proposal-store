"""The demo shelf: examples/seed.json, then examples/showcase.json on top of it."""

from __future__ import annotations

import pytest

from proposal_store import ProposalStore, Settings
from proposal_store.models import CHANNELS, MEDIA, Stage
from proposal_store.seed import load_demo


@pytest.fixture
async def demo(clock):
    store = ProposalStore.create(Settings(db_path=":memory:"), clock=clock)
    ids = await load_demo(store)
    return store, ids


async def test_the_shelf_covers_every_channel_and_medium(demo):
    store, ids = demo
    lines = [li for t in store.book.templates() for li in t.line_items]
    assert len(ids) == 30
    assert {li.channel for li in lines} == set(CHANNELS)
    sold = {(li.channel, li.medium) for li in lines}
    # "both" mixes static and digital on one line; the showcase sells those as two lines.
    assert not [(c, m) for c, media in MEDIA.items() for m in media if m != "both" and (c, m) not in sold]


async def test_every_template_is_issued_and_deals_are_at_every_stage(demo):
    store, ids = demo
    proposals = store.book.proposals()
    assert {p.template_id for p in proposals} == set(ids.values())
    stages = {p.stage for p in proposals}
    assert {Stage.OPEN, Stage.APPROVAL, Stage.BOOKED, Stage.DECLINED} <= stages
    assert {p.audience.kind.value for p in proposals} == {"buyer", "route"}
    assert all(b.state.value in ("booked", "pending_approval") for b in store.book.bookings())
    assert len([h for h in store.book.holds() if h.active(store.clock())]) >= 3


async def test_options_that_name_a_catalog_match_its_entries(demo):
    store, _ = demo
    for template in store.book.templates():
        for li in template.line_items:
            for field in ("properties", "audiences"):
                sel = li.selectable(field)
                if sel is None or sel.available_from is None:
                    continue
                name = sel.available_from.catalog.split("/", 1)[1]
                catalog = store.book.catalog.get(name, sel.available_from.version)
                entries = {e["id"]: e["name"] for e in catalog.entries}
                assert {o["id"]: o["name"] for o in sel.available}.items() <= entries.items(), li.line_item_id


async def test_without_activity_only_the_walkthroughs_proposals_are_untouched(clock):
    store = ProposalStore.create(Settings(db_path=":memory:"), clock=clock)
    ids = await load_demo(store, activity=False)
    walkthrough = {ids["markets"], ids["audio"], ids["screens"]}
    assert {p.stage for p in store.book.proposals() if p.template_id in walkthrough} == {Stage.OPEN}
    assert any(p.stage == Stage.BOOKED for p in store.book.proposals())
