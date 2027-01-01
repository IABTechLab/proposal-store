"""How a seller connects Index Exchange: what the console asks for, and how to build the adapter."""

from __future__ import annotations

from ...errors import Invalid
from ..base import ExecutionAdapter
from ..types import BuildContext, Connection, ConnectionField, ExecutionType, seller_account
from .adapter import IndexExchangeAdapter
from .live import LiveIndexExchangeTransport
from .sandbox import SandboxIndexExchangeTransport


def _whole(conn: Connection, key: str, label: str) -> int | None:
    value = conn.config.get(key)
    if not value:
        return None
    if not value.isdecimal():
        raise Invalid(f"the {label} is a number")
    return int(value)


def _build(conn: Connection, ctx: BuildContext) -> ExecutionAdapter:
    token = conn.config.get("api_token")
    transport = (
        LiveIndexExchangeTransport(token)
        if token
        else SandboxIndexExchangeTransport(ctx.storage, conn.connection_id)
    )
    account = _whole(conn, "account_id", "account id") or 0
    return IndexExchangeAdapter(transport, account, _whole(conn, "dsp_id", "DSP id"))


def _check(conn: Connection) -> None:
    account = _whole(conn, "account_id", "account id")
    _whole(conn, "dsp_id", "DSP id")
    if conn.config.get("api_token") and account is None:
        raise Invalid("a live Index Exchange connection also needs its account id")


ASI = "indexexchange.com"

ADAPTER = ExecutionType(
    key="index_exchange",
    label="Index Exchange",
    description="A deal for each programmatic line, for the buyer's DSP seat.",
    build=_build,
    role="ssp",
    fields=[
        ConnectionField("account_id", "Account id", help="Your Index Exchange account id."),
        ConnectionField("api_token", "API token", secret=True, live=True),
        ConnectionField("dsp_id", "DSP id", help="Only if a buyer's seat id is used by more than one DSP."),
        seller_account(ASI),
    ],
    asi=ASI,
    live_available=True,
    check=_check,
)
