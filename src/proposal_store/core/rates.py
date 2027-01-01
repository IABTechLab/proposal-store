"""What a partner pays: the rate card's price less the partner's one discount, never under the floor.

The rate card (`LineLibrary`) has one list price and one floor per line item, for each year. A buyer or
marketplace has one discount, and a buyer may have another for a client of its own. It is taken off when
a proposal is sent, so the rate a buyer sees is fixed for that proposal. A price
for one deal is set in a custom proposal.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..models import LineItem
from .pricing import unit_money


def less(line: LineItem, discount: float, valid_until: datetime | None) -> LineItem:
    """The line at this discount, in percent, on every price it has."""
    entries = []
    for price in line.pricing:
        p: dict[str, Any] = price.model_dump()
        rate = p["gross_rate"] * (1 - discount / 100)
        if p.get("min_rate") is not None:
            rate = max(rate, p["min_rate"])
        p["gross_rate"] = unit_money(rate)
        if p.get("price_valid_until") is None:
            p["price_valid_until"] = valid_until
        entries.append(price.model_validate(p))
    return line.model_copy(update={"pricing": entries})
