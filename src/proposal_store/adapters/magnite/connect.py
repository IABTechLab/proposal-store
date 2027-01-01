"""How a seller connects Magnite: what the console asks for, and how to build the adapter."""

from __future__ import annotations

from ...errors import Invalid
from ..base import ExecutionAdapter
from ..deals import DealAdapter, SandboxDeals
from ..http_api import Kept
from ..types import BuildContext, Connection, ConnectionField, ExecutionType, seller_account
from .live import LiveClearLine


def _build(conn: Connection, ctx: BuildContext) -> ExecutionAdapter:
    c = conn.config
    live = bool(c.get("password"))
    transport = (
        LiveClearLine(c["email"], c["password"], active=c.get("start") == "on")
        if live
        else SandboxDeals(ctx.storage, "magnite", conn.connection_id)
    )
    kept = Kept(ctx.storage, conn.connection_id)
    return DealAdapter("magnite", "Magnite", transport, kept, can_find=not live)


def _check(conn: Connection) -> None:
    if bool(conn.config.get("email")) != bool(conn.config.get("password")):
        raise Invalid("a live Magnite connection needs both the email and the password")


ASI = "rubiconproject.com"

ADAPTER = ExecutionType(
    key="magnite",
    label="Magnite",
    description="A ClearLine deal for each programmatic line.",
    build=_build,
    role="ssp",
    fields=[
        ConnectionField("email", "Email", live=True, help="A ClearLine user that can make deals."),
        ConnectionField("password", "Password", secret=True, live=True),
        ConnectionField(
            "start",
            "New deals",
            choices=(("", "Off until someone switches them on"), ("on", "On right away")),
            help="ClearLine takes no dates or buyer from the store, so check a deal before it runs.",
        ),
        seller_account(ASI),
    ],
    asi=ASI,
    live_available=True,
    check=_check,
)
