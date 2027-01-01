"""Delivery reports across every booking: what was booked, what each ad server has delivered, and
whether it is on pace.

`refresh` asks each ad server for its numbers: delivery status for every booked booking, and the
daily report (impressions, clicks, revenue) from each system that has one, in one report per
system. The store keeps the last report per booking, so the Reports page reads without calling the
ad servers. `rows` is one row per booked line; `daily` is one booking's day-by-day numbers.

A system without a daily report still reports delivered units; its clicks are unknown and its
revenue is estimated from the agreed rate (`revenue_estimated`).
"""

from __future__ import annotations

import csv
import io
import math
from datetime import date
from typing import TYPE_CHECKING, Any

from ..errors import StoreError
from ..models import Booking, BookingState, money
from .pricing import PER_UNIT

if TYPE_CHECKING:
    from ..store import ProposalStore

REPORTS = "delivery_reports"
RUNS = "delivery_report_runs"
ORDER_ROLES = ("order", "sales_order")
CSV_COLUMNS = [
    "booking_id",
    "proposal_id",
    "proposal_name",
    "template_name",
    "buyer_name",
    "booked_in",
    "order_ref",
    "line_ref",
    "line_item_id",
    "line_name",
    "deal_id",
    "flight_start",
    "flight_end",
    "cost_method",
    "rate",
    "booked_amount",
    "units",
    "delivered",
    "expected",
    "pacing",
    "status",
    "clicks",
    "revenue",
    "revenue_estimated",
]


def _round(n: float, places: int = 0) -> float:
    """Half up, (Python's round() goes to even)."""
    return math.floor(n * 10**places + 0.5) / 10**places


def _csv(v: Any) -> Any:
    return "" if v is None else int(v) if isinstance(v, float) and v.is_integer() else v


def _ends(booking: Booking) -> tuple[date, date]:
    return booking.commitment.flight_start, booking.commitment.flight_end


def _revenue_estimate(cost_method: str, rate: float, delivered: int, units: int, amount: float) -> float:
    if cost_method == "FLAT":
        return money(amount * min(1.0, delivered / units) if units else 0.0)
    return money(delivered * rate / PER_UNIT.get(cost_method, 1))


