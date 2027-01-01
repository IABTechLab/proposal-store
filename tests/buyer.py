"""A buyer's agent for the tests: calls one store's buyer API over HTTP."""

from __future__ import annotations

from typing import Any

import httpx
import httpx2

from proposal_store.passport import PassportChecker
from proposal_store.testing.passport import Agent, Registry

ADDRESS = "https://store.example"  # what a passport is signed for, wherever the test sends it

Json = dict[str, Any]


class Refused(Exception):
    def __init__(self, status: int, body: Any) -> None:
        super().__init__(f"{status} {body}")
        self.status, self.body = status, body


class Passported(httpx.Auth, httpx2.Auth):
    """Signs each request with a passport that proves one of a buyer's clients: its first, unless named."""

    requires_request_body = True

    def __init__(self, store: Any, who: str = "alpha", client: str | None = None) -> None:
        if not store.passports.on:
            registry = Registry(store.clock)
            storage, issuer = store.book.storage, registry.issuer
            store.passports = PassportChecker(storage, store.clock, issuer, ADDRESS, registry.transport)
            store.test_registry = registry
        self.registry, buyer = store.test_registry, store.identity.buyer(who)
        self.agent = Agent(store.clock, buyer.domain)
        self.client = client or next(iter(buyer.advertiser_parties.values())).domain

    def auth_flow(self, request: Any) -> Any:
        proof = self.registry.proof(self.agent, "client_confirmed", self.client)
        url = ADDRESS + request.url.raw_path.decode()
        request.headers.update(self.agent.sign(proof, request.method, url, request.content))
        yield request


class Buyer:
    def __init__(self, transport: httpx.AsyncBaseTransport, base: str, auth: Passported) -> None:
        self.http = httpx.AsyncClient(transport=transport, base_url=base, auth=auth)

    async def call(self, method: str, path: str, body: Json | None = None) -> Json:
        r = await self.http.request(method, f"/op/v1{path}", json=body)
        if r.status_code >= 400:
            raise Refused(r.status_code, r.json())
        return r.json()

    async def proposals(self, channels: list[str] | None = None) -> list[Json]:
        body = {"view": "summary", "channels": channels, "context": {}}
        return (await self.call("POST", "/proposals/query", body))["proposals"]

    async def proposal(self, pid: str) -> Json:
        return await self.call("GET", f"/proposals/{pid}")

    async def status(self, pid: str) -> Json:
        return await self.call("GET", f"/proposals/{pid}/status")

    async def counter(self, pid: str, **asks: Any) -> Json:
        return await self.call("POST", f"/proposals/{pid}/counter", asks)

    async def accept(self, pid: str, amount: float, key: str = "volt-q4-000001", **more: Any) -> Json:
        flight = {"flight_start": "2026-12-01", "flight_end": "2026-12-31"}
        if "version" not in more:
            more["version"] = (await self.proposal(pid))["version"]
        body = {"amount": amount, "idempotency_key": key, **flight, **more}
        return await self.call("POST", f"/proposals/{pid}/accept", body)

    async def supply(self, pid: str, line: str, **data: Any) -> Json:
        return await self.call("POST", f"/proposals/{pid}/supply", {"lines": {line: data}})
