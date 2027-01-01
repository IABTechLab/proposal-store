"""How a seller connects an OpenDirect OMS: what the console asks for, and how to build the adapter."""

from __future__ import annotations

from ...errors import Invalid
from ..base import ExecutionAdapter
from ..http_api import Kept, https_url
from ..types import BuildContext, Connection, ConnectionField, ExecutionType
from .adapter import OpenDirectAdapter
from .live import LiveOpenDirectTransport
from .sandbox import SandboxOpenDirectTransport


def _build(conn: Connection, ctx: BuildContext) -> ExecutionAdapter:
    c = conn.config
    publisher = c.get("publisher_id") or ctx.seller_id
    if c.get("url"):
        live = LiveOpenDirectTransport(
            c["url"],
            access_token=c.get("access_token"),
            token_url=c.get("token_url"),
            client_id=c.get("client_id", ""),
            client_secret=c.get("client_secret", ""),
            channel=conn.channels[0] if conn.channels else "display",
            kept=Kept(ctx.storage, conn.connection_id),
        )
        return OpenDirectAdapter(live, publisher)
    transport = SandboxOpenDirectTransport(clock=ctx.clock, storage=ctx.storage, state_key=conn.connection_id)
    return OpenDirectAdapter(transport, publisher)


def _check(conn: Connection) -> None:
    c = conn.config
    signing = {k: c.get(k) for k in ("token_url", "client_id", "client_secret")}
    if not c.get("url"):
        if c.get("access_token") or any(signing.values()):
            raise Invalid("a live OpenDirect connection also needs the OMS address")
        return
    https_url(c["url"], "OMS address")
    if not c.get("publisher_id"):
        raise Invalid("a live OpenDirect connection also needs your publisher id in the OMS")
    if any(signing.values()):
        if not all(signing.values()):
            raise Invalid("signing in needs the token address, the client id and the client secret")
        https_url(c["token_url"], "token address")
    elif not c.get("access_token"):
        raise Invalid("a live OpenDirect connection needs an access token, or a client id and secret")


ADAPTER = ExecutionType(
    key="opendirect",
    label="OpenDirect OMS",
    description="Accounts, orders and lines in an order management system on OpenDirect 2.1.",
    build=_build,
    role="oms",
    fields=[
        ConnectionField("publisher_id", "Publisher id", help="Your organization id in the OMS."),
        ConnectionField("url", "OMS address", live=True, help="With the version, e.g. https://…/v2.1"),
        ConnectionField("access_token", "Access token", secret=True, live=True, help="Or sign in below."),
        ConnectionField("token_url", "Token address", live=True),
        ConnectionField("client_id", "Client id", live=True),
        ConnectionField("client_secret", "Client secret", secret=True, live=True),
    ],
    live_available=True,
    check=_check,
)