class Reports:
    def __init__(self, store: ProposalStore) -> None:
        self.store = store

    def _today(self) -> date:
        return self.store.clock().date()

    # --- refresh -------------------------------------------------------------------------

    async def refresh(self) -> dict[str, Any]:
        """Ask every ad server for its latest numbers. One system failing does not stop the others;
        its error is returned and shown."""
        errors: list[str] = []
        for b in self.store.book.bookings(BookingState.BOOKED):
            try:
                await self.store.gateway.refresh(b.booking_id)
            except Exception as exc:  # noqa: BLE001 - reported, the other bookings still refresh
                errors.append(f"{b.booking_id}: {exc.message if isinstance(exc, StoreError) else exc}")
        booked = self.store.book.bookings(BookingState.BOOKED)
        at = self.store.clock()
        if booked:
            start = min(_ends(b)[0] for b in booked)
            end = max(min(_ends(b)[1], self._today()) for b in booked)
            if start <= end:
                daily, failed, covered = await self.store.execution.report_each(
                    [b.trafficked() for b in booked], start, end
                )
                errors += [e for e in failed if e not in errors]
                for b in booked:
                    if b.booking_id in daily:
                        self.store.storage.put(
                            REPORTS,
                            b.booking_id,
                            {
                                "booking_id": b.booking_id,
                                "fetched_at": at.isoformat(),
                                "lines": sorted(covered.get(b.booking_id, set())),
                                "rows": [r.model_dump(mode="json") for r in daily[b.booking_id]],
                            },
                        )
        run = {"fetched_at": at.isoformat(), "bookings": len(booked), "errors": errors}
        self.store.storage.put(RUNS, "last", run)
        return run

    # --- reading -------------------------------------------------------------------------

    def _daily(self, booking_id: str) -> dict[str, Any] | None:
        return self.store.storage.get(REPORTS, booking_id)

    def _names(self, booking: Booking) -> dict[str, Any]:
        book = self.store.book
        proposal = book.proposal(booking.proposal_id)
        try:
            template_name = book.template(booking.template_id).name
        except StoreError:
            template_name = booking.template_id
        try:
            buyer_name = self.store.identity.buyer(booking.buyer_id).name
        except StoreError:
            buyer_name = booking.buyer_id
        return {"proposal": proposal, "template_name": template_name, "buyer_name": buyer_name}

    def rows(
        self,
        template_id: str | None = None,
        buyer_id: str | None = None,
        connection_id: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
    ) -> dict[str, Any]:
        """One row per booked line, with totals and the choices the filters offer."""
        today = self._today()
        every: list[dict[str, Any]] = []
        for b in self.store.book.bookings(BookingState.BOOKED):
            names = self._names(b)
            saved = self._daily(b.booking_id)
            start, end = _ends(b)
            for bl in b.trafficked().lines:
                every.append(self._row(b, bl, names, saved, start, end, today, date_from, date_to))

        def options(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
            return sorted(dict(pairs).items(), key=lambda t: (t[1], t[0]))

        filters = {
            "templates": options([(r["template_id"], r["template_name"]) for r in every]),
            "buyers": options([(r["buyer_id"], r["buyer_name"]) for r in every]),
            "ad_servers": options([(r["connection_id"] or "", r["booked_in"]) for r in every]),
        }
        rows = [
            r
            for r in every
            if (not template_id or r["template_id"] == template_id)
            and (not buyer_id or r["buyer_id"] == buyer_id)
            and (connection_id is None or (r["connection_id"] or "") == connection_id)
            and (not date_from or date.fromisoformat(r["flight_end"]) >= date_from)
            and (not date_to or date.fromisoformat(r["flight_start"]) <= date_to)
        ]
        run = self.store.storage.get(RUNS, "last") or {}
        return {
            "rows": rows,
            "totals": _totals(rows),
            "filters": {k: [{"id": i, "name": n} for i, n in v] for k, v in filters.items()},
            "fetched_at": run.get("fetched_at"),
            "errors": run.get("errors", []),
            "today": today.isoformat(),
        }

    def _row(
        self,
        b: Booking,
        bl: Any,
        names: dict[str, Any],
        saved: dict[str, Any] | None,
        start: date,
        end: date,
        today: date,
        date_from: date | None,
        date_to: date | None,
    ) -> dict[str, Any]:
        proposal = names["proposal"]
        try:
            line_name = proposal.line(bl.line_item_id).name
        except StoreError:
            line_name = bl.line_item_id
        refs = bl.external_references
        order_ref = next((r["id"] for r in refs if r.get("role") in ORDER_ROLES), None)
        line_ref = next((r["id"] for r in refs if r.get("role") not in ORDER_ROLES), None)
        daily = [
            d
            for d in (saved or {}).get("rows", [])
            if d["line_item_id"] == bl.line_item_id
            and (not date_from or date.fromisoformat(d["date"]) >= date_from)
            and (not date_to or date.fromisoformat(d["date"]) <= date_to)
        ]
        measure = "clicks" if bl.cost_method == "CPC" else "impressions"
        from_report = saved is not None and bl.line_item_id in saved.get("lines", [])
        delivered = sum(d[measure] for d in daily) if from_report else bl.delivered_units
        reported_revenue = [d["revenue"] for d in daily if d.get("revenue") is not None]
        estimated = not (from_report and (reported_revenue or not daily))
        revenue = (
            money(sum(reported_revenue))
            if not estimated
            else _revenue_estimate(bl.cost_method, bl.agreed_rate, delivered, bl.units, bl.amount)
        )
        days = (end - start).days + 1
        elapsed = 0 if today < start else min(days, (today - start).days + 1)
        expected = int(_round(bl.units * elapsed / days))
        pacing = _round(delivered / expected, 3) if expected else None
        if today < start:
            status = "not started"
        elif today > end:
            status = "completed" if delivered >= 0.98 * bl.units else "under-delivered"
        elif pacing is None or pacing < 0.9:
            status = "behind"
        elif pacing > 1.1:
            status = "ahead"
        else:
            status = "on pace"
        return {
            "booking_id": b.booking_id,
            "proposal_id": b.proposal_id,
            "proposal_name": proposal.name,
            "template_id": b.template_id,
            "template_name": names["template_name"],
            "buyer_id": b.buyer_id,
            "buyer_name": names["buyer_name"],
            "connection_id": bl.connection_id,
            "booked_in": bl.booked_in or b.booked_in or "",
            "order_ref": order_ref,
            "line_ref": line_ref,
            "line_item_id": bl.line_item_id,
            "line_name": line_name,
            "deal_id": bl.deal_id,
            "flight_start": start.isoformat(),
            "flight_end": end.isoformat(),
            "cost_method": bl.cost_method,
            "rate": bl.agreed_rate,
            "booked_amount": bl.amount,
            "units": bl.units,
            "delivered": delivered,
            "expected": expected,
            "pacing": pacing,
            "status": status,
            "clicks": sum(d["clicks"] for d in daily) if from_report else None,
            "revenue": revenue,
            "revenue_estimated": estimated,
            "source": "report" if from_report else "status",
        }

    def daily(self, booking_id: str) -> dict[str, Any]:
        """One booking's day-by-day numbers per line, as its ad servers last reported them."""
        booking = self.store.book.booking(booking_id)
        names = self._names(booking)
        saved = self._daily(booking_id) or {}
        lines = []
        for bl in booking.trafficked().lines:
            try:
                name = names["proposal"].line(bl.line_item_id).name
            except StoreError:
                name = bl.line_item_id
            lines.append(
                {
                    "line_item_id": bl.line_item_id,
                    "name": name,
                    "booked_in": bl.booked_in or booking.booked_in,
                }
            )
        rows = sorted(saved.get("rows", []), key=lambda d: (d["date"], d["line_item_id"]))
        return {
            "booking_id": booking_id,
            "proposal_name": names["proposal"].name,
            "lines": lines,
            "days": rows,
            "fetched_at": saved.get("fetched_at"),
            "has_report": bool(saved),
        }

    def csv(self, **filters: Any) -> str:
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=CSV_COLUMNS, extrasaction="ignore", lineterminator="\n")
        writer.writeheader()
        for r in self.rows(**filters)["rows"]:
            writer.writerow({k: _csv(r.get(k)) for k in CSV_COLUMNS})
        return out.getvalue()


def _totals(rows: list[dict[str, Any]]) -> dict[str, Any]:
    expected = sum(r["expected"] for r in rows)
    delivered = sum(r["delivered"] for r in rows)
    clicks = [r["clicks"] for r in rows if r["clicks"] is not None]
    return {
        "lines": len(rows),
        "bookings": len({r["booking_id"] for r in rows}),
        "booked_amount": money(sum(r["booked_amount"] for r in rows)),
        "units": sum(r["units"] for r in rows),
        "delivered": delivered,
        "expected": expected,
        "pacing": _round(delivered / expected, 3) if expected else None,
        "clicks": sum(clicks) if clicks else None,
        "revenue": money(sum(r["revenue"] for r in rows)),
        "revenue_estimated": any(r["revenue_estimated"] for r in rows),
    }
