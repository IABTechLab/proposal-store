"""Store ⇄ FreeWheel Streaming Hub: deal types, flight times, targeting and deal status. Plain
functions and tables; the adapter calls them.
"""

from __future__ import annotations

from datetime import date
from typing import Any

# Store mechanism -> Streaming Hub deal type. Direct IO is direct-sold: FreeWheel books it as a
# campaign, not a deal, so it belongs in an order-based system.
DEAL_TYPE = {
    "programmatic_guaranteed": "programmatic_guaranteed",
    "preferred_deal": "preferred_deal",
    "private_auction": "private_auction",
}


CAP_PERIODS = frozenset({"hour", "day", "week", "month", "lifetime", "flight"})


def state(deal: dict[str, Any] | None, delivered: int) -> str:
    status = str((deal or {}).get("status", "")).upper()
    if status == "ACTIVE":
        return "delivering" if delivered else "ready"
    return {
        "PAUSE": "paused",
        "PAUSED": "paused",
        "INACTIVE": "paused",
        "ARCHIVE": "completed",
        "ARCHIVED": "completed",
        "COMPLETED": "completed",
    }.get(status, "pending")


def at(d: date, end: bool = False) -> str:
    return f"{d.isoformat()}T{'23:59:59' if end else '00:00:00'}Z"


def targeting(t: dict[str, Any]) -> dict[str, Any]:
    """The store's resolved targeting as a Streaming Hub deal's targeting."""
    out: dict[str, Any] = {}
    if t.get("geo"):
        out["geography"] = t["geo"]
    if t.get("device"):
        out["device_types"] = list(t["device"])
    if t.get("daypart"):
        out["daypart"] = t["daypart"]
    if t.get("audiences") or t.get("excluded_audiences"):
        out["audience_segments"] = {
            "include": list(t.get("audiences", [])),
            "exclude": list(t.get("excluded_audiences", [])),
        }
    if t.get("frequency_cap"):
        cap = t["frequency_cap"]
        out["frequency_cap"] = {"max": cap["max"], "period": str(cap.get("period", "day")).lower()}
    return out
