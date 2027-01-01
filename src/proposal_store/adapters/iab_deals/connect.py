"""How a seller connects an IAB Tech Lab Deals API: what the console asks for, and how to build it."""

from __future__ import annotations

from ...errors import Invalid
from ..base import ExecutionAdapter
from ..deals import DealAdapter, SandboxDeals
from ..http_api import Kept, https_url
from ..types import BuildContext, Connection, ConnectionField, ExecutionType
from .live import LiveDealsApi


def _build(conn: Connection, ctx: BuildContext) -> ExecutionAdapter:
    c = conn.config
    transport = (
        LiveDealsApi(
            https_url(c["url"], "MCP address"), c["origin"], c["seller"], c.get("api_key"), c.get("provider")
        )
        if c.get("url")
        else SandboxDeals(ctx.storage, "iab_deals", conn.connection_id, prefix="IAB-")
    )
    return DealAdapter("iab_deals", "IAB Deals API", transport, Kept(ctx.storage, conn.connection_id))


def _check(conn: Connection) -> None:
    c = conn.config
    if not c.get("url"):
        if c.get("api_key"):
            raise Invalid("a live Deals API connection also needs its MCP address")
        return
    https_url(c["url"], "MCP address")
    missing = [name for k, name in (("origin", "domain"), ("seller", "seller name")) if not c.get(k)]
    if missing:
        raise Invalid(f"a live Deals API connection also needs your {' and '.join(missing)}")


ADAPTER = ExecutionType(
    key="iab_deals",
    label="IAB Deals API",
    description="A deal for each programmatic line, on a server that speaks IAB Tech Lab's Deals API.",
    build=_build,
    role="ssp",
    fields=[
        ConnectionField("url", "MCP address", live=True, help="e.g. https://…/mcp"),
        ConnectionField("api_key", "API key", secret=True, live=True, help="If the server asks for one."),
        ConnectionField("origin", "Your domain", help="Where bids are answered from."),
        ConnectionField("seller", "Seller name"),
        ConnectionField("provider", "Send deals on to", help="A provider id on that server, e.g. ttd."),
    ],
    live_available=True,
    check=_check,
)
