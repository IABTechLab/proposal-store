"""How a seller connects Google Ad Manager: what the console asks for, and how to build the adapter."""

from __future__ import annotations

from pathlib import Path

from ...errors import Invalid
from ..base import ExecutionAdapter
from ..types import BuildContext, Connection, ConnectionField, ExecutionType, seller_account
from .adapter import GamAdapter
from .live import GamSoap, LiveGamTransport, ServiceAccount
from .sandbox import SandboxGamTransport

GAM_LIVE = ("service_account_json", "key_path", "advertiser_id")


def _gam_key(conn: Connection) -> str:
    if conn.config.get("service_account_json"):
        return conn.config["service_account_json"]
    try:
        return Path(conn.config["key_path"]).read_text()
    except OSError as exc:
        raise Invalid(f"cannot read the GAM key file ({exc.strerror})") from None


def _check(conn: Connection) -> None:
    if not any(conn.config.get(k) for k in GAM_LIVE):
        return
    if not conn.config.get("network_code"):
        raise Invalid("a live GAM connection needs its network code")
    if not (conn.config.get("service_account_json") or conn.config.get("key_path")):
        raise Invalid("a live GAM connection needs the service account key, pasted or as a file path")
    ServiceAccount(_gam_key(conn))  # a key that does not parse is refused here, not at booking time


def _build(conn: Connection, ctx: BuildContext) -> ExecutionAdapter:
    network = conn.config.get("network_code") or "sandbox"
    approve = conn.config.get("approve_orders") == "yes"
    if any(conn.config.get(k) for k in GAM_LIVE):
        soap = GamSoap(network, ServiceAccount(_gam_key(conn)))
        live = LiveGamTransport(soap, conn.config.get("advertiser_id") or None)
        return GamAdapter(live, network, approve=approve)
    transport = SandboxGamTransport(clock=ctx.clock, storage=ctx.storage, state_key=conn.connection_id)
    return GamAdapter(transport, network, approve=approve, limits=True)


ASI = "google.com"

ADAPTER = ExecutionType(
    key="gam",
    label="Google Ad Manager",
    description="Orders, line items and programmatic deals in a GAM network.",
    build=_build,
    fields=[
        ConnectionField("network_code", "Network code", help="Your GAM network code."),
        ConnectionField(
            "service_account_json",
            "Service account key (JSON)",
            secret=True,
            live=True,
            help="Paste the key file of a service account added as an API user in the network.",
        ),
        ConnectionField(
            "key_path",
            "Key file path",
            live=True,
            help="Or the key file's path on the store's server.",
        ),
        ConnectionField(
            "advertiser_id",
            "Advertiser id",
            live=True,
            help="Optional: book every order under this GAM advertiser, not one per buyer.",
        ),
        ConnectionField(
            "approve_orders",
            "Order approval in Google",
            choices=(("", "Someone approves it there"), ("yes", "Approve it automatically")),
            help="An approved order can start delivering.",
        ),
        seller_account(ASI),
    ],
    asi=ASI,
    live_available=True,
    check=_check,
)
