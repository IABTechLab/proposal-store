"""Store ⇄ Google Ad Manager: line item types, order names, targeting, line item status and the
delivery report's CSV. Plain functions and tables; the adapter and the live client call them.
"""

from __future__ import annotations

import csv
import io
from datetime import date
from typing import Any

from ...models import money
from ..base import BookRequest

LINE_ITEM_TYPE = {
    "programmatic_guaranteed": "SPONSORSHIP",
    "direct_io": "STANDARD",
    "preferred_deal": "PRICE_PRIORITY",
    "private_auction": "PRICE_PRIORITY",
}


def order_name(request: BookRequest) -> str:
    """What ad ops see in GAM: the template, the buyer and the proposal id."""
    if not request.template_name:
        return f"OpenProposal {request.proposal_id} · {request.buyer_name}"
    return f"OpenProposal · {request.template_name} · {request.buyer_name} · {request.proposal_id}"


def targeting(t: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if t.get("excluded_geo"):
        places = {"allowed": list(t.get("geo") or []), "blocked": list(t["excluded_geo"])}
        out["geoTargeting"] = {"targetedLocations": places}
    elif t.get("geo"):
        out["geoTargeting"] = {"targetedLocations": t["geo"]}
    if t.get("device"):
        out["technologyTargeting"] = {"deviceCategories": t["device"]}
    if t.get("daypart"):
        out["dayPartTargeting"] = {"dayParts": t["daypart"]}
    if t.get("audiences") or t.get("excluded_audiences"):
        out["audienceSegmentTargeting"] = {
            "include": list(t.get("audiences", [])),
            "exclude": list(t.get("excluded_audiences", [])),
        }
    if t.get("frequency_cap"):
        cap = t["frequency_cap"]
        out["frequencyCaps"] = [
            {"maxImpressions": cap["max"], "timeUnit": str(cap.get("period", "day")).upper()}
        ]
    return out


# GAM line item status -> the store's delivery state.
STATE = {
    "DRAFT": "pending",
    "PENDING_APPROVAL": "pending",
    "READY": "ready",
    "DELIVERING": "delivering",
    "DELIVERY_EXTENDED": "delivering",
    "PAUSED": "paused",
    "INACTIVE": "paused",
    "PAUSED_INVENTORY_RELEASED": "paused",
    "COMPLETED": "completed",
    "DISAPPROVED": "failed",
    "CANCELED": "failed",
}


DEVICE = {
    "desktop": "Desktop",
    "mobile": "Smartphone",
    "smartphone": "Smartphone",
    "tablet": "Tablet",
    "ctv": "Connected TV",
}


def report_rows(text: str) -> list[dict[str, Any]]:
    """GAM's CSV_DUMP report: a header of Dimension.X / Column.Y names, revenue in micros."""
    rows = list(csv.DictReader(io.StringIO(text)))
    return [
        {
            "order_id": r["Dimension.ORDER_ID"],
            "line_item_id": r["Dimension.LINE_ITEM_ID"],
            "date": date.fromisoformat(r["Dimension.DATE"]),
            "impressions": int(r.get("Column.AD_SERVER_IMPRESSIONS") or 0),
            "clicks": int(r.get("Column.AD_SERVER_CLICKS") or 0),
            "revenue": money(int(r.get("Column.AD_SERVER_CPM_AND_CPC_REVENUE") or 0) / 1_000_000),
        }
        for r in rows
    ]
