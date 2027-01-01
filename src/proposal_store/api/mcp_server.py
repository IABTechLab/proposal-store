"""The buyer API as MCP tools, at /mcp over Streamable HTTP, so a buyer's agent can work with this
store directly.

Each tool calls the store's own buyer API (/op/v1) in-process with the caller's key, so tools enforce
exactly what the API does: the same checks, rules, errors and visibility. Names, descriptions and
parameters come from mcp_tools/tools.json. Stateless: nothing is kept
between calls.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote as urlquote
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, Field
from starlette.requests import Request
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..core.signin import TOKEN
from ..errors import Forbidden, StoreError, Unauthorized
from ..models import Principal
from ..passport import HEADER
from ..store import ProposalStore
from .deps import VERIFIED, by_passport

Json = dict[str, Any]
TOOLS: Json = json.loads((Path(__file__).parent / "mcp_tools" / "tools.json").read_text())
ANNOTATIONS = {
    "read": ToolAnnotations(read_only_hint=True, open_world_hint=True),
    "write": ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True),
    "final": ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=True),
}
# A route's key, passed on to the buyer API. A buyer's passport is checked once, at /mcp.
FORWARD = ("authorization",)


def P(tool: str, param: str) -> str:
    """A parameter's description from tools.json."""
    return TOOLS["tools"][tool]["params"][param]


