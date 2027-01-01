"""Request plumbing shared by the routers: the store and the verified caller."""

from __future__ import annotations

from fastapi import Depends, Request

from ..errors import Forbidden
from ..models import Principal
from ..passport import HEADER, check_message
from ..store import ProposalStore


def get_store(request: Request) -> ProposalStore:
    return request.app.state.store


VERIFIED = "proposal_store.verified"  # an ASGI scope key: only code in this process can set it


async def by_passport(request: Request, store: ProposalStore, body: bytes) -> Principal | None:
    """The caller, if it sent a Buyer Passport to a store that takes them. A passport that fails a check
    is refused, even beside a valid API key."""
    if not store.passports.on or HEADER not in request.headers:
        return None
    query = request.scope.get("query_string", b"").decode("latin-1")
    target = request.scope["raw_path"].decode("latin-1") + (f"?{query}" if query else "")
    passport = await store.passports.check(request.method, target, request.headers.items(), body)
    store.distribution.met(passport)
    return store.identity.from_passport(passport, request.headers)


async def principal(request: Request, store: ProposalStore = Depends(get_store)) -> Principal:
    who = await identify(request, store)
    if who.kind != "operator":
        store.limiter.take(f"{who.kind}:{who.id}")
    return who


async def identify(request: Request, store: ProposalStore) -> Principal:
    body = await request.body()
    verified = request.scope.get(VERIFIED)
    if verified is not None:  # an MCP tool calling on, for a request /mcp has already checked
        check_message(verified.passport, body)
        return verified
    known = await by_passport(request, store, body)
    if known is not None:
        return known
    headers = {k.lower(): v for k, v in request.headers.items()}
    return store.identity.authenticate(headers)


async def counterparty(who: Principal = Depends(principal)) -> Principal:
    if who.kind == "operator":
        raise Forbidden("use the admin API with an operator key")
    return who


async def operator(who: Principal = Depends(principal)) -> Principal:
    if who.kind != "operator":
        raise Forbidden("operator key required")
    return who
