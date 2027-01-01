"""A local stand-in for signing in to a store with a Buyer Passport, from Claude or another MCP client.

    python -m proposal_store.testing.passport_signin --store http://localhost:8401

A person opens http://localhost:8600 and picks which test company they are, and Claude Code sends the
token saved for them. An MCP client that opens http sign-in pages can use OAuth instead; the Claude
desktop app opens only https ones. After that, each message is sent on to the store with a passport and a
fresh signature, as the 1.0 working draft asks. Accepting a deal waits for a person to approve it on a
page of its own.

Not for production, and not part of the specification: it is the registry, the sign-in and the buyer's
key in one process, and anyone at this computer can sign in as any test company.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import secrets
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import create_auth_routes, create_protected_resource_routes
from mcp.server.auth.settings import ClientRegistrationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from ..passport import thumbprint
from .passport import Agent, Key, Registry, b64

TOKEN_LIFE = 3600
WAITING_LIFE = 900  # how long a sign-in or a deal waits for a person
PROOF_LIFE = 3600
HEADER_FILE = "passport-header.json"  # beside the state file; Claude Code's `headersHelper` reads it


@dataclass(frozen=True)
class Identity:
    """A test company a person can sign in as, and what its passport says."""

    id: str
    company: str
    domain: str
    level: str
    client: str | None = None
    client_domain: str | None = None
    about: str = ""


IDENTITIES = {
    i.id: i
    for i in (
        Identity(
            "meridian-atlas",
            "Meridian Media Group",
            "meridianmedia.example",
            "client_confirmed",
            "Atlas Air",
            "atlasair.example",
            "Atlas Air has confirmed this agency. Sees agreed prices and can make deals.",
        ),
        Identity(
            "alpha-volt",
            "Agency Alpha",
            "agency-alpha.example",
            "agency_declared",
            "Volt Motors",
            "volt.example",
            "Volt Motors has not confirmed this agency yet. Sees list prices and cannot make deals.",
        ),
        Identity(
            "volt",
            "Volt Motors",
            "voltmotors.example",
            "own_brand",
            "Volt Motors",
            "voltmotors.example",
            "An advertiser buying for itself. Sees agreed prices and can make deals.",
        ),
        Identity(
            "cobalt",
            "Cobalt Media",
            "cobalt.example",
            "client_confirmed",
            "Kite Outdoors",
            "kite.example",
            "Kite Outdoors has confirmed this agency. New here: the seller has to allow it first.",
        ),
        Identity(
            "newcomer",
            "Small Agency",
            "smallagency.example",
            "company_verified",
            about="A real company this seller has never met. Connecting asks the seller for access.",
        ),
    )
}


def _page(title: str, body: str, status: int = 200) -> HTMLResponse:
    style = (
        "body{font:16px/1.5 system-ui,sans-serif;max-width:560px;margin:48px auto;padding:0 20px;"
        "color:#14141f}label,.card{display:block;border:1px solid #d9d9e0;border-radius:12px;"
        "padding:14px 16px;margin:12px 0}small{color:#5b5b6b;display:block}button{font:inherit;"
        "font-weight:600;padding:12px 20px;border-radius:10px;border:1px solid #d9d9e0;background:#fff;"
        "cursor:pointer;margin-right:8px}button.go{background:#d92d2d;border-color:#d92d2d;color:#fff}"
        "dt{color:#5b5b6b}dd{margin:0 0 10px;font-weight:600}.test{color:#b42318;font-weight:600}"
    )
    return HTMLResponse(
        f"<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>{html.escape(title)}</title><style>{style}</style>"
        f"<p class=test>Local test. Not a real Buyer Passport.</p><h1>{html.escape(title)}</h1>{body}",
        status_code=status,
        headers={
            "cache-control": "no-store",
            "x-frame-options": "DENY",
            "referrer-policy": "no-referrer",
        },
    )


def _name(i: Identity) -> str:
    return html.escape(f"{i.company} for {i.client}" if i.client and i.client != i.company else i.company)


def _options(picked: str | None = None) -> str:
    return "".join(
        f"<label><input type=radio name=identity value='{i.id}' required{' checked' * (i.id == picked)}> "
        f"<b>{_name(i)}</b><small>{html.escape(i.about)}</small></label>"
        for i in IDENTITIES.values()
    )


class SignIn:
    """The test registry, the OAuth server and the buyer's signer. Keys, clients and tokens are kept in
    one file, so a restart does not sign anyone out."""

    def __init__(self, url: str, store: str, state: Path | None = None, clock: Any = None) -> None:
        self.url, self.store, self.path = url.rstrip("/"), store.rstrip("/"), state
        self.clock = clock or (lambda: datetime.now(UTC))
        saved = json.loads(state.read_text()) if state and state.exists() else {}
        self.clients: dict[str, dict[str, Any]] = saved.get("clients", {})
        self.access: dict[str, dict[str, Any]] = saved.get("access", {})
        self.refresh: dict[str, dict[str, Any]] = saved.get("refresh", {})
        self.codes: dict[str, tuple[AuthorizationCode, str]] = {}
        self.signing_in: dict[str, tuple[str, AuthorizationParams, float]] = {}
        # For a client that opens only https sign-in pages: one token, for whoever was picked at /
        self.desk: dict[str, Any] = saved.get("desk") or {
            "token": secrets.token_urlsafe(32),
            "identity": None,
        }
        self.desk_tickets: dict[str, float] = {}
        self.deals: dict[str, dict[str, Any]] = {}
        self.proofs: dict[str, tuple[str, float]] = {}
        keys = saved.get("keys", {})
        self.registry = Registry(self.clock, self.url)
        self.registry.key = self._key(keys.get("registry"))
        self.registry.keys = [{**self.registry.key.jwk, "kid": self.registry.key.kid, "use": "sig"}]
        self.agents: dict[str, Agent] = {}
        for i in IDENTITIES.values():
            self.agents[i.id] = Agent(self.clock, i.domain)
            self.agents[i.id].key = self._key(keys.get(i.id))
        self._save()

    @staticmethod
    def _key(seed: str | None) -> Key:
        key = Key()
        if seed:
            key.private = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(seed))
            key.x = b64(key.private.public_key().public_bytes_raw())
            key.kid = thumbprint(key.x)
        return key

    def _save(self) -> None:
        if self.path is None:
            return
        keys = {"registry": self.registry.key, **{i: a.key for i, a in self.agents.items()}}
        body = {
            "keys": {name: k.private.private_bytes_raw().hex() for name, k in keys.items()},
            "clients": self.clients,
            "access": self.access,
            "refresh": self.refresh,
            "desk": self.desk,
        }
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._write(self.path, body)
        self._write(self.path.with_name(HEADER_FILE), {"Authorization": f"Bearer {self.desk['token']}"})

    @staticmethod
    def _write(path: Path, body: dict[str, Any]) -> None:
        draft = path.with_suffix(".new")
        with os.fdopen(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(body, f)
        draft.replace(path)

    # --- OAuth, as the MCP SDK asks for it ---------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        found = self.clients.get(client_id)
        return OAuthClientInformationFull.model_validate(found) if found else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self.clients[str(client_info.client_id)] = client_info.model_dump(mode="json", exclude_none=True)
        self._save()

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and params.resource.rstrip("/") != f"{self.url}/mcp":
            raise AuthorizeError("invalid_target", "this sign-in is only for the test store")
        ticket = secrets.token_urlsafe(32)
        self.signing_in[ticket] = (str(client.client_id), params, time.time() + WAITING_LIFE)
        return f"{self.url}/sign-in?ticket={ticket}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        found = self.codes.get(authorization_code)
        return found[0] if found and found[0].client_id == client.client_id else None

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        found = self.codes.pop(authorization_code.code, None)
        if found is None:
            raise TokenError("invalid_grant", "this code was already used")
        return self._issue(str(client.client_id), found[1])

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        found = self.refresh.get(refresh_token)
        if found is None or found["client_id"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token, client_id=found["client_id"], scopes=[], subject=found["identity"]
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        found = self.refresh.pop(refresh_token.token, None)
        if found is None:
            raise TokenError("invalid_grant", "this refresh token was already used")
        return self._issue(str(client.client_id), found["identity"])

    async def load_access_token(self, token: str) -> AccessToken | None:
        if self.desk["identity"] and secrets.compare_digest(token.encode(), self.desk["token"].encode()):
            return AccessToken(token=token, client_id="desk", scopes=[], subject=self.desk["identity"])
        found = self.access.get(token)
        if found is None or found["expires"] < time.time():
            return None
        return AccessToken(token=token, client_id=found["client_id"], scopes=[], subject=found["identity"])

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self.access.pop(token.token, None)
        self.refresh.pop(token.token, None)
        self._save()

    def _issue(self, client_id: str, identity: str) -> OAuthToken:
        now = time.time()
        self.access = {k: v for k, v in self.access.items() if v["expires"] > now}
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.access[access] = {"client_id": client_id, "identity": identity, "expires": now + TOKEN_LIFE}
        self.refresh[refresh] = {"client_id": client_id, "identity": identity}
        self._save()
        return OAuthToken(access_token=access, expires_in=TOKEN_LIFE, refresh_token=refresh)

    # --- the sign-in page ----------------------------------------------------------

    async def sign_in(self, request: Request) -> Response:
        form = await request.form() if request.method == "POST" else {}
        ticket = str(form.get("ticket") or request.query_params.get("ticket", ""))
        waiting = self.signing_in.get(ticket)
        if waiting is None or waiting[2] < time.time():
            return _page("This sign-in has expired", "<p>Go back to Claude and connect again.</p>", 400)
        client_id, params, _ = waiting
        if request.method == "GET":
            client = self.clients[client_id].get("client_name") or "An app"
            return _page(
                "Sign in with Buyer Passport",
                f"<p><b>{html.escape(client)}</b> wants to use your passport at the store at "
                f"<b>{html.escape(self.store)}</b>. Who are you?</p><form method=post>"
                f"<input type=hidden name=ticket value='{html.escape(ticket)}'>{_options()}"
                "<button class=go name=answer value=yes>Sign in</button>"
                "<button name=answer value=no formnovalidate>Cancel</button></form>",
            )
        del self.signing_in[ticket]
        back = str(params.redirect_uri)
        if form.get("answer") != "yes" or form.get("identity") not in IDENTITIES:
            return RedirectResponse(
                construct_redirect_uri(back, error="access_denied", state=params.state), status_code=303
            )
        code = AuthorizationCode(
            code=secrets.token_urlsafe(32),
            scopes=params.scopes or [],
            expires_at=time.time() + 300,
            client_id=client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
        )
        self.codes[code.code] = (code, str(form["identity"]))
        return RedirectResponse(
            construct_redirect_uri(back, code=code.code, state=params.state), status_code=303
        )

    async def pick(self, request: Request) -> Response:
        """Sign in here, not in the client. The company picked is who the saved token speaks for, so
        picking another one switches at once, with nothing to reconnect."""
        now = time.time()
        self.desk_tickets = {k: until for k, until in self.desk_tickets.items() if until > now}
        note = ""
        if request.method == "POST":
            form = await request.form()
            # the ticket is only on this page, so another site cannot sign you in or out
            if self.desk_tickets.pop(str(form.get("ticket")), None) is None:
                return _page("This page has expired", "<p><a href='/'>Open it again</a>.</p>", 400)
            picked = str(form.get("identity"))
            self.desk["identity"] = picked if form.get("answer") == "yes" and picked in IDENTITIES else None
            self._save()
        ticket = secrets.token_urlsafe(32)
        self.desk_tickets[ticket] = now + WAITING_LIFE
        who = IDENTITIES.get(self.desk["identity"] or "")
        if who:
            note = f"<p class=card>You are signed in as <b>{_name(who)}</b>. Go back to Claude Code.</p>"
        return _page(
            "Sign in with Buyer Passport",
            f"{note}<p>Claude Code will use this passport at the store at <b>{html.escape(self.store)}</b>. "
            f"Who are you?</p><form method=post><input type=hidden name=ticket value='{ticket}'>"
            f"{_options(who.id if who else None)}<button class=go name=answer value=yes>Sign in</button>"
            "<button name=answer value=no formnovalidate>Sign out</button></form>",
        )

    # --- sending messages on to the store ------------------------------------------------

    def proof(self, who: Identity) -> str:
        held = self.proofs.get(who.id)
        now = time.time()
        if held is None or held[1] < now + 60:
            iat = self.registry.now()
            agent = self.agents[who.id]
            claims: dict[str, Any] = {
                "iss": self.url,
                "sub": who.domain,
                "jti": secrets.token_urlsafe(16),
                "iat": iat,
                "exp": iat + PROOF_LIFE,
                "cnf": {"jwk": agent.key.jwk},
                "version": "1.0",
                "buyer": {"domain": who.domain, "legal_name": who.company},
                "agent": {"id": "agt_test", "name": "Passport sign-in (test)"},
                "level": who.level,
            }
            if who.client:
                claims["client"] = {"domain": who.client_domain, "legal_name": who.client}
            if who.level == "client_confirmed":
                claims["confirmed_on"] = "2026-12-01"
                claims["confirmed_by"] = "email"
            text = self.registry.key.jwt("buyer-passport+jwt", claims)
            held = self.proofs[who.id] = (text, now + PROOF_LIFE)
        return held[0]

    async def send(self, http: httpx.AsyncClient, who: Identity, body: bytes, version: str | None) -> Any:
        target = f"{self.store}/mcp"
        headers = {
            **self.agents[who.id].sign(self.proof(who), "POST", target, body),
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
            **({"mcp-protocol-version": version} if version else {}),
        }
        return await http.post(target, content=body, headers=headers)

    async def mcp(self, request: Request) -> Response:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        known = await self.load_access_token(token) if scheme.lower() == "bearer" else None
        if known is None:
            where = f"{self.url}/.well-known/oauth-protected-resource/mcp"
            return JSONResponse(
                {"error": "invalid_token", "error_description": "sign in with a Buyer Passport"},
                401,
                {"www-authenticate": f'Bearer error="invalid_token", resource_metadata="{where}"'},
            )
        if request.method != "POST":
            return Response(status_code=405, headers={"allow": "POST"})
        who, body = IDENTITIES[str(known.subject)], await request.body()
        version = request.headers.get("mcp-protocol-version")
        try:
            message = json.loads(body)
        except ValueError:
            return JSONResponse({"error": "the message is not JSON"}, 400)
        if not isinstance(message, dict):  # a batch could hide an accept from the check below
            return JSONResponse({"error": "send one message at a time"}, 400)
        params = message.get("params")
        call = params if message.get("method") == "tools/call" and isinstance(params, dict) else {}
        if call.get("name") == "accept" and who.level in ("client_confirmed", "own_brand"):
            return JSONResponse(self._ask_first(who, message, body, version))
        try:
            answer = await self.send(request.app.state.http, who, body, version)
        except httpx.HTTPError:
            return JSONResponse({"error": f"the store at {self.store} is not answering"}, 502)
        if answer.status_code in (401, 403):  # say why, rather than let the client sign in again and again
            return JSONResponse(self._refused(message, answer))
        kind = answer.headers.get("content-type")
        return Response(answer.content, answer.status_code, media_type=kind)

    @staticmethod
    def _refused(message: dict[str, Any], answer: httpx.Response) -> dict[str, Any]:
        try:
            told = answer.json()
        except ValueError:
            told = {}
        why = told.get("detail") or told.get("message") or f"status {answer.status_code}"
        return {
            "jsonrpc": "2.0",
            "id": message.get("id"),
            "error": {"code": -32001, "message": f"The store refused this passport: {why}"},
        }

    # --- a person approves each deal ------------------------------------------------------

    def _ask_first(
        self, who: Identity, message: dict[str, Any], body: bytes, version: str | None
    ) -> dict[str, Any]:
        now = time.time()
        self.deals = {k: d for k, d in self.deals.items() if d["until"] > now}
        deal = secrets.token_urlsafe(32)
        asked = message["params"].get("arguments") or {}
        self.deals[deal] = {
            "who": who,
            "asked": asked,
            "body": body,
            "version": version,
            "until": now + WAITING_LIFE,
        }
        text = (
            "Not booked yet. A person must approve this deal first. Give them this link and do not open "
            f"it yourself: {self.url}/approve/{deal} (it works for 15 minutes). Once they say they have "
            "approved it, check proposal_status."
        )
        result = {"content": [{"type": "text", "text": text}], "isError": True}
        return {"jsonrpc": "2.0", "id": message.get("id"), "result": result}

    async def approve(self, request: Request) -> Response:
        key = request.path_params["deal"]
        deal = self.deals.get(key)
        if deal is None or deal["until"] < time.time():
            return _page("This approval has expired", "<p>Ask Claude to accept the deal again.</p>", 404)
        who, asked = deal["who"], deal["asked"]
        if request.method == "GET":
            facts = {
                "Buyer": who.company,
                "Client": who.client or "None named",
                "Store": self.store,
                "Proposal": asked.get("proposal_id"),
                "Amount": f"{asked['amount']:,.2f} in the proposal's currency"
                if isinstance(asked.get("amount"), int | float)
                else asked.get("amount"),
                "Dates": f"{asked.get('flight_start')} to {asked.get('flight_end')}",
            }
            more = {k: v for k, v in asked.items() if k in ("line_item_ids", "selections", "settings") and v}
            facts |= {"Choices": json.dumps(more)} if more else {}
            rows = "".join(f"<dt>{k}</dt><dd>{html.escape(str(v))}</dd>" for k, v in facts.items())
            return _page(
                "Approve this deal?",
                f"<dl class=card>{rows}</dl><form method=post><button class=go name=answer value=yes>"
                "Approve and book</button><button name=answer value=no>Don't book</button></form>",
            )
        form = await request.form()
        self.deals.pop(key, None)
        if form.get("answer") != "yes":
            return _page("Not booked", "<p>Nothing was sent to the store.</p>")
        try:
            answer = await self.send(request.app.state.http, who, deal["body"], deal["version"])
            told = answer.json()
        except (httpx.HTTPError, ValueError):
            return _page(
                "No clear answer from the store", "<p>Check the proposal before trying again.</p>", 502
            )
        result = told.get("result") or {}
        text = " ".join(c.get("text", "") for c in result.get("content", []))
        if answer.status_code != 200 or "error" in told or result.get("isError"):
            why = text or str(told.get("detail") or told.get("message") or told.get("error"))
            return _page("The store did not book it", f"<p>{html.escape(why)}</p>", 409)
        booked = result.get("structuredContent") or {}
        state = str(booked.get("state") or booked.get("status") or "sent").replace("_", " ")
        return _page("Sent to the store", f"<p>The booking is: <b>{html.escape(state)}</b>.</p>")

    # --- what the registry publishes ------------------------------------------------------

    async def published(self, request: Request) -> Response:
        told = self.registry.answer(httpx.Request("GET", f"{self.url}{request.url.path}"))
        return Response(told.content, told.status_code, media_type=told.headers.get("content-type"))


def create_signin_app(
    url: str,
    store: str,
    state: Path | None = None,
    clock: Any = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> Starlette:
    s = SignIn(url, store, state, clock)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with httpx.AsyncClient(transport=transport, timeout=60) as http:
            app.state.http = http
            yield

    registering = ClientRegistrationOptions(enabled=True)
    app = Starlette(
        routes=[
            *create_auth_routes(s, AnyHttpUrl(s.url), client_registration_options=registering),
            *create_protected_resource_routes(
                AnyHttpUrl(f"{s.url}/mcp"), [AnyHttpUrl(s.url)], resource_name="Proposal Store (test)"
            ),
            Route("/", s.pick, methods=["GET", "POST"]),
            Route("/sign-in", s.sign_in, methods=["GET", "POST"]),
            Route("/approve/{deal}", s.approve, methods=["GET", "POST"]),
            Route("/mcp", s.mcp, methods=["GET", "POST", "DELETE"]),
            *(Route(p, s.published) for p in ("/.well-known/buyer-passport", "/keys", "/cancelled")),
        ],
        # Only this computer's own names, so a web page cannot reach it through a rebound address.
        middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])],
        lifespan=lifespan,
    )
    app.state.signin = s
    return app


def main() -> None:
    import uvicorn

    p = argparse.ArgumentParser(description="A local, test-only Buyer Passport sign-in")
    p.add_argument("--store", default="http://localhost:8401", help="the store's PASSPORT_URL")
    p.add_argument("--port", type=int, default=8600)
    p.add_argument("--state", type=Path, default=Path(".demo-keys/passport-signin.json"))
    a = p.parse_args()
    app = create_signin_app(f"http://localhost:{a.port}", a.store, a.state)
    uvicorn.run(app, host="127.0.0.1", port=a.port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
