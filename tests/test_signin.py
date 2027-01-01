"""People signing in with a code sent to their work email, and approving deals (Buyer Passport § 6)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import secrets
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import httpx2
import pytest
from conftest import template_input, to
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from proposal_store import Settings
from proposal_store.api import create_app
from proposal_store.models import Offer
from proposal_store.passport import Access, Passport, PassportChecker, PassportRefused, thumbprint
from proposal_store.testing.passport import Agent, Registry, b64

BASE, SAM, LEE = "https://store.example", "sam@agency-alpha.example", "lee@agency-alpha.example"
BACK = "https://claude.ai/api/mcp/auth_callback"
DEAL = {"amount": 50_000, "line_item_ids": ["disp"], "flight_start": "2026-12-01", "flight_end": "2026-12-20"}


class World:
    def __init__(self, store, clock):
        self.store, self.clock, self.mail = store, clock, []
        self.registry = r = Registry(clock)
        store.settings.passport_sign_in, store.settings.seller_domain = True, "harborstreet.example"
        store.passports = PassportChecker(store.storage, clock, r.issuer, BASE, r.transport)
        store.signin.passports = store.passports

        async def send(to, subject, text):
            self.mail.append((to, subject, text))

        store.signin.send = send
        x = b64(store.signin.key().public_key().public_bytes_raw())
        r.sellers[thumbprint(x)] = "harborstreet.example"
        r.buyers["agency-alpha.example"] = {
            "clients": {"volt.example": "client_confirmed", "hope.example": "agency_declared"},
            "approvers": [LEE],
        }
        self.app = create_app(store)

    def browser(self):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=BASE)

    def code(self):
        return re.search(r"is (\d{6})", self.mail[-1][2])[1]

    def later(self, **by):
        self.clock.at += timedelta(**by)

    async def enter(self, web, email, **keep):
        r = await web.post("/sign-in", data={"do": "email", "email": email, **keep})
        assert r.status_code == 200, r.text
        r = await web.post("/sign-in", data={"do": "code", "code": self.code(), **keep})
        assert r.status_code == 303, r.text
        return r.headers["location"]

    async def connect(self, web, email=SAM, client="volt.example"):
        """An assistant connects the way Claude does. Returns its tokens."""
        app = (
            await web.post(
                "/register",
                json={"client_name": "Claude", "redirect_uris": [BACK], "token_endpoint_auth_method": "none"},
            )
        ).json()
        verifier = secrets.token_urlsafe(48)
        ask = {
            "response_type": "code",
            "client_id": app["client_id"],
            "redirect_uri": BACK,
            "state": "st",
            "code_challenge": base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("="),
            "code_challenge_method": "S256",
            "resource": f"{BASE}/mcp",
        }
        r = await web.get("/authorize", params=ask)
        ticket = parse_qs(urlsplit(r.headers["location"]).query)["connect"][0]
        shown = await web.get(r.headers["location"])
        if "Work email" in shown.text:
            shown = await web.get(await self.enter(web, email, connect=ticket))
        assert "Connect Claude" in shown.text and "claude.ai" in shown.text
        r = await web.post(
            "/sign-in", data={"do": "allow", "connect": ticket, "client": client, "stamp": mark(shown)}
        )
        if r.status_code != 303:
            return r
        back = parse_qs(urlsplit(r.headers["location"]).query)
        assert r.headers["location"].startswith(BACK) and back["state"] == ["st"]
        token = {
            "grant_type": "authorization_code",
            "code": back["code"][0],
            "redirect_uri": BACK,
            "client_id": app["client_id"],
            "code_verifier": verifier,
        }
        r = await web.post("/token", data=token)
        assert r.status_code == 200, r.text
        return {**r.json(), "client_id": app["client_id"]}

    async def tool(self, token, name, args):
        http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app), headers={"authorization": f"Bearer {token}"}
        )
        async with http, Client(streamable_http_client(f"{BASE}/mcp", http_client=http)) as mcp:
            r = await mcp.call_tool(name, args)
            return r.structured_content or r.content[0].text

    async def raw(self, token):
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        headers = {"accept": "application/json, text/event-stream"}
        if token:
            headers["authorization"] = f"Bearer {token}"
        async with self.browser() as web:
            return await web.post("/mcp", json=body, headers=headers)


def seen(r):
    return re.search(r'name="seen" value="([^"]*)"', r.text)[1]


def mark(r):
    return re.search(r'name="stamp" value="([^"]+)"', r.text)[1]


@pytest.fixture
async def world(store, clock):
    t = await store.book.shelve(template_input(), "operator:test")
    w = World(store, clock)
    [volt] = await store.distribution.issue(
        t.template_id,
        [to("buyer", "alpha")],
        "op",
        offer=Offer(lines=[{"line_item_id": "disp", "rate": 18.0}]),
    )
    w.volt = volt.proposal_id
    ready, done = asyncio.Event(), asyncio.Event()

    async def serve():  # one task opens and closes it, as the app's own lifespan does
        async with w.app.state.mcp.session_manager.run():
            ready.set()
            await done.wait()

    task = asyncio.create_task(serve())
    await ready.wait()
    yield w
    done.set()
    await task


# --- the whole path -------------------------------------------------------------------


async def test_sam_looks_and_lee_approves(world):
    async with world.browser() as sam, world.browser() as lee:
        tokens = await world.connect(sam)
        found = await world.tool(tokens["access_token"], "find_proposals", {})
        assert [p["proposal_id"] for p in found["proposals"]] == [world.volt]
        assert found["proposals"][0]["line_items"][0]["pricing"][0]["agreed_rate"] == 18

        asked = await world.tool(
            tokens["access_token"], "accept", {**DEAL, "proposal_id": world.volt, "version": 1}
        )
        assert asked["state"] == "needs_approval" and not world.store.book.bookings()
        again = await world.tool(
            tokens["access_token"], "accept", {**DEAL, "proposal_id": world.volt, "version": 1}
        )
        assert again["approve_at"] == asked["approve_at"]
        path = asked["approve_at"].removeprefix(BASE)

        r = await sam.get(path)
        assert "50,000.00 USD" in r.text and "Approve this deal?" in r.text
        assert 'value="yes"' not in r.text, "the agency has not named Sam"
        r = await sam.post(path, data={"do": "yes", "stamp": mark(await sam.get("/sign-in"))})
        assert r.status_code == 403 and not world.store.book.bookings()

        r = await lee.get(path)  # the link alone is not enough
        assert r.status_code == 303 and r.headers["location"].startswith("/sign-in?approve=")
        r = await lee.get(await world.enter(lee, LEE, approve=path.split("/")[-1]))
        for shown in ("volt.example", "agency-alpha.example", "2026-12-01 to 2026-12-20", "18.00 CPM"):
            assert shown in r.text, shown
        assert (await lee.post(path, data={"do": "yes", "stamp": "x"})).status_code == 403
        done = await lee.post(path, data={"do": "yes", "stamp": mark(r)})
        assert done.status_code == 200 and "Approved" in done.text, done.text

        [booking] = world.store.book.bookings()
        assert booking.total == 50_000
        [e] = [e for e in world.store.book.events(world.volt) if e.kind == "passport.accepted"]
        assert e.data["approved_by"] == LEE and e.data["record_digest"] == booking.record_digest
        assert world.mail[-1][0] == LEE and booking.booking_id in world.mail[-1][2]
        got = await world.tool(
            tokens["access_token"], "accept", {**DEAL, "proposal_id": world.volt, "version": 1}
        )
        assert got["booking_id"] == booking.booking_id, "asking again gives the order, not a new page"

        from proposal_store.passport import still_matches

        kept = world.store.book.signed(booking.booking_id)
        assert still_matches(kept) and not still_matches({**kept, "proof": kept["proof"][:-4] + "AAAA"})


async def test_nothing_private_reaches_the_assistant_or_the_page(world):
    async with world.browser() as web:
        tokens = await world.connect(web)
        proof = world.store.storage.list("signin_links")[0]["proof"]
        r = await world.tool(tokens["access_token"], "get_proposal", {"proposal_id": world.volt})
        assert proof not in str(r) and proof not in str(tokens)
        raw = str(world.store.storage.list("signin_tokens")) + str(
            world.store.storage.list("signin_sessions")
        )
        assert tokens["access_token"] not in raw and web.cookies["ps_signin"] not in raw


# --- the code -------------------------------------------------------------------------


async def test_a_code_works_once_in_one_browser_for_ten_minutes(world):
    async with world.browser() as web, world.browser() as other:
        await web.post("/sign-in", data={"do": "email", "email": SAM})
        code = world.code()
        r = await other.post("/sign-in", data={"do": "code", "code": code})
        assert r.status_code == 400 and "ps_signin" not in other.cookies
        for _ in range(5):
            wrong = f"{(int(code) + 1) % 1_000_000:06d}"
            assert (await web.post("/sign-in", data={"do": "code", "code": wrong})).status_code == 400
        assert (await web.post("/sign-in", data={"do": "code", "code": code})).status_code == 400, (
            "five tries"
        )

        await web.post("/sign-in", data={"do": "email", "email": SAM})
        code = world.code()
        world.later(minutes=11)
        assert (await web.post("/sign-in", data={"do": "code", "code": code})).status_code == 400

        await web.post("/sign-in", data={"do": "email", "email": SAM})
        code, held = world.code(), web.cookies["ps_code"]
        assert (await web.post("/sign-in", data={"do": "code", "code": code})).status_code == 303
        other.cookies.set("ps_code", held, domain="store.example")
        assert (await other.post("/sign-in", data={"do": "code", "code": code})).status_code == 400


async def test_codes_are_limited_and_say_nothing_about_who_is_known(world):
    async with world.browser() as web:
        known = await web.post("/sign-in", data={"do": "email", "email": SAM})
        stranger = await web.post("/sign-in", data={"do": "email", "email": "x@nobody.example"})
        clean = [re.sub(r'nonce[-=]"?[\w-]+"?', "", r.text) for r in (known, stranger)]
        assert clean[0].replace(SAM, "E") == clean[1].replace("x@nobody.example", "E")
        assert world.registry.asked == [], "the registry hears nothing until the code is entered"
        for _ in range(4):
            await web.post("/sign-in", data={"do": "email", "email": SAM})
        sent = len(world.mail)
        r = await web.post("/sign-in", data={"do": "email", "email": SAM})
        assert r.status_code == 400 and len(world.mail) == sent
        for bad in ("sam", "a@b", "sam@x.example\nBcc: y@z.example", "a b@x.example", "<sam@x.example>"):
            assert (await web.post("/sign-in", data={"do": "email", "email": bad})).status_code == 400
        assert len(world.mail) == sent


# --- who the registry says it is ---------------------------------------------------------


@pytest.mark.parametrize(
    ("email", "client", "says"),
    [
        ("x@nobody.example", "volt.example", "have a Buyer Passport yet"),
        (SAM, "nike.example", "set up to buy for nike.example"),
        (SAM, "not a site", "client&#x27;s website"),
    ],
)
async def test_a_connection_the_registry_does_not_support(world, email, client, says):
    async with world.browser() as web:
        r = await world.connect(web, email, client)
        assert says in r.text and not world.store.storage.list("signin_links")


async def test_a_new_company_waits_for_the_seller(world):
    world.registry.buyers["new.example"] = {"clients": {"volt.example": "client_confirmed"}}
    async with world.browser() as web:
        r = await world.connect(web, "a@new.example")
        assert "asked for access" in r.text
        assert [b.status for b in world.store.identity.buyers() if b.domain == "new.example"] == ["pending"]


async def test_an_unconfirmed_client_shows_list_prices_and_no_deal(world):
    world.registry.buyers["agency-alpha.example"]["clients"]["volt.example"] = "agency_declared"
    async with world.browser() as web:
        token = (await world.connect(web))["access_token"]
        r = await world.tool(token, "get_proposal", {"proposal_id": world.volt})
        assert r["line_items"][0]["pricing"][0]["gross_rate"] == 20 and "18.0" not in str(r)
        assert "not confirmed" in await world.tool(
            token, "accept", {**DEAL, "proposal_id": world.volt, "version": 1}
        )
        assert not world.store.storage.list("signin_questions")


# --- tokens, renewal and ending -------------------------------------------------------------


async def test_no_token_points_to_the_sign_in(world):
    for token in (None, "pss_wrong"):
        r = await world.raw(token)
        assert r.status_code == 401
        assert f"{BASE}/.well-known/oauth-protected-resource/mcp" in r.headers["www-authenticate"]
    async with world.browser() as web:
        about = (await web.get("/.well-known/oauth-protected-resource/mcp")).json()
        assert about["resource"] == f"{BASE}/mcp"
        token = (await world.connect(web))["access_token"]
        r = await web.get("/op/v1/proposals", headers={"authorization": f"Bearer {token}"})
        assert r.status_code == 401, "the token is for the assistant's door only"


async def test_tokens_last_an_hour_and_the_sign_in_thirty_days(world):
    async with world.browser() as web:
        t = await world.connect(web)
        renew = lambda tok: web.post(  # noqa: E731
            "/token", data={"grant_type": "refresh_token", "refresh_token": tok, "client_id": t["client_id"]}
        )
        world.later(minutes=61)
        assert (await world.raw(t["access_token"])).status_code == 401
        new = (await renew(t["refresh_token"])).json()
        assert (await world.raw(new["access_token"])).status_code == 200
        assert (await renew(t["refresh_token"])).status_code == 400, "used once"
        world.later(days=30)
        assert (await renew(new["refresh_token"])).status_code == 400


async def test_the_proof_is_renewed_halfway_and_a_refusal_ends_it(world):
    async with world.browser() as web:
        await world.connect(web)
        link = world.store.storage.list("signin_links")[0]["link_id"]
        token = lambda: world.store.signin.issue(link, "app")[0]  # noqa: E731
        assert len(world.registry.asked) == 1
        world.later(hours=11)
        await world.raw(token())
        assert len(world.registry.asked) == 1
        world.later(hours=2)
        assert (await world.raw(token())).status_code == 200 and len(world.registry.asked) == 2

        world.registry.down = True  # goes on until the proof it holds runs out
        world.later(hours=13)
        assert (await world.raw(token())).status_code == 200
        world.later(hours=12)
        assert (await world.raw(token())).status_code == 503

        world.registry.down = False
        world.later(minutes=2)
        assert (await world.raw(token())).status_code == 200
        world.registry.buyers["agency-alpha.example"]["refused"] = [SAM]
        world.registry.cancelled = [jti(world.store.storage.list("signin_links")[0]["proof"])]
        world.later(minutes=61)
        last = token()
        assert (await world.raw(last)).status_code == 403
        assert (await world.raw(last)).status_code == 401 and not world.store.storage.list("signin_links")


def jti(token):
    import json

    body = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))["jti"]


async def test_a_client_that_ends_the_link_takes_its_prices_away(world):
    async with world.browser() as web:
        await world.connect(web)
        link = world.store.storage.list("signin_links")[0]
        clients = world.registry.buyers["agency-alpha.example"]["clients"]
        del clients["volt.example"]
        world.registry.cancelled = [jti(link["proof"])]
        world.later(minutes=61)
        token = world.store.signin.issue(link["link_id"], "app")[0]
        r = await world.tool(token, "find_proposals", {})
        assert "18.0" not in str(r)


async def test_the_page_switches_client_disconnects_and_signs_out(world):
    async with world.browser() as web:
        t = await world.connect(web)
        link = world.store.storage.list("signin_links")[0]["link_id"]
        home = await web.get("/sign-in")
        assert "Claude (claude.ai)" in home.text
        ask = {"link": link, "stamp": mark(home)}
        r = await web.post("/sign-in", data={**ask, "do": "switch", "client": "https://www.hope.example/"})
        assert "Saved" in r.text and world.store.storage.list("signin_links")[0]["client"] == "hope.example"
        r = await web.post("/sign-in", data={**ask, "do": "switch", "client": "nike.example"})
        assert world.store.storage.list("signin_links")[0]["client"] == "hope.example"
        assert (await web.post("/sign-in", data={**ask, "stamp": "", "do": "end"})).status_code == 400
        await web.post("/sign-in", data={**ask, "do": "end"})
        assert (await world.raw(t["access_token"])).status_code == 401
        await web.post("/sign-in", data={"stamp": ask["stamp"], "do": "out"})
        assert "Work email" in (await web.get("/sign-in")).text


# --- approving ------------------------------------------------------------------------------


async def question(world, web):
    token = (await world.connect(web))["access_token"]
    asked = await world.tool(token, "accept", {**DEAL, "proposal_id": world.volt, "version": 1})
    return token, asked["approve_at"].removeprefix(BASE)


async def test_an_old_sign_in_another_company_and_a_changed_deal_cannot_approve(world):
    world.registry.buyers["agency-alpha.example"]["approvers"] = [SAM]
    world.registry.buyers["beta.example"] = {
        "clients": {"volt.example": "client_confirmed"},
        "approvers": ["z@beta.example"],
    }
    async with world.browser() as sam, world.browser() as rival:
        _, path = await question(world, sam)
        r = await rival.get(await world.enter(rival, "z@beta.example", approve=path.split("/")[-1]))
        assert r.status_code == 404 and "50,000" not in r.text
        page = await sam.get(path)
        body = {"do": "yes", "stamp": mark(page)}
        world.registry.down = True
        world.later(minutes=6)
        assert (await sam.post(path, data=body)).status_code == 503
        world.registry.down = False
        world.later(minutes=2)
        p = world.store.book.proposal(world.volt)
        world.store.book.save(p.model_copy(update={"version": p.version + 1}))
        assert (await sam.post(path, data=body)).status_code == 409
        world.store.book.save(p)
        world.later(hours=23, minutes=55)
        assert (await sam.post(path, data=body)).status_code == 303, "the code is over a day old"
        assert not world.store.book.bookings()


async def test_saying_no_books_nothing(world):
    world.registry.buyers["agency-alpha.example"]["approvers"] = [SAM]
    async with world.browser() as web:
        _, path = await question(world, web)
        body = {"stamp": mark(await web.get(path))}
        assert "Nothing was booked" in (await web.post(path, data={**body, "do": "no"})).text
        assert (await web.post(path, data={**body, "do": "yes"})).status_code == 409
        assert not world.store.book.bookings()


async def test_a_change_and_a_cancellation_need_a_person_too(world):
    world.registry.buyers["agency-alpha.example"]["approvers"] = [SAM]
    async with world.browser() as web:
        token, path = await question(world, web)
        await web.post(path, data={"do": "yes", "stamp": mark(await web.get(path))})
        before = world.store.book.bookings()[0]
        args = {"proposal_id": world.volt, "flight_end": "2026-12-22"}
        asked = await world.tool(token, "change_order", args)
        assert asked["state"] == "needs_approval" and world.store.book.bookings()[0].changes == []
        path = asked["approve_at"].removeprefix(BASE)
        r = await web.get(path)
        assert "2026-12-01 to 2026-12-20 → 2026-12-01 to 2026-12-22" in r.text
        assert (
            await web.post(path, data={"do": "yes", "stamp": mark(r), "seen": seen(r)})
        ).status_code == 200
        after = world.store.book.bookings()[0]
        assert before.changes == [] and len(after.changes) == 1
        assert [
            e.data["approved_by"] for e in world.store.book.events(world.volt) if e.kind == "passport.changed"
        ] == [SAM]
        asked = await world.tool(token, "change_order", {"proposal_id": world.volt, "cancel": True})
        r = await web.get(asked["approve_at"].removeprefix(BASE))
        assert "Cancel this order?" in r.text and "Cancellation fee" in r.text


async def test_a_signed_in_person_answers_the_sellers_change_on_a_page(world):
    from proposal_store.models import ChangeRequest

    world.registry.buyers["agency-alpha.example"]["approvers"] = [SAM]
    async with world.browser() as web:
        token, path = await question(world, web)
        await web.post(path, data={"do": "yes", "stamp": mark(await web.get(path))})
        b = world.store.book.bookings()[0]
        b = await world.store.changes.make(b.booking_id, "operator:x", ChangeRequest(flight_end="2026-12-24"))
        args = {"proposal_id": world.volt, "change_id": b.changes[-1].change_id, "approve": True}
        asked = await world.tool(token, "answer_change", args)
        assert world.store.book.bookings()[0].changes[-1].state == "waiting"
        path = asked["approve_at"].removeprefix(BASE)
        r = await web.post(path, data={"do": "yes", "stamp": mark(await web.get(path))})
        assert r.status_code == 200 and world.store.book.bookings()[0].changes[-1].state == "applied"


# --- proofs, settings and being off ------------------------------------------------------------


async def test_a_sign_in_proof_is_never_taken_from_a_request_or_another_seller(world):
    check, r = world.store.passports, world.registry
    mine = r.sign_in_proof("agency-alpha.example", "harborstreet.example", "client_confirmed", "volt.example")
    assert (await check.check_sign_in(mine, "harborstreet.example")).person is not None
    with pytest.raises(PassportRefused):
        await check.check_sign_in(mine, "other.example")
    agent = Agent(world.clock, "agency-alpha.example")
    for proof in (
        mine,
        r.proof(
            agent,
            "client_confirmed",
            "volt.example",
            aud="harborstreet.example",
            person={"may_approve": True},
        ),
    ):
        with pytest.raises(PassportRefused):
            await check.check("GET", "/x", list(agent.sign(proof, "GET", f"{BASE}/x").items()), b"")
    with pytest.raises(PassportRefused):
        await check.check_sign_in(r.proof(agent, "client_confirmed", "volt.example"), "harborstreet.example")


@pytest.mark.parametrize(
    ("level", "how", "access", "gets"),
    [
        ("agency_declared", None, {}, "list"),
        ("agency_declared", None, {"declared": "none"}, "none"),
        ("client_confirmed", "email", {}, "client"),
        ("client_confirmed", "email", {"email": "list"}, "list"),
        ("client_confirmed", "domain", {"email": "list"}, "client"),
        ("own_brand", None, {"email": "none", "domain": "none"}, "client"),
    ],
)
async def test_the_publisher_chooses_what_each_level_unlocks(world, level, how, access, gets):
    world.store.passports.set_access(Access(**access))
    client = "agency-alpha.example" if level == "own_brand" else "volt.example"
    token = world.registry.sign_in_proof(
        "agency-alpha.example", "harborstreet.example", f"{level}:{how or ''}", client
    )
    p: Passport = await world.store.passports.check_sign_in(token, "harborstreet.example")
    assert (p.unlocks, p.trusted) == (gets, gets == "client")


async def test_a_publisher_that_wants_a_proven_domain_deals_only_on_one(world):
    world.store.passports.set_access(Access(email="list"))
    async with world.browser() as web:
        token = (await world.connect(web))["access_token"]
        assert "18.0" not in str(await world.tool(token, "get_proposal", {"proposal_id": world.volt}))
        assert "prove its domain" in await world.tool(
            token, "accept", {**DEAL, "proposal_id": world.volt, "version": 1}
        )


async def test_off_by_default_and_refuses_half_a_setup(store):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(store)), base_url=BASE) as web:
        for path in ("/sign-in", "/approve/x", "/authorize", "/.well-known/oauth-authorization-server"):
            assert (await web.get(path)).status_code == 404
        r = await web.post("/mcp", json={})
        assert r.status_code == 401 and "www-authenticate" not in r.headers
    from proposal_store import ProposalStore

    with pytest.raises(ValueError, match="passport_issuer"):
        ProposalStore.create(Settings(db_path=":memory:", passport_sign_in=True))


async def test_an_assistant_cannot_register_an_unsafe_address(world):
    async with world.browser() as web:
        for uri in ("http://evil.example/cb", "javascript:alert(1)", "custom://x"):
            r = await web.post("/register", json={"client_name": "x", "redirect_uris": [uri]})
            assert r.status_code == 400, uri


async def test_the_publishers_settings_page(world):
    key = world.store.identity.mint_key("operator", "t")
    async with world.browser() as web:
        web.headers["authorization"] = f"Bearer {key}"
        s = (await web.get("/admin/v1/passport")).json()
        assert s["sign_in"]["on"] and s["sign_in"]["missing"] is None and "seed" not in str(s)
        assert thumbprint(s["sign_in"]["public_key"]) in world.registry.sellers
        r = await web.put("/admin/v1/passport", json={"email": "list"})
        assert r.json()["access"]["email"] == "list" and world.store.passports.access().email == "list"
        assert (await web.put("/admin/v1/passport", json={"email": "all"})).status_code == 422


async def test_an_agents_order_waits_for_a_fresh_list_unless_the_publisher_says_otherwise(world):
    import json

    agent = Agent(world.clock, "agency-alpha.example")
    proof = world.registry.proof(agent, "client_confirmed", "volt.example")

    async def accept(web):
        path, body = (
            f"/op/v1/proposals/{world.volt}/accept",
            json.dumps({**DEAL, "version": 1, "idempotency_key": "agent-1x"}),
        )
        signed = agent.sign(proof, "POST", BASE + path, body.encode())
        return await web.post(path, content=body, headers={**signed, "content-type": "application/json"})

    async with world.browser() as web:
        path = "/op/v1/proposals"
        assert (await web.get(path, headers=agent.sign(proof, "GET", BASE + path))).status_code == 200
        world.registry.down = True
        world.later(minutes=6)
        r = await accept(web)
        assert r.status_code == 503 and not world.store.book.bookings()
        world.store.passports.set_access(Access(book_when_registry_down=True))
        assert (await accept(web)).status_code == 201


async def test_mail_is_never_sent_in_the_clear(monkeypatch):
    from proposal_store import mail

    said = []

    class Server:
        def __init__(self, *a, **kw):
            said.append(a)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def __getattr__(self, name):
            return lambda *a, **kw: said.append(name)

    monkeypatch.setattr(mail.smtplib, "SMTP", Server)
    settings = Settings(smtp_host="mail.example", smtp_user="u", smtp_password="p", mail_from="a@b.example")
    await mail.smtp(settings)("sam@x.example", "Hi", "text")
    assert said == [("mail.example", 587), "starttls", "login", "send_message"]
    assert mail.smtp(Settings()) is None


async def test_nobody_is_asked_to_approve_a_deal_that_cannot_be_made(world):
    async with world.browser() as web:
        token = (await world.connect(web))["access_token"]
        said = await world.tool(
            token, "accept", {"proposal_id": world.volt, **DEAL, "version": 1, "amount": 999_999}
        )
        assert said.startswith("The store answered 4"), said
        said = await world.tool(token, "accept", {"proposal_id": world.volt, **DEAL, "version": 7})
        assert "version 1" in said and not world.store.storage.list("signin_questions")


async def test_the_key_signs_the_registrys_code_and_nothing_else(world):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    people = world.store.signin
    code = f"buyer-passport-seller:{world.registry.issuer}:{people.seller}:{'n' * 32}"
    headers = {"authorization": f"Bearer {world.store.identity.mint_key('operator', 't')}"}
    async with world.browser() as web:
        r = await web.post("/admin/v1/passport/signature", json={"challenge": code}, headers=headers)
        x, signature = people.key().public_key().public_bytes_raw(), r.json()["signature"]
        Ed25519PublicKey.from_public_bytes(x).verify(
            base64.urlsafe_b64decode(signature + "=="), code.encode()
        )
        for bad in ("hello", code.replace(people.seller, "other.example"), code + "\nmore", code[:-20]):
            r = await web.post("/admin/v1/passport/signature", json={"challenge": bad}, headers=headers)
            assert r.status_code == 422, bad
        assert (await web.post("/admin/v1/passport/signature", json={"challenge": code})).status_code == 401


async def test_an_ended_client_link_stops_the_assistant_within_minutes(world):
    async with world.browser() as web:
        token = (await world.connect(web))["access_token"]
        assert (await world.tool(token, "accept", {**DEAL, "proposal_id": world.volt, "version": 1}))[
            "approve_at"
        ]
        held = world.store.storage.list("signin_links")
        world.registry.cancelled += [jti_of(row["proof"]) for row in held]
        world.later(minutes=6)
        said = await world.tool(token, "accept", {**DEAL, "proposal_id": world.volt, "version": 1})
        assert "cancelled" in said and len(world.store.storage.list("signin_questions")) == 1


def jti_of(proof):
    import json

    part = proof.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["jti"]


# --- found in the security check of January 1, 2027 ------------------------------------------


@pytest.mark.parametrize(
    "email",
    [
        "=?utf-8?q?eve=40evil.example=2c?=.x@agency-alpha.example",
        "eve%evil.example@agency-alpha.example",
        "evil.example!eve@agency-alpha.example",
        ".eve@agency-alpha.example",
        "eve..x@agency-alpha.example",
        "eve@evil.example@agency-alpha.example",
        "e" * 65 + "@agency-alpha.example",
    ],
)
async def test_an_address_that_could_reach_someone_else_is_refused(world, email):
    async with world.browser() as web:
        assert (await web.post("/sign-in", data={"do": "email", "email": email})).status_code == 400
    assert world.mail == []


@pytest.mark.parametrize("email", ["sam.o'neil@x.example", "sam_b+deals@x.example", "r-d1@x.example"])
async def test_ordinary_work_addresses_are_taken(world, email):
    async with world.browser() as web:
        assert (await web.post("/sign-in", data={"do": "email", "email": email})).status_code == 200
    assert world.mail[-1][0] == email


async def test_mail_goes_only_to_the_address_given_whatever_the_header_says(monkeypatch):
    import smtplib

    from proposal_store import mail

    went = []
    monkeypatch.setattr(smtplib.SMTP, "__init__", lambda self, *a, **k: None)
    monkeypatch.setattr(smtplib.SMTP, "__exit__", lambda self, *a: None)
    monkeypatch.setattr(smtplib.SMTP, "ehlo_or_helo_if_needed", lambda self: None)
    monkeypatch.setattr(smtplib.SMTP, "has_extn", lambda self, name: False)
    monkeypatch.setattr(smtplib.SMTP, "sendmail", lambda self, by, to, *a, **k: went.append(to))
    send = mail.smtp(Settings(smtp_host="localhost", mail_from="a@b.example"))
    odd = "=?utf-8?q?eve=40evil.example=2c?=.x@agency-alpha.example"
    await send(odd, "s", "t")
    assert went == [[odd]]


async def test_code_limits_cannot_be_dodged_or_used_to_lock_someone_out(world):
    def at(ip):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=world.app, client=(ip, 1)), base_url=BASE)

    async def ask(web, email):
        return (await web.post("/sign-in", data={"do": "email", "email": email})).status_code

    async with at("9.9.9.9") as stranger, at("8.8.8.8") as lee:
        name, domain = LEE.split("@")
        assert [await ask(stranger, f"{name}+{i}@{domain}") for i in range(6)] == [200] * 5 + [400]
        assert await ask(lee, LEE) == 200, "a stranger's requests don't use up the person's own"
    for i in range(4):
        async with at(f"7.7.7.{i}") as web:
            [await ask(web, LEE) for _ in range(5)]
    assert len(world.mail) == 15, "and there is a limit in all"


async def test_a_switched_client_is_not_put_back_by_a_renewal_under_way(world):
    people = world.store.signin
    async with world.browser() as web:
        await world.connect(web)
        link = world.store.storage.list("signin_links")[0]["link_id"]
        world.later(hours=13)
        token = people.issue(link, "app")[0]
        inside, go, real = asyncio.Event(), asyncio.Event(), people.passports.ask_sign_in

        async def slow(key, email, client):
            out = await real(key, email, client)
            if client:
                inside.set()
                await go.wait()
            return out

        people.passports.ask_sign_in = slow
        call = asyncio.create_task(people.caller(token))
        await inside.wait()
        await people.switch(SAM, link, None)
        go.set()
        who = await call
        assert who.passport.client is None, "the call under way sees the switch too"
        assert world.store.storage.list("signin_links")[0]["client"] is None


async def test_a_refresh_token_used_again_later_ends_the_connection(world):
    async with world.browser() as web:
        t = await world.connect(web)

        async def renew(tok):
            form = {"grant_type": "refresh_token", "refresh_token": tok, "client_id": t["client_id"]}
            return await web.post("/token", data=form)

        thief = (await renew(t["refresh_token"])).json()
        assert (await renew(t["refresh_token"])).status_code == 400
        assert (await world.raw(thief["access_token"])).status_code == 200, "two at once is no theft"
        world.later(minutes=1)
        assert (await renew(t["refresh_token"])).status_code == 400
        assert (await world.raw(thief["access_token"])).status_code == 401
        assert (await renew(thief["refresh_token"])).status_code == 400


async def test_a_cancellation_is_approved_only_at_the_fee_that_was_shown(world, monkeypatch):
    from proposal_store.core import cancelling
    from proposal_store.models import CancellationOption

    fees = [{"before_reference": "P14D", "calculation": "none"}, {"calculation": "cancelled", "share": 0.5}]
    option = {"id": "c", "notice_duration": "P0D", "max_share": 1, "fees": fees}
    monkeypatch.setattr(cancelling, "_options", lambda *a: [CancellationOption.model_validate(option)])
    world.registry.buyers["agency-alpha.example"]["approvers"] = [SAM]
    async with world.browser() as web:
        _, path = await question(world, web)
        await web.post(path, data={"do": "yes", "stamp": mark(await web.get(path))})
        world.clock.set("2026-11-17T23:30:00+00:00")
        await world.enter(web, SAM)
        token = (await world.connect(web))["access_token"]
        asked = await world.tool(token, "change_order", {"proposal_id": world.volt, "cancel": True})
        path = asked["approve_at"].removeprefix(BASE)
        free = await web.get(path)
        assert "<dt>Cancellation fee</dt><dd>0.00" in free.text
        world.clock.set("2026-11-18T00:30:00+00:00")
        for mine in (seen(free), ""):
            r = await web.post(path, data={"do": "yes", "stamp": mark(free), "seen": mine})
            assert r.status_code == 409 and "Open it again" in r.text
        assert world.store.book.bookings()[0].changes == []
        now = await web.get(path)
        assert "<dt>Cancellation fee</dt><dd>25,000.00" in now.text
        assert (
            await web.post(path, data={"do": "yes", "stamp": mark(now), "seen": seen(now)})
        ).status_code == 200
        assert world.store.book.bookings()[0].changes[-1].cancellation.fee == 25_000


async def test_apps_cannot_fill_the_store_or_use_it_to_send_people_elsewhere(world):
    app = {
        "client_name": "x",
        "redirect_uris": ["https://evil.example/"],
        "token_endpoint_auth_method": "none",
    }
    async with world.browser() as web:
        assert (await web.post("/register", json={**app, "client_name": "A" * 9000})).status_code == 400
        id = (await web.post("/register", json=app)).json()["client_id"]
        ask = {"client_id": id, "redirect_uri": "https://evil.example/", "response_type": "code"}
        good = {**ask, "code_challenge": "x" * 43, "code_challenge_method": "S256", "state": "s"}
        for bad in (ask, {**good, "state": "S" * 9000}, {**good, "resource": "https://other.example/mcp"}):
            r = await web.get("/authorize", params=bad)
            assert r.status_code == 400 and "location" not in r.headers, bad
            assert "This app can&#x27;t connect" in r.text
        assert not world.store.storage.list("signin_tickets")
        assert (await web.get("/authorize", params=good)).status_code == 302
        codes = [(await web.post("/register", json=app)).status_code for _ in range(60)]
        assert codes[0] == 201 and codes[-1] == 429


async def test_the_approval_page_shows_the_category_the_assistant_gave(world):
    world.registry.buyers["agency-alpha.example"]["approvers"] = [SAM]
    async with world.browser() as web:
        token = (await world.connect(web))["access_token"]
        args = {"proposal_id": world.volt, **DEAL, "version": 1, "category": "automotive"}
        asked = await world.tool(token, "accept", args)
        page = (await web.get(asked["approve_at"].removeprefix(BASE))).text
        assert "<dt>Category</dt><dd>automotive" in page


async def test_the_seller_sees_whether_buyers_can_find_its_store(world):
    headers = {"authorization": f"Bearer {world.store.identity.mint_key('operator', 't')}"}
    async with world.browser() as web:

        async def listing():
            return await web.get("/admin/v1/passport/listing", headers=headers)

        assert (await web.get("/admin/v1/passport/listing")).status_code == 401
        world.registry.stores["rival.example"] = f"{BASE}/mcp"
        assert (await listing()).json()["state"] == "not_listed"
        world.registry.stores["harborstreet.example"] = "https://old.example/mcp"
        assert (await listing()).json() == {"state": "other_address", "address": "https://old.example/mcp"}
        world.registry.stores["harborstreet.example"] = f"{BASE}/mcp"
        assert (await listing()).json()["state"] == "listed"
        world.registry.down = True
        assert (await listing()).status_code == 503
