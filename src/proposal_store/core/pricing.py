"""Deterministic money arithmetic: rates, units and the counter rule.

All amounts are in currency units, rounded to cents. Units are whole numbers,
rounded down so a buyer is never sold more than they paid for.
"""

from __future__ import annotations

import math
from collections.abc import Iterable

from ..errors import Invalid
from ..models import LineItem, money

PER_UNIT = {"CPM": 1000, "vCPM": 1000, "per_thousand_copies": 1000}  # every other method prices one unit
# Spec §5.5.1: what each cost method counts. `commitment.bounds[].unit` names one of these.
UNIT = {
    "CPM": "impressions",
    "vCPM": "viewable_impressions",
    "CPCV": "completed_views",
    "CPC": "clicks",
    "CPA": "actions",
    "CPP": "points",
    "per_period": "periods",
    "per_unit": "units",
    "per_insertion": "insertions",
    "per_mm": "mm",
    "per_thousand_copies": "copies",
}


def rate(line: LineItem, cost_method: str | None = None) -> float:
    """The base rate on a pricing[] entry: a negotiated agreed_rate, else the list rate."""
    price = line.price(cost_method)
    return price.agreed_rate if price.agreed_rate is not None else price.gross_rate


def units_for_spend(cost_method: str, unit_rate: float, amount: float) -> int:
    if cost_method == "FLAT":
        return 1
    return math.floor(amount / unit_rate * PER_UNIT.get(cost_method, 1) + 1e-9)


def spend_for_units(cost_method: str, unit_rate: float, units: int) -> float:
    if cost_method == "FLAT":
        return money(unit_rate)
    return money(units * unit_rate / PER_UNIT.get(cost_method, 1))


def split(
    basis: str, amount: float, allocation: dict[str, float] | None, line_ids: list[str]
) -> dict[str, float]:
    """Spend (or units) per line: the buyer's allocation, or an even split to the cent."""
    if allocation:
        if set(allocation) != set(line_ids):
            raise Invalid("allocation must name exactly the committed line items")
        if abs(sum(allocation.values()) - amount) > 0.005:
            raise Invalid("allocation must add up to the commitment amount")
        return dict(allocation)
    if basis == "units":
        each, rest = divmod(int(amount), len(line_ids))
        return {lid: float(each + (1 if i < rest else 0)) for i, lid in enumerate(line_ids)}
    cents = round(amount * 100)
    each, rest = divmod(cents, len(line_ids))
    return {lid: (each + (1 if i < rest else 0)) / 100 for i, lid in enumerate(line_ids)}


def unit_money(value: float) -> float:
    """Whole cents, except a unit price below a dollar: 0.035 a view must not become 0.04."""
    return money(value) if value >= 1 else round(value, 4)


def counter_rate(
    line: LineItem, asked: float, cost_method: str | None = None, most_off: float | None = None
) -> float:
    """The seller's answer to a rate ask: never below the floor, never above the current rate, and never
    more than `most_off` percent under the price the line was sent with."""
    current = rate(line, cost_method)
    floor = line.price(cost_method).min_rate
    floor = floor if floor is not None else current
    if most_off is not None:
        floor = max(floor, line.price(cost_method).gross_rate * (1 - most_off / 100))
    return unit_money(min(current, max(asked, floor)))


def money_sum(values: Iterable[float]) -> float:
    return money(sum(values))
