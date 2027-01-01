"""The linear TV order step: the order's linear lines as a national spot order, in the terms of the TV
Interface Practices (TIP) order.

The shape was lifted from the IAB Tech Lab seller agent (Apache-2.0, Green Mountain Systems AI Inc.). It
says only what the order holds: the airtimes are the network's to fill in.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ...models import money
from ..base import BookLine, BookRequest, ExecutionAdapter
from ..files import FileAdapter
from ..types import BuildContext, Connection, ConnectionField, ExecutionType


def _build(conn: Connection, ctx: BuildContext) -> ExecutionAdapter:
    network = conn.config.get("network")

    def write(
        request: BookRequest, lines: list[BookLine], file_id: str, written_at: datetime, cancelled: bool
    ) -> Any:
        return {
            "orderId": f"{request.proposal_id}-tv",
            "dealReference": request.proposal_id,
            "orderType": "national_spot",
            "status": "cancelled" if cancelled else "draft",
            "createdAt": written_at.isoformat(),
            "advertiser": {"name": request.advertiser, "agency": request.buyer_name},
            "flightDates": {
                "startDate": request.flight_start.isoformat(),
                "endDate": request.flight_end.isoformat(),
            },
            "salesElements": [_element(line, network) for line in lines],
            "totalValue": money(sum(line.amount for line in lines)),
            "currency": lines[0].currency,
        }

    return FileAdapter(
        "linear_tv",
        "Linear TV order",
        ctx.storage,
        ctx.clock,
        lambda line: line.channel == "linear_tv",
        write,
    )


def _element(line: BookLine, network: str | None) -> dict[str, Any]:
    """One line. Spots only when the line is sold by the spot; otherwise its units under their own name."""
    counted = {"per_unit": "spots", "CPM": "impressions", "CPP": "ratingPoints"}
    unit = counted.get(line.cost_method)
    formats = line.selections.get("formats") or line.selections.get("format_options")
    body = {
        "salesElementId": line.deal_id or line.line_item_id,
        "name": line.name,
        "network": network,
        "daypart": line.targeting.get("daypart"),
        "demo": line.targeting.get("audiences"),
        "spotLength": formats,
        "costMethod": line.cost_method,
        "rate": line.agreed_rate,
        "value": line.amount,
        **({unit: line.units} if unit else {}),
    }
    return {k: v for k, v in body.items() if v not in (None, [], {}, "")}


ADAPTER = ExecutionType(
    key="linear_tv",
    label="Linear TV order",
    description="A national spot order for the linear TV lines, to download and send.",
    build=_build,
    role="file",
    gets="Linear TV",
    fields=[ConnectionField("network", "Network", help="As it should read on the order.")],
    live_available=True,
)
