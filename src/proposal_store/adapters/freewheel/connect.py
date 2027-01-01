"""How a seller connects FreeWheel: what the console asks for, and how to build the adapter."""

from __future__ import annotations

from ...errors import Invalid
from ..base import ExecutionAdapter
from ..http_api import Kept
from ..types import BuildContext, Connection, ConnectionField, ExecutionType, seller_account
from .adapter import FreeWheelAdapter
from .live import LiveFreeWheelTransport
from .sandbox import SandboxFreeWheelTransport

LIVE = {
    "client_id": "client id",
    "client_secret": "client secret",
    "ad_unit_ids": "ad unit ids",
    "time_zone": "time zone",
}


def _ids(conn: Connection) -> list[str]:
    ids = [i.strip() for i in (conn.config.get("ad_unit_ids") or "").split(",") if i.strip()]
    if not all(i.isdecimal() for i in ids):
        raise Invalid("the ad unit ids are numbers, with commas between them")
    return ids


def _build(conn: Connection, ctx: BuildContext) -> ExecutionAdapter:
    c = conn.config
    network = c.get("network_id") or "sandbox"
    if c.get("client_secret"):
        live = LiveFreeWheelTransport(
            c["client_id"],
            c["client_secret"],
            _ids(conn),
            c["time_zone"],
            platform=c.get("platform"),
            channel=conn.channels[0] if conn.channels else "video",
            kept=Kept(ctx.storage, conn.connection_id),
        )
        return FreeWheelAdapter(live, network)
    transport = SandboxFreeWheelTransport(clock=ctx.clock, storage=ctx.storage, state_key=conn.connection_id)
    return FreeWheelAdapter(transport, network)


def _check(conn: Connection) -> None:
    _ids(conn)
    if not any(conn.config.get(k) for k in LIVE):
        return
    missing = [name for k, name in LIVE.items() if not conn.config.get(k)]
    if missing:
        raise Invalid(f"a live FreeWheel connection also needs its {' and '.join(missing)}")


ASI = "freewheel.tv"

ADAPTER = ExecutionType(
    key="freewheel",
    label="FreeWheel",
    description="Programmatic deals in FreeWheel Streaming Hub, by deal id.",
    build=_build,
    fields=[
        ConnectionField("network_id", "Network id", help="Your FreeWheel network id."),
        ConnectionField("client_id", "Client id", live=True, help="From API Management in Streaming Hub."),
        ConnectionField("client_secret", "Client secret", secret=True, live=True),
        ConnectionField(
            "ad_unit_ids", "Ad unit ids", live=True, help="The ad units deals run in, with commas between."
        ),
        ConnectionField(
            "time_zone", "Time zone", live=True, help="As FreeWheel writes it: (GMT-05:00) America - New York"
        ),
        ConnectionField(
            "platform", "Buyer platform", help="Only if a buyer's seat id is used on more than one."
        ),
        seller_account(ASI),
    ],
    asi=ASI,
    live_available=True,
    check=_check,
)
