"""How a seller connects PubMatic: what the console asks for, and how to build the adapter."""

from __future__ import annotations

from ..base import ExecutionAdapter, NotSupported
from ..deals import Deal, DealAdapter, SandboxDeals
from ..http_api import Kept, https_url
from ..types import BuildContext, Connection, ConnectionField, ExecutionType, seller_account
from .live import URL, LivePubMatic


class _Sandbox(SandboxDeals):
    """Refuses what the live client cannot do, so a test order goes the way a real one would."""

    async def change(self, deal_ref: str, deal: Deal) -> None:
        raise NotSupported(f"change deal {deal_ref} in PubMatic; the store cannot do that there")

    async def look(self, deal_ref: str) -> tuple[str, list[str]]:
        deal = self.deals.get(deal_ref)
        return ("active", []) if deal else ("missing", ["PubMatic has no such deal"])

    async def stop(self, deal_ref: str) -> None:
        raise NotSupported(f"stop deal {deal_ref} in PubMatic; the store cannot do that there")


def _build(conn: Connection, ctx: BuildContext) -> ExecutionAdapter:
    key = conn.config.get("api_key")
    transport = (
        LivePubMatic(key, https_url(conn.config.get("url") or URL, "MCP address"))
        if key
        else _Sandbox(ctx.storage, "pubmatic", conn.connection_id, prefix="PM-")
    )
    kept = Kept(ctx.storage, conn.connection_id)
    return DealAdapter("pubmatic", "PubMatic", transport, kept, can_find=not key)


def _check(conn: Connection) -> None:
    if conn.config.get("url"):
        https_url(conn.config["url"], "MCP address")


ASI = "pubmatic.com"

ADAPTER = ExecutionType(
    key="pubmatic",
    label="PubMatic",
    description="A deal for each programmatic line, under PubMatic's own deal id.",
    build=_build,
    role="ssp",
    fields=[
        ConnectionField("api_key", "API key", secret=True, live=True, help="For PubMatic's MCP server."),
        ConnectionField("url", "MCP address", help=f"Only if yours is not {URL}"),
        seller_account(ASI),
    ],
    asi=ASI,
    live_available=True,
    check=_check,
)
