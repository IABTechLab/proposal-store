"""The HTTP app: buyer API, admin API and the publisher console."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware

from ..errors import StoreError
from ..store import ProposalStore
from . import admin, buyer, mcp_server, openapi, signin

CONSOLE = Path(__file__).parent / "console"


class NoCacheFiles(StaticFiles):
    """The console's scripts and styles: revalidated on every load, so a store upgrade never runs
    yesterday's modules against today's API."""

    async def get_response(self, path: str, scope):  # type: ignore[no-untyped-def]
        response = await super().get_response(path, scope)
        response.headers["cache-control"] = "no-cache"
        return response


async def _time_limits(store: ProposalStore) -> None:
    """Once a minute: turn down orders whose approval ran out of time, and finish the ones a system was
    not ready for."""
    while True:
        try:
            await store.gateway.expire()
            await store.gateway.finish_waiting()
        except Exception:  # noqa: BLE001 - one bad minute must not stop the next
            logging.getLogger(__name__).exception("could not check approval time limits and waiting orders")
        await asyncio.sleep(60)


def create_app(store: ProposalStore) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with mcp.session_manager.run():  # /mcp answers only while this runs
            timer = asyncio.create_task(_time_limits(store))
            try:
                yield
            finally:
                timer.cancel()

    # /docs and /openapi.json come from openapi.install.
    app = FastAPI(title="Proposal Store", version="0.1.0", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.store = store
    # Lists repeat the same keys for every line, so they shrink about ten times. Event streams pass through.
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=5)
    openapi.install(app)

    @app.exception_handler(StoreError)
    async def store_error(_: Request, exc: StoreError) -> JSONResponse:
        wait = exc.details.get("retry_after")
        headers = {"retry-after": str(wait)} if wait is not None else None
        return JSONResponse(exc.to_dict(), exc.status, headers, exc.media_type)

    @app.exception_handler(RequestValidationError)
    async def invalid_body(_: Request, exc: RequestValidationError) -> JSONResponse:
        # The same problem document as every other error, so clients read one shape.
        problems = []
        for e in exc.errors():
            loc = [str(p) for p in e.get("loc", ()) if p != "body"]
            problems.append(f"{'.'.join(loc) or 'body'}: {e.get('msg', 'invalid')}")
        body = {"error": "invalid", "message": "the request body is not valid"}
        return JSONResponse({**body, "details": {"problems": problems}}, status_code=422)

    @app.get("/health", tags=["meta"])
    def health() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/.well-known/openproposal", tags=["meta"])
    def discovery() -> dict[str, Any]:
        p = store.passports
        sign_in = {"sign_in": f"{p.url}/sign-in"} if store.signin.on else {}
        passport = {"buyer_passport": {"issuer": p.issuer, "url": p.url, **sign_in}} if p.on else {}
        return {
            "seller_id": store.settings.seller_id,
            "seller_name": store.settings.seller_name,
            "api": "/op/v1",
            "verbs": ["get_proposals", "accept", "counter", "decline"],
            "auth": ["bearer_api_key", *passport],
            "onboarding": "/op/v1/access-requests",
            **passport,
        }

    app.include_router(buyer.router)
    app.include_router(admin.router)
    # The buyer API as MCP tools (Streamable HTTP). Each tool calls /op/v1 with the caller's key.
    mcp = mcp_server.install(app, store)
    app.state.mcp = mcp
    if store.signin.on:
        signin.install(app, store)  # the sign-in and approval pages, and tokens for assistants
    app.mount("/console/assets", NoCacheFiles(directory=CONSOLE / "assets"), name="console-assets")

    @app.get("/", include_in_schema=False)
    def console() -> FileResponse:
        return FileResponse(CONSOLE / "index.html", headers={"cache-control": "no-cache"})

    return app