def _whole(v: Any) -> Any:
    """Whole numbers without a fraction, as JSON clients expect them."""
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, dict):
        return {k: _whole(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_whole(x) for x in v]
    return v


def commitment_key(c: Json) -> str:
    """The same commitment always gets the same key, so an agent that retries accept books once."""
    parts = {
        k: c.get(k)
        for k in (
            "proposal_id",
            "amount",
            "flight_start",
            "flight_end",
            "line_item_ids",
            "selections",
            "settings",
        )
    }
    raw = json.dumps(_whole(parts), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "mcp-" + hashlib.sha256(raw.encode()).hexdigest()[:32]


def explain(status: int, body: Any) -> str:
    """What went wrong, in one line: the store's status, message and each problem."""
    message = body.get("message") if isinstance(body, dict) else None
    problems = ((body.get("details") or {}).get("problems") or []) if isinstance(body, dict) else []
    text = f"The store answered {status}: {message if message is not None else json.dumps(body)}"
    return text + (f" — {'; '.join(map(str, problems))}" if problems else "")


def _clean(body: Json) -> Json:
    return {k: v for k, v in body.items() if v is not None}


# Parameter types shared by several tools (module level: the SDK reads annotations from here).
Lines = list[str] | None
Selections = dict[str, dict[str, list[str]]] | None
Settings = dict[str, dict[str, Any]] | None


class Asset(BaseModel):
    format_ref: str
    url_or_tag: str
    asset_id: str | None = None


def build_server(app: FastAPI) -> MCPServer:
    server = MCPServer(name=TOOLS["name"], instructions=TOOLS["instructions"])

    async def run(ctx: Context, method: str, path: str, body: Json | None = None) -> Any:
        request = ctx.request_context.request
        headers = {k: v for k in FORWARD if (v := request.headers.get(k))} if request is not None else {}
        verified = request.scope.get(VERIFIED) if request is not None else None
        caller = app if verified is None else as_caller(app, verified)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=caller), base_url="http://store"
        ) as client:
            r = await client.request(method, path, headers=headers, json=body)
        data = r.json()
        if r.status_code >= 400:
            # Returned, not raised: a raised error reaches the agent with the SDK's prefix on it.
            return CallToolResult(
                is_error=True, content=[TextContent(type="text", text=explain(r.status_code, data))]
            )
        return data

    def tool(name: str):  # type: ignore[no-untyped-def]
        meta = TOOLS["tools"][name]
        return server.tool(
            name=name, description=meta["description"], annotations=ANNOTATIONS[meta["annotations"]]
        )

    def at(proposal_id: str, rest: str = "") -> str:
        return f"/op/v1/proposals/{urlquote(proposal_id, safe='')}{rest}"

    @tool("find_proposals")
    async def find_proposals(
        ctx: Context,
        channels: Annotated[list[str] | None, Field(description=P("find_proposals", "channels"))] = None,
        category: Annotated[str | None, Field(description=P("find_proposals", "category"))] = None,
        context: Annotated[Json | None, Field(description=P("find_proposals", "context"))] = None,
    ) -> Json:
        merged = {**(context or {}), **({"category": category} if category else {})}
        return await run(
            ctx,
            "POST",
            "/op/v1/proposals/query",
            {"view": "summary", "channels": channels, "context": merged},
        )

    @tool("get_proposal")
    async def get_proposal(
        ctx: Context, proposal_id: Annotated[str, Field(description=P("get_proposal", "proposal_id"))]
    ) -> Json:
        return await run(ctx, "GET", at(proposal_id))

    @tool("search_catalog")
    async def search_catalog(
        ctx: Context,
        proposal_id: Annotated[str, Field(description=P("search_catalog", "proposal_id"))],
        line_item_id: Annotated[str, Field(description=P("search_catalog", "line_item_id"))],
        field: Annotated[str, Field(description=P("search_catalog", "field"))] = "audiences",
        q: Annotated[str | None, Field(description=P("search_catalog", "q"))] = None,
        taxonomy_id: Annotated[str | None, Field(description=P("search_catalog", "taxonomy_id"))] = None,
        provenance: Annotated[str | None, Field(description=P("search_catalog", "provenance"))] = None,
        min_scale: Annotated[int | None, Field(description=P("search_catalog", "min_scale"))] = None,
    ) -> Json:
        query = {
            "line_item_id": line_item_id,
            "field": field,
            "q": q,
            "taxonomy_id": taxonomy_id,
            "provenance": provenance,
            "min_scale": min_scale,
        }
        return await run(ctx, "GET", at(proposal_id, f"/catalog?{urlencode(_clean(query))}"))

    @tool("quote")
    async def quote(
        ctx: Context,
        proposal_id: Annotated[str, Field(description=P("quote", "proposal_id"))],
        amount: Annotated[float | None, Field(description=P("quote", "amount"))] = None,
        line_item_ids: Annotated[Lines, Field(description=P("quote", "line_item_ids"))] = None,
        selections: Annotated[Selections, Field(description=P("quote", "selections"))] = None,
        settings: Annotated[Settings, Field(description=P("quote", "settings"))] = None,
    ) -> Json:
        body = _clean(
            {"amount": amount, "line_item_ids": line_item_ids, "selections": selections, "settings": settings}
        )
        return await run(ctx, "POST", at(proposal_id, "/quote"), body)

    @tool("ask_for_price")
    async def ask_for_price(
        ctx: Context,
        proposal_id: Annotated[str, Field(description=P("ask_for_price", "proposal_id"))],
        flight_start: Annotated[str, Field(description=P("ask_for_price", "flight_start"))],
        flight_end: Annotated[str, Field(description=P("ask_for_price", "flight_end"))],
        budget: Annotated[float, Field(description=P("ask_for_price", "budget"))],
        note: Annotated[str | None, Field(description=P("ask_for_price", "note"))] = None,
    ) -> Json:
        body = {"flight_start": flight_start, "flight_end": flight_end, "budget": budget, "note": note}
        return await run(ctx, "POST", at(proposal_id, "/price"), _clean(body))

    @tool("select")
    async def select(
        ctx: Context,
        proposal_id: Annotated[str, Field(description=P("select", "proposal_id"))],
        selections: Annotated[dict[str, dict[str, list[str]]], Field(description=P("select", "selections"))],
    ) -> Json:
        return await run(ctx, "POST", at(proposal_id, "/select"), {"selections": selections})

    @tool("hold")
    async def hold(
        ctx: Context,
        proposal_id: Annotated[str, Field(description=P("hold", "proposal_id"))],
        amount: Annotated[float, Field(description=P("hold", "amount"))],
        line_item_ids: Annotated[Lines, Field(description=P("hold", "line_item_ids"))] = None,
        selections: Annotated[Selections, Field(description=P("hold", "selections"))] = None,
        settings: Annotated[Settings, Field(description=P("hold", "settings"))] = None,
    ) -> Json:
        body = _clean(
            {"amount": amount, "line_item_ids": line_item_ids, "selections": selections, "settings": settings}
        )
        return await run(ctx, "POST", at(proposal_id, "/hold"), body)

    @tool("release_hold")
    async def release_hold(
        ctx: Context, proposal_id: Annotated[str, Field(description=P("release_hold", "proposal_id"))]
    ) -> Json:
        return await run(ctx, "POST", at(proposal_id, "/hold/release"), {})

    @tool("accept")
    async def accept(
        ctx: Context,
        proposal_id: Annotated[str, Field(description=P("accept", "proposal_id"))],
        amount: Annotated[float, Field(description=P("accept", "amount"))],
        flight_start: Annotated[str, Field(description=P("accept", "flight_start"))],
        flight_end: Annotated[str, Field(description=P("accept", "flight_end"))],
        version: Annotated[int, Field(description=P("accept", "version"))],
        line_item_ids: Annotated[Lines, Field(description=P("accept", "line_item_ids"))] = None,
        selections: Annotated[Selections, Field(description=P("accept", "selections"))] = None,
        settings: Annotated[Settings, Field(description=P("accept", "settings"))] = None,
        category: Annotated[str | None, Field(description=P("accept", "category"))] = None,
        idempotency_key: Annotated[str | None, Field(description=P("accept", "idempotency_key"))] = None,
    ) -> Json:
        commitment = {
            "proposal_id": proposal_id,
            "amount": amount,
            "flight_start": flight_start,
            "flight_end": flight_end,
            "line_item_ids": line_item_ids,
            "selections": selections,
            "settings": settings,
        }
        key = idempotency_key or commitment_key(commitment)
        body = _clean(
            {
                "basis": "spend",
                "amount": amount,
                "flight_start": flight_start,
                "flight_end": flight_end,
                "idempotency_key": key,
                "version": version,
                "category": category,
                "line_item_ids": line_item_ids,
                "selections": selections,
                "settings": settings,
            }
        )
        return await run(ctx, "POST", at(proposal_id, "/accept"), body)

    @tool("counter")
    async def counter(
        ctx: Context,
        proposal_id: Annotated[str, Field(description=P("counter", "proposal_id"))],
        rates: Annotated[dict[str, float] | None, Field(description=P("counter", "rates"))] = None,
        note: Annotated[str | None, Field(description=P("counter", "note"))] = None,
        metrics: Annotated[
            dict[str, dict[str, float]] | None, Field(description=P("counter", "metrics"))
        ] = None,
        materials_due: Annotated[
            dict[str, str] | None, Field(description=P("counter", "materials_due"))
        ] = None,
    ) -> Json:
        body = {
            "asks": [{"line_item_id": k, "gross_rate": v} for k, v in (rates or {}).items()],
            "metrics": [
                {"line_item_id": k, "metric": m, "value": v}
                for k, ms in (metrics or {}).items()
                for m, v in ms.items()
            ],
            "materials_due": [
                {"line_item_id": k, "materials_due": v} for k, v in (materials_due or {}).items()
            ],
            "note": note,
        }
        return await run(ctx, "POST", at(proposal_id, "/counter"), body)

    @tool("decline")
    async def decline(
        ctx: Context,
        proposal_id: Annotated[str, Field(description=P("decline", "proposal_id"))],
        reason: Annotated[str | None, Field(description=P("decline", "reason"))] = None,
    ) -> Json:
        return await run(ctx, "POST", at(proposal_id, "/decline"), {"reason": reason})

    @tool("proposal_status")
    async def proposal_status(
        ctx: Context, proposal_id: Annotated[str, Field(description=P("proposal_status", "proposal_id"))]
    ) -> Json:
        return await run(ctx, "GET", at(proposal_id, "/status"))

    @tool("change_order")
    async def change_order(
        ctx: Context,
        proposal_id: Annotated[str, Field(description=P("change_order", "proposal_id"))],
        flight_start: Annotated[str | None, Field(description=P("change_order", "flight_start"))] = None,
        flight_end: Annotated[str | None, Field(description=P("change_order", "flight_end"))] = None,
        units: Annotated[dict[str, int] | None, Field(description=P("change_order", "units"))] = None,
        rates: Annotated[dict[str, float] | None, Field(description=P("change_order", "rates"))] = None,
        makegood: Annotated[dict[str, int] | None, Field(description=P("change_order", "makegood"))] = None,
        cancel: Annotated[bool, Field(description=P("change_order", "cancel"))] = False,
        reason: Annotated[str | None, Field(description=P("change_order", "reason"))] = None,
    ) -> Json:
        lines: dict[str, Json] = {}
        for field, asked in (("units", units), ("agreed_rate", rates), ("extra_units", makegood)):
            for line_item_id, value in (asked or {}).items():
                lines.setdefault(line_item_id, {})[field] = value
        body = {
            "flight_start": flight_start,
            "flight_end": flight_end,
            "lines": lines,
            "cancel": cancel,
            "reason": reason,
        }
        return await run(ctx, "POST", at(proposal_id, "/changes"), _clean(body))

    @tool("answer_change")
    async def answer_change(
        ctx: Context,
        proposal_id: Annotated[str, Field(description=P("answer_change", "proposal_id"))],
        change_id: Annotated[str, Field(description=P("answer_change", "change_id"))],
        approve: Annotated[bool, Field(description=P("answer_change", "approve"))],
        note: Annotated[str | None, Field(description=P("answer_change", "note"))] = None,
    ) -> Json:
        body = {"answer": "approve" if approve else "decline", "note": note}
        return await run(
            ctx, "POST", at(proposal_id, f"/changes/{urlquote(change_id, safe='')}"), _clean(body)
        )

    @tool("report_problem")
    async def report_problem(
        ctx: Context,
        proposal_id: Annotated[str, Field(description=P("report_problem", "proposal_id"))],
        category: Annotated[str, Field(description=P("report_problem", "category"))],
        description: Annotated[str, Field(description=P("report_problem", "description"))],
        severity: Annotated[str, Field(description=P("report_problem", "severity"))] = "warning",
        line_item_id: Annotated[str | None, Field(description=P("report_problem", "line_item_id"))] = None,
    ) -> Json:
        body = {
            "category": category,
            "description": description,
            "severity": severity,
            "line_item_id": line_item_id,
        }
        return await run(ctx, "POST", at(proposal_id, "/problems"), _clean(body))

    @tool("supply_creative")
    async def supply_creative(
        ctx: Context,
        proposal_id: Annotated[str, Field(description=P("supply_creative", "proposal_id"))],
        line_item_id: Annotated[str, Field(description=P("supply_creative", "line_item_id"))],
        assets: Annotated[list[Asset], Field(description=P("supply_creative", "assets"))],
    ) -> Json:
        line = {"assets": [a.model_dump(exclude_none=True) for a in assets]}
        return await run(ctx, "POST", at(proposal_id, "/supply"), {"lines": {line_item_id: line}})

    @tool("request_custom_proposal")
    async def request_custom_proposal(
        ctx: Context,
        message: Annotated[str, Field(description=P("request_custom_proposal", "message"))],
        context: Annotated[Json | None, Field(description=P("request_custom_proposal", "context"))] = None,
    ) -> Json:
        return await run(ctx, "POST", "/op/v1/requests", {"message": message, "context": context or {}})

    @tool("list_requests")
    async def list_requests(ctx: Context) -> Json:
        return await run(ctx, "GET", "/op/v1/requests")

    @tool("reply_to_request")
    async def reply_to_request(
        ctx: Context,
        request_id: Annotated[str, Field(description=P("reply_to_request", "request_id"))],
        message: Annotated[str, Field(description=P("reply_to_request", "message"))],
        client: Annotated[str | None, Field(description=P("reply_to_request", "client"))] = None,
    ) -> Json:
        body = {"message": message, "client": client}
        return await run(ctx, "POST", f"/op/v1/requests/{urlquote(request_id, safe='')}/reply", body)

    @tool("withdraw_request")
    async def withdraw_request(
        ctx: Context,
        request_id: Annotated[str, Field(description=P("withdraw_request", "request_id"))],
        reason: Annotated[str | None, Field(description=P("withdraw_request", "reason"))] = None,
    ) -> Json:
        path = f"/op/v1/requests/{urlquote(request_id, safe='')}/withdraw"
        return await run(ctx, "POST", path, {"reason": reason})

    return server


