"""How a seller connects Operative: what the console asks for, and how to build the adapter."""

from __future__ import annotations

from ..base import ExecutionAdapter
from ..types import BuildContext, Connection, ConnectionField, ExecutionType
from .adapter import OperativeAdapter
from .sandbox import SandboxOperativeTransport


def _build(conn: Connection, ctx: BuildContext) -> ExecutionAdapter:
    transport = SandboxOperativeTransport(clock=ctx.clock, storage=ctx.storage, state_key=conn.connection_id)
    return OperativeAdapter(transport, conn.config.get("tenant") or "sandbox")


ADAPTER = ExecutionType(
    key="operative",
    label="Operative",
    description="Sales orders and line items in Operative.One.",
    build=_build,
    role="oms",
    fields=[
        ConnectionField("tenant", "Tenant", help="Your Operative.One tenant."),
        ConnectionField("api_url", "API URL", live=True),
        ConnectionField("username", "API user", live=True),
        ConnectionField("password", "API password", secret=True, live=True),
    ],
)
