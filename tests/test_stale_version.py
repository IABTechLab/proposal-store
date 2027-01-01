"""1.0 (§4.1.2): a commitment names the version the buyer read. If the seller has revised
the proposal since, the commit is refused as stale_version and books nothing."""

from __future__ import annotations

import pytest
from conftest import buyer, template_input, to

from proposal_store.errors import Conflict
from proposal_store.models import BookingState, Commitment


async def issue(store):
    t = await store.book.shelve(template_input(), "operator:test")
    [p] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
    return p


def commit(key: str, **kw) -> Commitment:
    return Commitment(
        amount=30_000, flight_start="2026-12-01", flight_end="2026-12-31", idempotency_key=key, **kw
    )


async def test_the_current_version_books(store):
    p = await issue(store)
    booking = await store.gateway.accept(p, buyer(), commit("alpha-0001", version=p.version))
    assert booking.state == BookingState.BOOKED


async def test_a_version_the_seller_has_since_revised_is_refused(store, gam):
    p = await issue(store)
    revised = p.model_copy(update={"version": p.version + 1})
    store.book.save(revised)
    with pytest.raises(Conflict) as exc:
        await store.gateway.accept(revised, buyer(), commit("alpha-0001", version=p.version))
    assert exc.value.details == {"reason": "stale_version", "version": revised.version}
    assert not gam.orders
    assert store.book.booking_by_key("alpha-0001") is None


async def test_a_version_that_does_not_exist_yet_is_refused(store):
    p = await issue(store)
    with pytest.raises(Conflict) as exc:
        await store.gateway.accept(p, buyer(), commit("alpha-0001", version=p.version + 1))
    assert exc.value.details["reason"] == "stale_version"


async def test_without_a_version_it_books_as_before(store):
    p = await issue(store)
    booking = await store.gateway.accept(p, buyer(), commit("alpha-0001"))
    assert booking.state == BookingState.BOOKED
