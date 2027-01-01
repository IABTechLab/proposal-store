"""Exclusivity (spec §5.5.8): an accepted term keeps the advertisers it excludes off the inventory."""

from __future__ import annotations

import pytest
from conftest import buyer, template_input

from proposal_store.errors import Conflict, Invalid
from proposal_store.models import BookingState, Commitment, IssueTo, TemplateInput

TERMS = [
    {
        "id": "autos",
        "scope": "category",
        "categories": [{"taxonomy": "iab-ad-product", "version": "2.0", "id": "1551"}],
        "competitors": ["rival.example"],
        "separation": "page",
    },
    {"id": "only", "scope": "sole", "separation": "inventory"},
    {
        "id": "launch",
        "scope": "sole",
        "separation": "inventory",
        "window": {"start": "2026-12-01T00:00:00Z", "end": "2026-12-04T00:00:00Z"},
    },
]


def offering(pool: str | None = None, **line) -> TemplateInput:
    body = template_input().model_dump(mode="json")
    body["line_items"][0] |= {"exclusivity": {"available": TERMS, "included": []}, **line}
    if pool:
        body["line_items"][0]["capacity_pool"] = pool
    return TemplateInput.model_validate(body)


def names(store, buyer_id: str, client: str, domain: str, category: str | None = None) -> None:
    """Give the buyer a client, with the category it sells in if that is known."""
    refs = [{"taxonomy": "iab-ad-product", "version": "2.0", "id": category}] if category else []
    b = store.identity.buyer(buyer_id)
    party = {"domain": domain, "legal_name": client, "categories": refs}
    data = {**b.model_dump(), "advertisers": [client], "advertiser_parties": {client: party}}
    store.identity.save_buyer(type(b).model_validate(data))


@pytest.fixture
async def offers(store):
    """The same template issued to alpha for Volt, a car maker, and to beta for Acme."""
    names(store, "alpha", "volt", "volt.example", "1551")
    names(store, "beta", "acme", "acme.example", "1100")
    t = await store.book.shelve(offering(), "operator:test")
    return t, await issue(store, t)


async def issue(store, t):
    a = IssueTo(kind="buyer", id="alpha", advertiser="volt")
    b = IssueTo(kind="buyer", id="beta", advertiser="acme")
    return await store.distribution.issue(t.template_id, [a, b], "operator:test")


async def book(store, p, who: str, *terms: str, days=("2026-12-01", "2026-12-21"), **kw):
    c = Commitment(
        amount=10_000,
        flight_start=days[0],
        flight_end=days[1],
        idempotency_key=f"{who}-{p.proposal_id}",
        line_item_ids=["disp"],
        selections={"disp": {"exclusivity": list(terms)}} if terms else {},
        **kw,
    )
    return await store.gateway.accept(p, buyer(who), c)


async def refused(store, p, who: str, *terms: str, reason="exclusivity_conflict", **kw) -> None:
    with pytest.raises(Conflict) as exc:
        await book(store, p, who, *terms, **kw)
    assert exc.value.details == {"reason": reason, "line_item_id": "disp"}
    assert store.book.proposal(p.proposal_id).booking_id is None
    said = str(exc.value).lower()
    assert "volt" not in said and "acme" not in said  # one buyer is not told who the other is


async def test_a_sole_term_keeps_everyone_else_off_its_dates(store, offers):
    _, [a, b] = offers
    await book(store, a, "alpha", "only")
    await refused(store, b, "beta")
    await book(store, b, "beta", days=("2026-12-22", "2026-12-31"))  # once it has run


async def test_a_term_covers_its_window_and_no_more(store, offers):
    _, [a, b] = offers
    await book(store, a, "alpha", "launch")
    await refused(store, b, "beta", days=("2026-12-03", "2026-12-10"))
    await book(store, b, "beta", days=("2026-12-04", "2026-12-10"))  # an Interval leaves out its end


@pytest.mark.parametrize(
    ("domain", "category", "says", "reason"),
    [
        ("acme.example", "1100", None, None),
        ("acme.example", "1551", None, "exclusivity_conflict"),
        ("rival.example", "1100", None, "exclusivity_conflict"),
        ("acme.example", None, None, "category_unknown"),
        ("acme.example", None, "1100", None),  # the commitment may say it
        ("acme.example", None, "1551", "exclusivity_conflict"),
    ],
)
async def test_a_category_term_needs_to_know_what_the_advertiser_sells(store, domain, category, says, reason):
    names(store, "alpha", "volt", "volt.example", "1551")
    names(store, "beta", "acme", domain, category)
    [a, b] = await issue(store, await store.book.shelve(offering(), "operator:test"))
    await book(store, a, "alpha", "autos")
    if reason:
        await refused(store, b, "beta", reason=reason, category=says)
    else:
        await book(store, b, "beta", category=says)


async def test_a_term_is_not_sold_over_someone_already_booked(store, offers):
    _, [a, b] = offers
    await book(store, b, "beta")
    await refused(store, a, "alpha", "only")
    await book(store, a, "alpha", "autos")  # Acme sells something else


async def test_the_same_advertiser_is_not_kept_out_by_its_own_term(store, offers):
    t, [a, _] = offers
    await book(store, a, "alpha", "only")
    [again, _] = await issue(store, t)
    await book(store, again, "alpha")


async def test_it_covers_every_package_on_the_same_inventory_and_nothing_else(store, offers):
    t, [a, _] = offers
    await book(store, a, "alpha", "only")
    pooled = await store.book.shelve(offering(f"{t.template_id}/disp"), "operator:test")
    apart = await store.book.shelve(offering(), "operator:test")
    await refused(store, (await issue(store, pooled))[1], "beta")
    await book(store, (await issue(store, apart))[1], "beta")


async def test_a_booking_that_was_turned_down_holds_no_term(store, offers):
    _, [a, b] = offers
    booking = await book(store, a, "alpha", "only")
    lines = [bl.model_copy(update={"booked_in": None}) for bl in booking.lines]  # no system has any of it
    store.book.save_booking(booking.model_copy(update={"state": BookingState.REJECTED, "lines": lines}))
    await book(store, b, "beta")


@pytest.mark.parametrize("value", [TERMS[1], [TERMS[1]]])
async def test_a_term_the_seller_sets_with_no_choice_counts_too(store, value):
    names(store, "alpha", "volt", "volt.example")
    names(store, "beta", "acme", "acme.example")
    [a, b] = await issue(store, await store.book.shelve(offering(exclusivity=value), "operator:test"))
    await book(store, a, "alpha")
    await refused(store, b, "beta")


async def test_a_term_that_cannot_be_read_is_refused_on_a_template(store):
    with pytest.raises(Invalid) as exc:
        await store.book.shelve(offering(exclusivity={"id": "x", "scope": "category"}), "operator:test")
    assert "exclusivity" in str(exc.value.details)
