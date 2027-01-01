"""Store ⇄ Operative.One: cost types, line item status and targeting. Plain functions and tables;
the adapter calls them.
"""

from __future__ import annotations

from typing import Any

# Store cost method -> Operative cost type.
COST_TYPE = {"CPM": "CPM", "CPC": "CPC", "CPCV": "CPCV", "FLAT": "Flat Fee"}


# Operative line item status -> the store's delivery state.
STATE = {
    "Proposal": "pending",
    "Reserved": "pending",
    "Booked": "ready",
    "Live": "delivering",
    "Paused": "paused",
    "Completed": "completed",
    "Cancelled": "failed",
}


def targeting(t: dict[str, Any]) -> dict[str, Any]:
    """The store's resolved targeting as Operative line item targeting."""
    out: dict[str, Any] = {}
    if t.get("geo"):
        out["geography"] = t["geo"]
    if t.get("device"):
        out["devices"] = list(t["device"])
    if t.get("daypart"):
        out["dayparts"] = t["daypart"]
    if t.get("audiences") or t.get("excluded_audiences"):
        out["audiences"] = {
            "include": list(t.get("audiences", [])),
            "exclude": list(t.get("excluded_audiences", [])),
        }
    if t.get("frequency_cap"):
        cap = t["frequency_cap"]
        out["frequency_cap"] = {"impressions": cap["max"], "per": str(cap.get("period", "day")).lower()}
    return out
