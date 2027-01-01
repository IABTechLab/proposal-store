"""Buying lines together: spec §4.1.7 `sold_as` (1.0 draft).

* A line named in any unlock's `add_ons` is an add-on; every other line is core.
* `whole`: a commitment (or a hold) includes every core line. `separately`: any core lines.
  Under `whole` the core lines also sell out together.
* An add-on is committable only if an unlock naming it is met within the same commitment.
* `minimum` is the floor for any commitment.
A commit or hold that names no lines takes the core lines; add-ons are opt-in.
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any

from ..errors import Invalid
from ..models import Amount, BookedLine, LineItem, Pricing, Proposal, Unlock
from . import pricing


def is_add_on(proposal: Proposal, line_item_id: str) -> bool:
    return line_item_id in proposal.sold_as.add_ons()


def core_lines(proposal: Proposal) -> list[str]:
    """Every open core line: what a commit or hold that names no lines takes."""
    add_ons = proposal.sold_as.add_ons()
    return [
        li.line_item_id
        for li in proposal.line_items
        if li.line_item_id not in proposal.withdrawn_lines and li.line_item_id not in add_ons
    ]


def check_whole(proposal: Proposal, line_ids: list[str]) -> None:
    """Under mode whole every open core line is in the commitment or hold."""
    if proposal.sold_as.mode != "whole":
        return
    missing = [lid for lid in core_lines(proposal) if lid not in line_ids]
    if missing:
        raise Invalid(
            f"this proposal is sold whole; include every core line (missing {', '.join(missing)})",
            reason="not_committable",
            missing=missing,
        )


def sell_out_together(proposal: Proposal, lines: list[dict[str, Any]]) -> None:
    """Under mode whole, one core line selling out means none of them can be bought: show them all so."""
    if proposal.sold_as.mode != "whole":
        return
    core = set(core_lines(proposal))
    together = [li for li in lines if li["line_item_id"] in core]
    if any(li["status"] == "sold_out" for li in together):
        for li in together:
            if li["status"] in ("published", "under_review"):
                li["status"] = "sold_out"


def check_unlocks(proposal: Proposal, booked: list[BookedLine]) -> None:
    """Each add-on in the commitment needs an unlock naming it that this commitment meets."""
    ids = {b.line_item_id for b in booked}
    for add_on in sorted(ids & proposal.sold_as.add_ons()):
        unlocks = [u for u in proposal.sold_as.unlocks if add_on in u.add_ons]
        if not any(met(proposal, u, booked) for u in unlocks):
            raise Invalid(
                f"{add_on} is an add-on; it comes with {' or '.join(describe(proposal, u) for u in unlocks)}",
                reason="not_committable",
                add_on=add_on,
                unlocks=[u.id for u in unlocks],
            )


def met(proposal: Proposal, unlock: Unlock, booked: list[BookedLine]) -> bool:
    counts = set(unlock.applies_to or core_lines(proposal))
    counted = [b for b in booked if b.line_item_id in counts]
    t = unlock.threshold
    if t.all:
        return counts <= {b.line_item_id for b in booked}
    return _reaches(t, counted)


def fitting(proposal: Proposal, start: date, end: date, budget: float) -> set[str]:
    """The lines that can run on these dates and whose smallest spend is within this budget. When the core
    lines are bought together, they fit together or not at all, and an add-on fits only with them."""
    floor = proposal.sold_as.minimum
    if floor and floor.spend and budget < floor.spend.amount:
        return set()
    core = set(core_lines(proposal))
    fits, least = set(), 0.0
    for line in proposal.line_items:
        needed = _least_spend(line)
        if line.line_item_id in core:
            least += needed
        if needed <= budget and line.runs(start, end):
            fits.add(line.line_item_id)
    if proposal.sold_as.mode == "whole" and (least > budget or not core <= fits):
        return set()
    return fits


def _least_spend(line: LineItem) -> float:
    """The smallest amount that buys any of this line, at the rate it was sent with."""
    return min(_least_at(line, p) for p in line.pricing)


def _least_at(line: LineItem, price: Pricing) -> float:
    rate = price.agreed_rate if price.agreed_rate is not None else price.gross_rate
    least = rate if price.cost_method == "FLAT" else 0.0
    for b in line.commitment.bounds if line.commitment else []:
        if b.per != "flight" or not b.min or b.pricing_id not in (None, price.pricing_id):
            continue
        if b.unit == "spend":
            least = max(least, b.min)
        elif b.unit in (pricing.UNIT.get(price.cost_method), "units"):
            least = max(least, pricing.spend_for_units(price.cost_method, rate, math.ceil(b.min)))
    return least


def minimum_problem(proposal: Proposal, booked: list[BookedLine]) -> str | None:
    floor = proposal.sold_as.minimum
    if floor is None or _reaches(floor, booked):
        return None
    return f"the proposal's minimum commitment is {_say(floor)}; this commitment is {_say_got(floor, booked)}"


def describe(proposal: Proposal, unlock: Unlock) -> str:
    lines = ", ".join(unlock.applies_to) if unlock.applies_to else "the core lines"
    if unlock.threshold.all:
        return f"every one of {lines}"
    return f"{_say(unlock.threshold)} on {lines}"


def _reaches(t: Amount, booked: list[BookedLine]) -> bool:
    if t.spend is not None:
        return sum(b.amount for b in booked) >= t.spend.amount
    if t.units is not None:
        return sum(b.units for b in booked) >= t.units
    return len(booked) >= (t.lines or 0)


def _say(t: Amount) -> str:
    if t.spend is not None:
        return f"{t.spend.amount:,.2f} {t.spend.currency} spend"
    if t.units is not None:
        return f"{t.units:,} units"
    return f"{t.lines} line item{'s' if t.lines != 1 else ''}"


def _say_got(t: Amount, booked: list[BookedLine]) -> str:
    if t.spend is not None:
        return f"{sum(b.amount for b in booked):,.2f}"
    if t.units is not None:
        return f"{sum(b.units for b in booked):,} units"
    return f"{len(booked)} line item{'s' if len(booked) != 1 else ''}"
