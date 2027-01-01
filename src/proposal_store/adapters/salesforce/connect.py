"""How a seller connects Salesforce: what the console asks for, and how to build the adapter."""

from __future__ import annotations

from ...errors import Invalid
from ..base import ExecutionAdapter
from ..types import BuildContext, Connection, ConnectionField, ExecutionType
from .adapter import SalesforceAdapter
from .live import LiveSalesforceTransport, org_url
from .sandbox import SandboxSalesforceTransport


def _build(conn: Connection, ctx: BuildContext) -> ExecutionAdapter:
    if conn.config.get("client_secret"):
        c = conn.config
        return SalesforceAdapter(LiveSalesforceTransport(c["url"], c["client_id"], c["client_secret"]))
    return SalesforceAdapter(SandboxSalesforceTransport(ctx.storage, conn.connection_id))


def _check(conn: Connection) -> None:
    needed = {"url": "My Domain address", "client_id": "client id", "client_secret": "client secret"}
    if not any(conn.config.get(k) for k in needed):
        return
    missing = [name for k, name in needed.items() if not conn.config.get(k)]
    if missing:
        raise Invalid(f"a live Salesforce connection also needs its {' and '.join(missing)}")
    org_url(conn.config["url"])


ADAPTER = ExecutionType(
    key="salesforce",
    label="Salesforce",
    description="An opportunity per order: open while it waits, won when booked, lost if rejected.",
    build=_build,
    role="crm",
    fields=[
        ConnectionField("url", "My Domain address", live=True, help="https://….my.salesforce.com"),
        ConnectionField("client_id", "Client id", live=True, help="From your connected app."),
        ConnectionField("client_secret", "Client secret", secret=True, live=True),
    ],
    live_available=True,
    check=_check,
)
