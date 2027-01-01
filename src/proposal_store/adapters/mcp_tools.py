"""Calls another system's MCP tools (Streamable HTTP), for the adapters whose vendor offers those.

A vendor's tools can change without notice, so each call is first checked against the arguments the
server says the tool takes. One it does not take is refused, never dropped: a deal without its
inventory or its dates is not the deal that was sold.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from ..errors import AdapterError
from .http_api import Unanswered


class McpTools:
    def __init__(
        self,
        name: str,
        url: str,
        headers: Callable[[], Awaitable[dict[str, str]]],
        server: Any = None,
        timeout: float = 60,
    ) -> None:
        self.name = name  # the vendor, as people read it
        self.url = url
        self.headers = headers
        self.server = server  # tests pass an in-memory MCP server
        self.timeout = timeout

    async def call(self, tool: str, arguments: dict[str, Any]) -> Any:
        """The tool's answer: its structured content, else its text read as JSON, else the text."""
        if self.server is not None:
            return await self._run(Client(self.server), tool, arguments)
        timeout = httpx2.Timeout(self.timeout)
        async with httpx2.AsyncClient(headers=await self.headers(), timeout=timeout) as http:
            return await self._run(
                Client(streamable_http_client(self.url, http_client=http)), tool, arguments
            )

    async def offers(self, tool: str) -> None:
        """Sign in and see that the tool is there, without calling it."""
        if self.server is not None:
            return await self._run(Client(self.server), tool, None)
        async with httpx2.AsyncClient(headers=await self.headers(), timeout=self.timeout) as http:
            return await self._run(Client(streamable_http_client(self.url, http_client=http)), tool, None)

    async def _run(self, connecting: Client, tool: str, arguments: dict[str, Any] | None) -> Any:
        try:
            async with connecting as client:
                offered = {t.name: t for t in (await client.list_tools()).tools}
                if tool not in offered:
                    raise AdapterError(f"{self.name} does not offer {tool} to this account")
                if arguments is None:
                    return None
                schema = offered[tool].input_schema or {}
                extra = sorted(set(arguments) - set(schema.get("properties") or {}))
                if extra and schema.get("additionalProperties") is not True:
                    raise AdapterError(f"{self.name}'s {tool} does not take {', '.join(extra)}")
                result = await client.call_tool(tool, arguments, read_timeout_seconds=self.timeout)
        except Exception as exc:
            raise self._why(exc) from exc
        text = "\n".join(c.text for c in result.content if getattr(c, "text", None))
        if result.is_error:
            raise AdapterError(f"{self.name} refused {tool}: {text[:300] or 'no reason given'}")
        if result.structured_content is not None:
            found = result.structured_content
            if set(found) != {"result"} or not isinstance(found["result"], str):
                return found["result"] if set(found) == {"result"} else found
            text = found["result"]
        try:
            return json.loads(text)
        except ValueError:
            return text

    def _why(self, exc: BaseException) -> AdapterError:
        """The cause, out of the groups the MCP client wraps it in."""
        causes: list[BaseException] = [exc]
        while causes:
            one = causes.pop()
            if isinstance(one, AdapterError):
                return one
            if isinstance(one, httpx2.HTTPStatusError):
                if one.response.status_code in (401, 403):
                    return AdapterError(f"{self.name} did not accept the sign-in")
                return Unanswered(f"{self.name} answered {one.response.status_code}")
            causes += getattr(one, "exceptions", ())
            causes += [c for c in (one.__cause__,) if c is not None]
        return Unanswered(f"{self.name} could not be reached ({type(exc).__name__})")
