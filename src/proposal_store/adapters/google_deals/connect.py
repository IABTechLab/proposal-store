"""How a seller connects Google private auctions: what the console asks for, and how to build it."""

from __future__ import annotations

from ...errors import Invalid
from ..base import ExecutionAdapter
from ..deals import DealAdapter, SandboxDeals
from ..gam.live import ServiceAccount
from ..http_api import Kept
from ..types import BuildContext, Connection, ConnectionField, ExecutionType, seller_account
from .live import LiveGoogleDeals


def _build(conn: Connection, ctx: BuildContext) -> ExecutionAdapter:
    key = conn.config.get("service_account_json")
    transport = (
        LiveGoogleDeals(conn.config["network_code"], ServiceAccount(key))
        if key
        else SandboxDeals(ctx.storage, "google_deals", conn.connection_id, prefix="GOOGLE-")
    )
    kept = Kept(ctx.storage, conn.connection_id)
    return DealAdapter("google_deals", "Google private auctions", transport, kept, ("private_auction",))


def _check(conn: Connection) -> None:
    if not conn.config.get("service_account_json"):
        return
    if not (conn.config.get("network_code") or "").isdecimal():
        raise Invalid("a live Google connection needs its network code")
    ServiceAccount(conn.config["service_account_json"])


ASI = "google.com"

ADAPTER = ExecutionType(
    key="google_deals",
    label="Google private auctions",
    description="A private auction deal in Google Ad Manager, under Google's own deal id.",
    build=_build,
    role="ssp",
    fields=[
        ConnectionField("network_code", "Network code", help="Your GAM network code."),
        ConnectionField(
            "service_account_json",
            "Service account key (JSON)",
            secret=True,
            live=True,
            help="The same key as your Google Ad Manager connection works here.",
        ),
        seller_account(ASI),
    ],
    asi=ASI,
    live_available=True,
    check=_check,
)