def as_caller(app: ASGIApp, who: Principal) -> ASGIApp:
    """The buyer API for a tool whose caller /mcp has already checked. A passport's signature is for /mcp and
    works once, so the tool's own call cannot carry it."""

    async def call(scope: Scope, receive: Receive, send: Send) -> None:
        await app({**scope, VERIFIED: who}, receive, send)

    return call


class BuyerOnly:
    """/mcp needs a Buyer Passport, or a route key as a bearer token. Without one, nothing reaches MCP."""

    def __init__(self, store: ProposalStore, mcp: ASGIApp) -> None:
        self.store = store
        self.mcp = mcp

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        try:
            if self.store.passports.on and HEADER in headers:
                request = Request(scope, receive)
                body = await request.body()
                who = await by_passport(request, self.store, body)
                await self.mcp({**scope, VERIFIED: who}, replay(body, receive), send)
                return
            scheme, _, token = headers.get("authorization", "").partition(" ")
            signin = self.store.signin
            if signin.on and (not token or (scheme.lower() == "bearer" and token.startswith(TOKEN))):
                if not token:
                    raise Unauthorized("sign in to use this store")
                who = await signin.caller(token)
                await self.mcp({**scope, VERIFIED: who}, receive, send)
                return
            who = self.store.identity.authenticate(headers)
            if who.kind == "operator":
                raise Forbidden("MCP is for buyers; use the admin API with an operator key")
        except StoreError as exc:
            where = f"{self.store.signin.url}/.well-known/oauth-protected-resource/mcp"
            again = {"www-authenticate": f'Bearer resource_metadata="{where}"'}
            answer = JSONResponse(
                exc.to_dict(),
                exc.status,
                again if exc.status == 401 and self.store.signin.on and HEADER not in headers else None,
                media_type=exc.media_type,
            )
            await answer(scope, receive, send)
            return
        await self.mcp(scope, receive, send)


def replay(body: bytes, receive: Receive) -> Receive:
    """The request body again, for the app after the one that read it to check its signature."""
    sent = False

    async def again() -> Message:
        nonlocal sent
        if sent:
            return await receive()
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return again


def install(app: FastAPI, store: ProposalStore) -> MCPServer:
    """Serve the tools at /mcp. The returned server's session_manager must run for the app's lifetime."""
    server = build_server(app)
    starlette_app = server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        # A passport or a key is required, so a page rebinding DNS to this host gets nothing without one.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    endpoint = next(r for r in starlette_app.routes if isinstance(r, Route) and r.path == "/mcp").endpoint
    app.router.routes.append(
        Route("/mcp", endpoint=BuyerOnly(store, endpoint), methods=["GET", "POST", "DELETE"])
    )
    return server
