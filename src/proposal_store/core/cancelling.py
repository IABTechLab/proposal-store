"""What the agreed terms say about a buyer cancelling its order (spec §5.5.7).

Each line's `cancellation_policy` says how much notice is needed, how much of the line can be cancelled and
what it costs. This works those out for a whole order on the day the buyer asks. It never refuses: outside
the terms the buyer has no right to cancel, but the seller can still agree, and then no fee is set.

* Notice counts to the order's first day. The store books one flight per order, so `period_start` counts to
  that day too, and `dated_shares`, which split a line by period, are not used.
* A fee step applies when at least its `before_reference` is left. A step without one is for any later day,
  or the only fee there is.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from pydantic import ValidationError

from ..errors import NotFound
from ..models import (
    BookedLine,
    Booking,
    CancellationLine,
    CancellationNotice,
    CancellationOption,
    LineItem,
    Proposal,
    money,
)
from . import packages
from .catalog import Catalog
from .gateway import _duration as duration

FIELD = "cancellation_policy"


def notice(
    booking: Booking, after: Booking, proposal: Proposal, at: datetime, catalog: Catalog | None
) -> CancellationNotice:
    """`after`: the order cancelled, with only what has delivered still owed. `at`: when the buyer asked."""
    left = timedelta(days=(booking.commitment.flight_start - at.date()).days)
    lines = {}
    for was, will in zip(booking.lines, after.lines, strict=True):
        line = proposal.line(was.line_item_id)
        options = _options(line, was, catalog)
        add_on = line.channel == "service" or packages.is_add_on(proposal, was.line_item_id)
        if not options and add_on:  # cancelling a line cancels its add-ons (§4.1.7)
            continue
        found = [_under(o, was.amount, money(was.amount - will.amount), left) for o in options]
        none = CancellationLine(within_terms=False, why="the terms give no right to cancel")
        # With more than one to pick from, the one that is best for the buyer.
        lines[was.line_item_id] = min(found, key=lambda c: (not c.within_terms, c.fee), default=none)
    return CancellationNotice(
        notice_received_at=at,
        within_terms=all(c.within_terms for c in lines.values()),
        fee=money(sum(c.fee for c in lines.values())),
        why="; ".join(dict.fromkeys(c.why for c in lines.values() if c.why)) or None,
        lines=lines,
    )


def _under(option: CancellationOption, amount: float, cancelled: float, left: timedelta) -> CancellationLine:
    share = cancelled / amount if amount else 0.0
    out = CancellationLine(option_id=option.id, cancelled_share=round(share, 4))
    if not cancelled:
        return out
    needs = duration(option.notice_duration)
    dated = [f for f in option.fees if f.get("before_reference")]
    any_time = next((f for f in option.fees if not f.get("before_reference")), None)
    reached = [f for f in dated if left >= duration(f["before_reference"])]
    step = max(reached, key=lambda f: duration(f["before_reference"]), default=any_time)
    why = None
    if option.max_share == 0:
        why = "it can't be cancelled"
    elif share > option.max_share + 1e-6:
        why = f"at most {option.max_share:.0%} can be cancelled"
    elif left < needs and not reached and not (dated and any_time):
        why = f"it needs {_days(needs)} notice before the first day, and " + (
            f"there {'is' if left.days == 1 else 'are'} {left.days}" if left.days > 0 else "that has come"
        )
    if why:
        return out.model_copy(update={"within_terms": False, "why": why})
    return out.model_copy(update={"fee": _fee(step, amount, cancelled)})


def _fee(step: dict[str, Any] | None, amount: float, cancelled: float) -> float:
    """Never more than what is being cancelled, so an order can't cost more cancelled than run."""
    how, share = (step or {}).get("calculation", "none"), (step or {}).get("share") or 0
    fee = {"cancelled": share * cancelled, "commitment": share * amount}.get(how, 0.0)
    if how == "fixed":
        fee = (step or {}).get("amount") or 0
        fee = fee.get("value", 0) if isinstance(fee, dict) else fee
    return money(min(float(fee), cancelled))


def _options(line: LineItem, booked: BookedLine, catalog: Catalog | None) -> list[CancellationOption]:
    sel, value = line.selectable(FIELD), line.get(FIELD)
    if sel is None:  # the seller set the terms with no choice
        found = value if isinstance(value, list) else [value]
    else:
        ids = booked.selections.get(FIELD) or sel.selected or sel.included
        found = [*sel.available]
        if sel.available_from and catalog:
            try:
                found += catalog.get(sel.available_from.catalog, sel.available_from.version).entries
            except NotFound:
                pass
        found = [o for o in map(_plain, found) if isinstance(o, dict) and o.get("id") in ids]
    out = []
    for o in map(_plain, found):
        try:
            out.append(CancellationOption.model_validate(o))
        except ValidationError:  # terms in words only: nothing to work out
            continue
    return out


def _plain(option: Any) -> Any:
    return option.model_dump(mode="json") if hasattr(option, "model_dump") else option


def _days(d: timedelta) -> str:
    return f"{d.days} day's" if d.days == 1 else f"{d.days} days'"
