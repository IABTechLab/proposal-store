"""The deal file step: which DSP to write it for."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..base import BookLine, BookRequest, ExecutionAdapter
from ..deals import PROGRAMMATIC, to_deal
from ..files import FileAdapter
from ..types import BuildContext, Connection, ConnectionField, ExecutionType
from .formats import FORMATS


def _build(conn: Connection, ctx: BuildContext) -> ExecutionAdapter:
    dsp, shape = FORMATS[conn.config.get("dsp", "")]

    def write(
        request: BookRequest, lines: list[BookLine], file_id: str, written_at: datetime, cancelled: bool
    ) -> Any:
        deals = [shape(to_deal(request, line), not cancelled) for line in lines]
        return {
            "dsp": dsp,
            "status": "cancelled" if cancelled else "active",
            "written_at": written_at.isoformat(),
            "proposal_id": request.proposal_id,
            "buyer": request.buyer_name,
            "advertiser": request.advertiser,
            "seats": request.buyer_seats,
            "start_date": request.flight_start.isoformat(),
            "end_date": request.flight_end.isoformat(),
            "deals": deals,
        }

    def takes(line: BookLine) -> bool:
        return line.mechanism in PROGRAMMATIC and line.cost_method == "CPM"

    return FileAdapter("dsp_deals", "Deal file for a DSP", ctx.storage, ctx.clock, takes, write)


ADAPTER = ExecutionType(
    key="dsp_deals",
    label="Deal file for a DSP",
    description="A file with a deal for each programmatic line, in one DSP's terms, to download and send.",
    build=_build,
    role="file",
    gets="Programmatic deals",
    fields=[
        ConnectionField("dsp", "DSP", choices=tuple((key, label) for key, (label, _) in FORMATS.items())),
    ],
    live_available=True,
)
