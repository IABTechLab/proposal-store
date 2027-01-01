"""Store ⇄ OpenDirect 2.1: rate types, line booking status, dates and targeting. Plain functions and
tables; the adapter calls them.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from typing import Any

# Store cost method -> OpenDirect Line.ratetype. OpenDirect has no rate type for CPCV.
RATE_TYPE = {"CPM": "CPM", "CPC": "CPC", "FLAT": "FlatRate"}


# OpenDirect Line.bookingstatus -> the store's delivery state.
STATE = {
    "Draft": "pending",
    "PendingReservation": "pending",
    "Reserved": "pending",
    "PendingBooking": "pending",
    "Booked": "ready",
    "ChangePending": "ready",
    "InFlight": "delivering",
    "Pause": "paused",
    "Finished": "completed",
    "Stopped": "failed",
    "Canceled": "failed",
    "Cancelled": "failed",
    "Declined": "failed",
    "Expired": "failed",
}


def at(d: date) -> str:
    return datetime.combine(d, time(), UTC).isoformat().replace("+00:00", "Z")


def targeting(t: dict[str, Any]) -> dict[str, Any]:
    """The store's resolved targeting as OpenDirect line targeting (AdCOM-style segments under ext)."""
    out: dict[str, Any] = {}
    if t.get("geo"):
        out["geo"] = list(t["geo"]) if isinstance(t["geo"], list) else t["geo"]
    if t.get("device"):
        out["devicetype"] = list(t["device"])
    if t.get("daypart"):
        out["daypart"] = t["daypart"]
    if t.get("audiences") or t.get("excluded_audiences"):
        out["segment"] = [{"id": s} for s in t.get("audiences", [])]
        out["excludedsegment"] = [{"id": s} for s in t.get("excluded_audiences", [])]
    if t.get("frequency_cap"):
        cap = t["frequency_cap"]
        out["frequencycount"] = cap["max"]
        out["frequencyinterval"] = str(cap.get("period", "day")).capitalize()
    return out
