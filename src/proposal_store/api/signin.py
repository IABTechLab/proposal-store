# ruff: noqa: E501 - the pages' own HTML and CSS
"""The pages a person signs in and approves deals on, and the tokens their assistant gets.

What they do is in `core/signin.py`. The assistant connects by the MCP authorization rules: OAuth 2.1 with
PKCE, through the MCP SDK's own endpoints. Every page is this store's; the registry shows none of them.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from html import escape
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import create_auth_routes, create_protected_resource_routes
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..core.gateway import _duration as duration
from ..core.signin import (
    APP_LIFE,
    APPROVE_WITHIN,
    APPS,
    SESSION_LIFE,
    TICKET_LIFE,
    TICKETS,
    TOKEN_LIFE,
    client_domain,
    hashed,
)
from ..core.signin import SignIn as People
from ..errors import Forbidden, NotFound, StoreError, Unauthorized
from ..models import Commitment, Proposal
from ..passport import Passport
from ..store import ProposalStore

BROWSER, SESSION = "ps_code", "ps_signin"  # cookies: one waiting for its code, one signed in
CODE_LIFE = 300
ASKED = 4096  # letters an app may send about itself, or in one request to connect
AN_HOUR = {"/register": 60, "/authorize": 300}  # from one source

STYLE = """
:root{color-scheme:light;--line:#dcdce3;--muted:#5b5b6b;--ink:#14141f;--go:#1f3fbf}
*{box-sizing:border-box}body{font:16px/1.5 system-ui,sans-serif;color:var(--ink);background:#f6f6f9;margin:0;padding:40px 16px}
main{max-width:560px;margin:auto;background:#fff;border:1px solid var(--line);border-radius:14px;padding:28px}
h1{font-size:24px;line-height:1.25;margin:0 0 12px}.who{color:var(--muted);font-weight:600;margin:0 0 6px}
p{margin:0 0 14px}label{display:block;font-weight:600;margin:0 0 6px}
input[type=text],input[type=email]{font:inherit;width:100%;padding:11px 12px;border:1px solid #9a9aa8;border-radius:9px;margin:0 0 16px}
input.code{font-size:24px;letter-spacing:.3em}button{font:inherit;font-weight:600;padding:11px 18px;border-radius:9px;
border:1px solid #9a9aa8;background:#fff;color:var(--ink);cursor:pointer;margin:0 8px 8px 0}
button.go{background:var(--go);border-color:var(--go);color:#fff}:focus-visible{outline:3px solid #8fa4ff;outline-offset:2px}
.note{color:var(--muted);font-size:14px}.bad{background:#fdecea;border-radius:9px;padding:10px 12px}
.ok{background:#e8f6ec;border-radius:9px;padding:10px 12px}
dl{display:grid;grid-template-columns:max-content 1fr;gap:6px 18px;margin:0 0 18px}dt{color:var(--muted)}dd{margin:0;font-weight:600}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;margin:0 0 18px;font-size:15px}
th,td{text-align:left;padding:8px 10px 8px 0;border-bottom:1px solid var(--line)}th{color:var(--muted);font-weight:600}
.num{text-align:right;padding-right:0}td+.num{padding-left:10px}details{margin:0 0 18px}pre{white-space:pre-wrap;overflow-wrap:anywhere;font-size:12px}
"""


def page(
    seller: str, title: str, body: str, status: int = 200, problem: str = "", posts_to: str = ""
) -> HTMLResponse:
    """`posts_to`: another site this page's form may end at, which browsers check after a redirect too."""
    nonce = secrets.token_urlsafe(16)
    told = f'<p class="bad" role="alert">{escape(problem)}</p>' if problem else ""
    return HTMLResponse(
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<title>{escape(title)} · {escape(seller)}</title><style nonce="{nonce}">{STYLE}</style></head><body>'
        f'<main><p class="who">{escape(seller)}</p><h1>{escape(title)}</h1>{told}{body}</main></body></html>',
        status_code=status,
        headers={
            "cache-control": "no-store",
            "content-security-policy": f"default-src 'none'; style-src 'nonce-{nonce}'; base-uri 'none'; "
            f"form-action 'self' {posts_to}; frame-ancestors 'none'",
            "x-frame-options": "DENY",
            "x-content-type-options": "nosniff",
            "referrer-policy": "no-referrer",
        },
    )


def field(name: str, value: str) -> str:
    return f'<input type="hidden" name="{name}" value="{escape(value)}">'


def button(do: str, label: str, go: bool = False) -> str:
    return (
        f'<button{" class=go" if go else ""} name="do" value="{do}"{"" if go else " formnovalidate"}>'
        f"{escape(label)}</button>"
    )


def stamp(secret: str) -> str:
    """Ties a form to the signed-in browser that was shown it."""
    return hashlib.sha256(f"form:{secret}".encode()).hexdigest()


class Assistants:
    """The store as the sign-in server for AI assistants, in the shape the MCP SDK asks for."""

    def __init__(self, people: People) -> None:
        self.people, self.storage = people, people.storage
        self.codes: dict[str, tuple[AuthorizationCode, str]] = {}  # five minutes each, so memory will do

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        found = self.storage.get(APPS, client_id)
        return OAuthClientInformationFull.model_validate(found["app"]) if found else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or []:
            local = uri.scheme == "http" and uri.host in ("localhost", "127.0.0.1", "[::1]")
            if uri.scheme != "https" and not local:
                raise RegistrationError(
                    "invalid_redirect_uri", "use an https address, or this computer's own"
                )
        app = client_info.model_dump(mode="json", exclude_none=True)
        if len(json.dumps(app)) > ASKED:
            raise RegistrationError("invalid_client_metadata", "that is too long")
        self.people.purge()
        self._keep(str(client_info.client_id), app)

    def _keep(self, client_id: str, app: dict[str, Any], until: float | None = None) -> None:
        until = until or self.people.now() + APP_LIFE
        self.storage.put(APPS, client_id, {"app": app, "until": until})

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource and params.resource.rstrip("/") != f"{self.people.url}/mcp":
            raise AuthorizeError("invalid_target", "this sign-in is only for this store")
        ticket = secrets.token_urlsafe(32)
        body = {"client_id": client.client_id, "params": params.model_dump(mode="json")}
        if len(json.dumps(body)) > ASKED:
            raise AuthorizeError("invalid_request", "that is too long")
        self.people.purge()
        self.storage.put(TICKETS, hashed(ticket), {**body, "until": self.people.now() + TICKET_LIFE})
        return f"{self.people.url}/sign-in?connect={ticket}"

    def ticket(self, ticket: str) -> dict[str, Any] | None:
        found = self.people._get(TICKETS, hashed(ticket)) if ticket else None
        app = self.storage.get(APPS, found["client_id"]) if found else None
        if not found or not app:
            return None
        params = AuthorizationParams.model_validate(found["params"])
        where = urlsplit(str(params.redirect_uri))
        name = str(app["app"].get("client_name") or "An app")[:80]
        return {
            **found,
            "params": params,
            "name": name,
            "at": where.hostname,
            "origin": f"{where.scheme}://{where.netloc}",
        }

    def refuse(self, ticket: str, asked: dict[str, Any]) -> str:
        self.storage.delete(TICKETS, hashed(ticket))
        p = asked["params"]
        return construct_redirect_uri(str(p.redirect_uri), error="access_denied", state=p.state)

    def allow(
        self, ticket: str, asked: dict[str, Any], session: dict[str, Any], passport: Passport, proof: str
    ) -> str:
        if not self.storage.delete(TICKETS, hashed(ticket)):
            raise Forbidden("this sign-in was already used")
        p, client_id = asked["params"], str(asked["client_id"])
        link = self.people.connect(session, client_id, f"{asked['name']} ({asked['at']})", passport, proof)
        app = self.storage.get(APPS, client_id)
        if app:  # keep it for as long as this person stays connected
            self._keep(client_id, app["app"], self.people.now() + SESSION_LIFE + APP_LIFE)
        now = time.time()
        self.codes = {k: v for k, v in self.codes.items() if v[0].expires_at > now}
        code = AuthorizationCode(
            code=secrets.token_urlsafe(32),
            scopes=p.scopes or [],
            expires_at=now + CODE_LIFE,
            client_id=client_id,
            code_challenge=p.code_challenge,
            redirect_uri=p.redirect_uri,
            redirect_uri_provided_explicitly=p.redirect_uri_provided_explicitly,
            resource=p.resource,
        )
        self.codes[code.code] = (code, link)
        return construct_redirect_uri(str(p.redirect_uri), code=code.code, state=p.state)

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
        return self._issue(found[1], str(client.client_id))

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        found = self.people.token(refresh_token, "refresh")
        if found is None or found["app_id"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token, client_id=found["app_id"], scopes=[], subject=found["link_id"]
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        if not self.people.use_refresh(refresh_token.token):
            raise TokenError("invalid_grant", "this refresh token was already used")
        return self._issue(str(refresh_token.subject), str(client.client_id))

    def _issue(self, link: str, client_id: str) -> OAuthToken:
        try:
            access, refresh = self.people.issue(link, client_id)
        except Unauthorized as exc:
            raise TokenError("invalid_grant", exc.message) from None
        return OAuthToken(access_token=access, expires_in=TOKEN_LIFE, refresh_token=refresh)

    async def load_access_token(self, token: str) -> AccessToken | None:
        found = self.people.token(token, "access")
        return AccessToken(token=token, client_id=found["app_id"], scopes=[]) if found else None

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self.people.revoke(token.token)


class Pages:
    def __init__(self, store: ProposalStore, people: People, assistants: Assistants) -> None:
        self.store, self.people, self.assistants = store, people, assistants

    def show(self, title: str, body: str, **more: Any) -> HTMLResponse:
        return page(self.store.settings.seller_name, title, body, **more)

    def _cookie(self, response: Response, name: str, value: str, life: int) -> None:
        secure = self.people.url.startswith("https://")
        response.set_cookie(name, value, max_age=life, path="/", secure=secure, httponly=True, samesite="lax")

    @staticmethod
    def _stamped(form: Any, secret: str) -> bool:
        return secrets.compare_digest(str(form.get("stamp", "")).encode(), stamp(secret).encode())

    # --- signing in ------------------------------------------------------------------------

    async def sign_in(self, request: Request) -> Response:
        """One address for the whole sign-in: the email, the code, then the client."""
        form: Any = await request.form() if request.method == "POST" else {}
        ticket = str(form.get("connect") or request.query_params.get("connect") or "")
        deal = str(form.get("approve") or request.query_params.get("approve") or "")
        keep = (field("connect", ticket) if ticket else "") + (field("approve", deal) if deal else "")
        asked = self.assistants.ticket(ticket) if ticket else None
        if ticket and asked is None:
            return self.show(
                "This sign-in has expired", "<p>Go back to your assistant and connect again.</p>", status=400
            )
        if self.people.problem():
            return self.show("You can't sign in yet", "<p>Ask your contact here.</p>", status=503)
        secret = request.cookies.get(SESSION, "")
        session, do = self.people.session(secret), str(form.get("do") or "")
        browser = request.cookies.get(BROWSER, "")
        if do == "cancel" and asked:
            return RedirectResponse(self.assistants.refuse(ticket, asked), status_code=303)
        try:
            if do == "email":
                source = request.client.host if request.client else ""
                browser = await self.people.start(str(form.get("email", "")), source)
                response = self._code_page(browser, keep)
                self._cookie(response, BROWSER, browser, 600)
                return response
            if do == "code":
                secret = self.people.finish(browser, str(form.get("code", "")))
                back = f"/approve/{deal}" if deal else f"/sign-in?connect={ticket}" if ticket else "/sign-in"
                done = RedirectResponse(back, status_code=303)
                done.delete_cookie(BROWSER, path="/")
                self._cookie(done, SESSION, secret, SESSION_LIFE)
                return done
        except StoreError as exc:
            problem = exc.message[:1].upper() + exc.message[1:] + "."
            if do == "code" and self.people.waiting_for(browser):
                return self._code_page(browser, keep, problem)
            return self._email_page(keep, problem, str(form.get("email", "")))
        if session is None or (deal and self.people.now() - session["code_at"] > APPROVE_WITHIN):
            return self._email_page(keep, email=session["email"] if session else "")
        if do and not self._stamped(form, secret):
            return self.show(
                "This page has expired", '<p><a href="/sign-in">Open it again</a>.</p>', status=400
            )
        if do == "out":
            self.people.sign_out(secret)
            response = self.show("You're signed out", '<p><a href="/sign-in">Sign in</a></p>')
            response.delete_cookie(SESSION, path="/")
            return response
        if asked:
            return await self._connect(session, secret, ticket, asked, form, do)
        return await self._home(session, secret, form, do)

    def _email_page(self, keep: str, problem: str = "", email: str = "") -> HTMLResponse:
        return self.show(
            "Sign in",
            f'<form method="post" action="/sign-in">{keep}<label for="email">Work email</label>'
            f'<input id="email" type="email" name="email" value="{escape(email)}" autocomplete="email" required '
            f"autofocus>{button('email', 'Send me a code', go=True)}</form>",
            problem=problem,
            status=400 if problem else 200,
        )

    def _code_page(self, browser: str, keep: str, problem: str = "") -> HTMLResponse:
        email = self.people.waiting_for(browser) or ""
        return self.show(
            "Check your email",
            f"<p>We sent a code to <b>{escape(email)}</b>.</p>"
            f'<form method="post" action="/sign-in">{keep}<label for="code">Code</label>'
            '<input id="code" class="code" type="text" name="code" inputmode="numeric" '
            f'autocomplete="one-time-code" maxlength="9" required autofocus>{button("code", "Sign in", go=True)}'
            '</form><p class="note">Type it only here. Never give it to an AI assistant.</p>',
            problem=problem,
            status=400 if problem else 200,
        )

    async def _connect(
        self, session: dict[str, Any], secret: str, ticket: str, asked: dict[str, Any], form: Any, do: str
    ) -> Response:
        """Which client, and whether this assistant may use the sign-in."""
        typed, problem, alone = str(form.get("client", "")), "", False
        if do in ("allow", "alone"):
            try:
                client = None if do == "alone" else client_domain(typed)
                passport, proof = await self.people.prove(session["email"], client)
                if client and passport.client is None:
                    alone = True
                    problem = (
                        f"{passport.buyer.legal_name} isn't set up to buy for {client}. "
                        "Ask whoever looks after your Buyer Passport to add it."
                    )
                else:
                    self.people.principal(passport)
                    return RedirectResponse(
                        self.assistants.allow(ticket, asked, session, passport, proof), status_code=303
                    )
            except StoreError as exc:
                problem = told(exc)
        name = escape(asked["name"])
        return self.show(
            f"Connect {asked['name']}",
            f"<p>You're signed in as <b>{escape(session['email'])}</b>. <b>{name}</b> at "
            f"<b>{escape(str(asked['at']))}</b> will be able to see your prices here and ask questions for you. "
            "It can't approve a deal.</p>"
            f'<form method="post" action="/sign-in">{field("connect", ticket)}{field("stamp", stamp(secret))}'
            '<label for="client">Client\'s website</label>'
            f'<input id="client" type="text" name="client" value="{escape(typed)}" placeholder="voltmotors.example" '
            f'autocapitalize="none" spellcheck="false" autofocus>{button("allow", "Connect", go=True)}'
            f"{button('alone', 'Connect without a client') if alone else ''}{button('cancel', 'Cancel')}</form>"
            '<p class="note">Buying for your own company? Type its own website.</p>',
            problem=problem,
            posts_to=asked["origin"],
        )

    async def _home(self, session: dict[str, Any], secret: str, form: Any, do: str) -> Response:
        problem = said = ""
        link = str(form.get("link", ""))
        try:
            if do == "end":
                self.people.disconnect(session["email"], link)
            elif do == "switch":
                client = client_domain(str(form.get("client", "")))
                passport = await self.people.switch(session["email"], link, client)
                if client and passport.client is None:
                    problem = f"{passport.buyer.legal_name} isn't set up to buy for {client}."
                else:
                    said = '<p class="ok" role="status">Saved.</p>'
        except StoreError as exc:
            problem = told(exc)
        mark = field("stamp", stamp(secret))
        rows = "".join(
            f'<form method="post" action="/sign-in">{mark}{field("link", x["link_id"])}'
            f'<label for="{x["link_id"]}">{escape(x["app"])} is buying for</label>'
            f'<input id="{x["link_id"]}" type="text" name="client" value="{escape(x["client"] or "")}" '
            f'placeholder="No client" autocapitalize="none" spellcheck="false">'
            f"{button('switch', 'Save', go=True)}{button('end', 'Disconnect')}</form>"
            for x in self.people.links(session["email"])
        )
        none = f"<p>To connect an assistant, add this address to it:</p><p><b>{escape(self.people.url)}/mcp</b></p>"
        return self.show(
            "You're signed in",
            f"{said}<p>{escape(session['email'])}</p>{rows or none}"
            f'<form method="post" action="/sign-in">{mark}{button("out", "Sign out")}</form>',
            problem=problem,
        )

    # --- approving a deal (§ 6.4) ---------------------------------------------------------------

    async def approve(self, request: Request) -> Response:
        id = request.path_params["id"]
        secret = request.cookies.get(SESSION, "")
        session = self.people.session(secret)
        if session is None or self.people.now() - session["code_at"] > APPROVE_WITHIN:
            return RedirectResponse(f"/sign-in?approve={id}", status_code=303)
        try:
            if request.method == "POST":
                form = await request.form()
                if not self._stamped(form, secret) or form.get("do") not in ("yes", "no"):
                    raise Forbidden("this page has expired. Open the link again")
                booking = await self.people.answer(
                    session, id, form.get("do") == "yes", str(form.get("seen", ""))
                )
                if booking is None:
                    return self.show("Not approved", "<p>Nothing was booked.</p>")
                waiting = booking.state == "pending_approval"
                state = "The publisher has to approve it too." if waiting else "It's with the publisher."
                return self.show(
                    "Approved",
                    f"<p>{state}</p><p>We've emailed you a copy. You can go back to your assistant.</p>"
                    f'<p class="note">Order {escape(booking.booking_id)}</p>',
                )
            question, who, _ = await self.people.look(session, id)
            if question["state"] != "waiting":
                return self.show("Already answered", f"<p>This was {question['state']}.</p>")
            assert who.passport is not None and who.passport.person is not None
            proposal = self.store.distribution.get_for(who, question["proposal_id"])
            if proposal.version != question["version"]:
                raise Forbidden("the proposal has changed since. Ask your assistant to try again")
            effect, seen = {}, ""
            if question["kind"] == "change":
                effect, seen = await self.people.effect(question, str(proposal.booking_id))
            title, facts = self._facts(question, proposal, who.passport, effect)
        except NotFound:
            return self.show(
                "Nothing to approve here", "<p>Check the link, and who you're signed in as.</p>", status=404
            )
        except StoreError as exc:
            return self.show("This can't go ahead", "", problem=told(exc), status=exc.status)
        body = self.store.distribution.render_for(who, proposal)
        full = f"<details><summary>Everything in this version</summary><pre>{escape(json.dumps(body, indent=2, default=str))}</pre></details>"
        if not who.passport.person.may_approve:
            return self.show(
                title,
                f"{facts}{full}<p class='bad'>{escape(who.passport.buyer.legal_name)} hasn't named you to approve "
                "deals. Send this page's address to someone who can.</p>",
            )
        no = button("no", "Don't approve")
        return self.show(
            title,
            f'{facts}{full}<form method="post">{field("stamp", stamp(secret))}{field("seen", seen)}{button("yes", "Approve", go=True)}'
            f'{no}</form><p class="note">Signed in as {escape(session["email"])}</p>',
        )

    def _facts(
        self, question: dict[str, Any], proposal: Proposal, passport: Passport, effect: dict[str, Any]
    ) -> tuple[str, str]:
        client = passport.client
        rows = {
            "Buyer": f"{passport.buyer.legal_name} ({passport.buyer.domain})",
            "Client": f"{client.legal_name} ({client.domain})" if client else "None",
            "Proposal": f"{proposal.name}, version {proposal.version}",
        }
        names = {li.line_item_id: li.name for li in proposal.line_items}
        if question["kind"] == "accept":
            c = Commitment.model_validate(question["body"])
            _, _, booked, _ = self.store.gateway.terms(proposal, c)
            if c.category:
                rows["Category"] = c.category
            rows["Dates"] = f"{c.flight_start} to {c.flight_end}"
            rows["Total"] = f"{sum(b.amount for b in booked):,.2f} {c.currency}"
            head = "<th>Line</th><th class=num>Units</th><th class=num>Rate</th><th class=num>Cost</th>"
            lines = "".join(
                f"<tr><td>{escape(names[b.line_item_id])}{choices(c, b.line_item_id)}</td><td class=num>{b.units:,}</td>"
                f"<td class=num>{b.agreed_rate:,.2f} {escape(b.cost_method)}</td><td class=num>{b.amount:,.2f}</td></tr>"
                for b in booked
            )
            policy = "".join(terms(names[b.line_item_id], proposal.line(b.line_item_id)) for b in booked)
            return "Approve this deal?", f"{definition(rows)}{table(head, lines)}{policy}"
        booking = self.store.book.booking(str(proposal.booking_id))
        if question["kind"] == "answer":
            change = next(x for x in booking.changes if x.change_id == question["body"]["change_id"])
            if change.state != "waiting":
                raise Forbidden("this change was already answered")
            before, after = change.before.model_dump(mode="json"), change.after.model_dump(mode="json")
            cancel = change.request.cancel
        else:
            before, after = effect["before"], effect["after"]
            cancel = question["body"]["cancel"]
        money = booking.commitment.currency
        if notice := effect.get("notice"):
            rows["Cancellation fee"] = (
                f"{notice['fee']:,.2f} {money}" if notice["within_terms"] else f"Not set: {notice['why']}"
            )
        rows["Dates"] = was_now(*(f"{x['flight_start']} to {x['flight_end']}" for x in (before, after)))
        rows["Total"] = was_now(*(f"{x['total']:,.2f} {money}" for x in (before, after)))
        head = "<th>Line</th><th>Units</th><th>Rate</th>"
        lines = "".join(
            f"<tr><td>{escape(names.get(i, i))}</td><td>{was_now(_units(b), _units(after['lines'][i]))}</td>"
            f"<td>{was_now(_rate(b), _rate(after['lines'][i]))}</td></tr>"
            for i, b in before["lines"].items()
            if i in after["lines"]
        )
        title = "Cancel this order?" if cancel else "Approve this change?"
        return title, f"{definition(rows)}{table(head, lines)}"


def told(exc: StoreError) -> str:
    """A refusal, for a person to read."""
    reason = getattr(exc, "reason", None) or exc.details.get("reason")
    plain = {
        "buyer_unknown": "Your company doesn't have a Buyer Passport yet. It can sign up in the IAB Tech Lab "
        "Agent Registry.",
        "sign_in_not_allowed": "Your company doesn't let this email address sign in.",
        "access_pending": "Your company has asked for access here, and the publisher hasn't answered yet. "
        "Try again later.",
        "registry_unavailable": "We can't reach the IAB Tech Lab Agent Registry. Try again in a minute.",
        "seller_unknown": "This publisher isn't set up in the Agent Registry yet.",
    }
    return plain.get(str(reason)) or exc.message[:1].upper() + exc.message[1:] + "."


def definition(rows: dict[str, str]) -> str:
    return f"<dl>{''.join(f'<dt>{escape(k)}</dt><dd>{escape(v)}</dd>' for k, v in rows.items())}</dl>"


def table(head: str, rows: str) -> str:
    return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table></div>'


def was_now(was: str, now: str) -> str:
    return was if was == now else f"{was} → {now}"


def choices(commitment: Commitment, line_item_id: str) -> str:
    """What the buyer picked on a line, under its name. What comes with the line is in the full version."""
    picked = {k: ", ".join(v) for k, v in commitment.selections.get(line_item_id, {}).items() if v}
    picked |= {k: _plain(v) for k, v in commitment.settings.get(line_item_id, {}).items()}
    return "".join(
        f'<br><span class="note">{escape(k.replace("_", " ").capitalize())}: {escape(v)}</span>'
        for k, v in picked.items()
    )


def _plain(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, default=str)


def _units(line: dict[str, float]) -> str:
    return f"{line['units']:,.0f}"


def _rate(line: dict[str, float]) -> str:
    return f"{line['agreed_rate']:,.2f}"


def terms(name: str, line: Any) -> str:
    """The terms a person should see before the full text: cancelling, and when creative is due."""
    shown: dict[str, str] = {}
    policy = line.get("cancellation_policy")
    options = getattr(policy, "available", None) or (policy if isinstance(policy, list) else [policy])
    words = [
        w for o in options if (w := cancelling(o.model_dump(mode="json") if hasattr(o, "model_dump") else o))
    ]
    if words:
        shown["Cancelling"] = " Or: ".join(words)
    creatives = line.get("creatives")
    due = getattr(creatives, "materials_due_latest", None)
    if due:
        shown["Creative due"] = str(due)
    return f"<p><b>{escape(name)}</b></p>{definition(shown)}" if shown else ""


def cancelling(option: Any) -> str:
    """One cancellation option (spec §5.5.7) in words."""
    if not isinstance(option, dict) or "notice_duration" not in option:
        return "" if not option else option if isinstance(option, str) else json.dumps(option, default=str)
    if not option.get("max_share"):
        return "Can't be cancelled."
    days = duration(option["notice_duration"]).days
    share = "All of it" if option["max_share"] == 1 else f"Up to {option['max_share']:.0%}"
    unit = "day's" if days == 1 else "days'"
    fees = [f for f in option.get("fees") or [] if f.get("calculation") != "none"]
    fee = " A fee applies; see the full terms." if fees else " No fee."
    return f"{share}, with {days} {unit} notice.{fee}"


def guarded(inner: ASGIApp, people: People, pages: Pages, path: str) -> ASGIApp:
    """The SDK's page for an app that anyone may register, so: only so often from one place, and never on to
    the app's own address from `/authorize`. That is for after the person has agreed, on our page."""

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        source = (scope.get("client") or ("",))[0]
        if scope["method"] != "OPTIONS" and not people.count(f"{path}:{hashed(source)}", AN_HOUR[path]):
            busy = pages.show("Try again later", "<p>Too many apps are connecting from here.</p>", status=429)
            return await busy(scope, receive, send)
        stopped = False

        async def checked(message: Message) -> None:
            nonlocal stopped
            if message["type"] == "http.response.start":
                to = dict(message["headers"]).get(b"location", b"").decode("latin-1")
                if to and not to.startswith(f"{people.url}/"):
                    stopped = True
                    said = "<p>The app asked in a way we don't understand. Go back to it and try again.</p>"
                    await pages.show("This app can't connect", said, status=400)(scope, receive, send)
            if not stopped:
                await send(message)

        await inner(scope, receive, checked)

    return app


def install(app: FastAPI, store: ProposalStore) -> None:
    people = store.signin
    assistants = Assistants(people)
    pages = Pages(store, people, assistants)
    url = AnyHttpUrl(people.url)
    sdk = create_auth_routes(
        assistants,
        url,
        client_registration_options=ClientRegistrationOptions(enabled=True),
        revocation_options=RevocationOptions(enabled=True),
    )
    for route in sdk:
        if route.path in AN_HOUR:
            route.app = guarded(route.app, people, pages, route.path)
    app.router.routes += [
        *sdk,
        *create_protected_resource_routes(
            AnyHttpUrl(f"{people.url}/mcp"), [url], resource_name=store.settings.seller_name
        ),
        Route("/sign-in", pages.sign_in, methods=["GET", "POST"]),
        Route("/approve/{id}", pages.approve, methods=["GET", "POST"]),
    ]
