"""The local test sign-in, end to end: sign in, reach the store with a passport, approve a deal."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

import httpx
from conftest import Clock

from proposal_store import ProposalStore, Settings
from proposal_store.api import create_app
from proposal_store.passport import PassportChecker
from proposal_store.seed import load_demo
from proposal_store.storage import SqliteStorage
from proposal_store.testing.passport_signin import create_signin_app

SIGNIN, STORE = "http://localhost:8600", "http://localhost:8401"
BACK = "http://localhost:9999/callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")


@asynccontextmanager
async def running(tmp_path):
    clock, storage = Clock("2026-12-20T12:00:00+00:00"), SqliteStorage()
    checker = PassportChecker(storage, clock, SIGNIN, STORE)
    store = ProposalStore.create(Settings(), storage=storage, passports=checker, clock=clock)
    await load_demo(store)
    app = create_app(store)
    to_store = httpx.ASGITransport(app=app)
    signin = create_signin_app(SIGNIN, STORE, tmp_path / "keys" / "state.json", clock, to_store)
    checker.transport = httpx.ASGITransport(app=signin)
    async with (
        app.router.lifespan_context(app),
        signin.router.lifespan_context(signin),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=signin), base_url=SIGNIN) as web,
    ):
        yield web, store


async def sign_in(web, identity, answer="yes"):
    made = await web.post(
        "/register",
        json={"redirect_uris": [BACK], "client_name": "Claude", "token_endpoint_auth_method": "none"},
    )
    client = made.json()["client_id"]
    ask = {
        "response_type": "code",
        "client_id": client,
        "redirect_uri": BACK,
        "state": "s1",
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "resource": f"{SIGNIN}/mcp",
    }
    sent = await web.get("/authorize", params=ask)
    page = await web.get(sent.headers["location"])
    assert "Sign in with Buyer Passport" in page.text and "Claude" in page.text
    ticket = re.search(r"name=ticket value='([^']+)'", page.text)[1]
    back = await web.post("/sign-in", data={"ticket": ticket, "identity": identity, "answer": answer})
    query = parse_qs(urlsplit(back.headers["location"]).query)
    assert query["state"] == ["s1"]
    if answer != "yes":
        return query
    grant = {
        "grant_type": "authorization_code",
        "client_id": client,
        "code": query["code"][0],
        "redirect_uri": BACK,
        "code_verifier": VERIFIER,
        "resource": f"{SIGNIN}/mcp",
    }
    token = await web.post("/token", data=grant)
    assert token.status_code == 200, token.text
    assert (await web.post("/token", data=grant)).status_code == 400  # a code works once
    return {**token.json(), "client_id": client}


async def call(web, token, tool, **arguments):
    r = await web.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        headers={
            "authorization": f"Bearer {token['access_token']}",
            "accept": "application/json, text/event-stream",
            "mcp-protocol-version": "2025-06-18",
        },
    )
    assert r.status_code == 200, r.text
    return r.json()


async def test_asks_a_client_with_no_token_to_sign_in(tmp_path):
    async with running(tmp_path) as (web, _):
        r = await web.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 401
        where = re.search(r'resource_metadata="([^"]+)"', r.headers["www-authenticate"])[1]
        assert (await web.get(where)).json()["resource"] == f"{SIGNIN}/mcp"
        meta = (await web.get("/.well-known/oauth-authorization-server")).json()
        assert meta["registration_endpoint"] == f"{SIGNIN}/register"
        assert (await web.get("/keys", headers={"host": "evil.example"})).status_code == 400


async def test_cancelling_the_sign_in_gives_no_access(tmp_path):
    async with running(tmp_path) as (web, _):
        assert (await sign_in(web, "volt", answer="no"))["error"] == ["access_denied"]


async def test_each_company_gets_what_its_passport_allows(tmp_path):
    async with running(tmp_path) as (web, store):
        seen = {}
        for who in ("meridian-atlas", "alpha-volt", "volt"):
            answer = await call(web, await sign_in(web, who), "find_proposals")
            assert not answer["result"].get("isError"), answer
            seen[who] = json.dumps(answer)
            assert "proposal_id" in seen[who]
        assert seen["meridian-atlas"] != seen["volt"]

        # an agency its client has not confirmed cannot make deals: the store itself refuses
        alpha = await sign_in(web, "alpha-volt")
        pid = re.search(r"prop_[0-9a-f]+", seen["alpha-volt"])[0]
        deal = {
            "proposal_id": pid,
            "amount": 50_000,
            "flight_start": "2027-01-04",
            "flight_end": "2027-01-20",
            "version": 1,
        }
        assert (await call(web, alpha, "accept", **deal))["result"]["isError"]

        # a company this seller has never met has asked by connecting, and is not sent to sign in again
        stranger = await call(web, await sign_in(web, "newcomer"), "find_proposals")
        assert "has asked for access" in stranger["error"]["message"]
        assert [b.status for b in store.identity.buyers() if b.domain == "smallagency.example"] == ["pending"]


async def test_a_deal_waits_for_a_person(tmp_path):
    async with running(tmp_path) as (web, store):
        token = await sign_in(web, "meridian-atlas")
        proposal = next(
            p
            for p in store.book.proposals()
            if p.advertiser == "atlas-air" and p.status == "published" and p.name.startswith("Harbor Sports")
        )
        deal = {
            "proposal_id": proposal.proposal_id,
            "amount": 60_000,
            "flight_start": "2027-01-11",
            "flight_end": "2027-02-14",
            "version": proposal.version,
            "category": "travel",  # rival car makers are shut out of these games
        }

        def booked():
            return [b for b in store.book.bookings() if b.proposal_id == proposal.proposal_id]

        async def ask():
            text = json.dumps(await call(web, token, "accept", **deal))
            assert "Not booked yet" in text
            return re.search(r"/approve/[\w-]+", text)[0]

        link = await ask()
        page = (await web.get(link)).text
        for fact in ("Meridian Media Group", "Atlas Air", "60,000.00", "2027-01-11", proposal.proposal_id):
            assert fact in page
        assert not booked()

        assert "Not booked" in (await web.post(link, data={"answer": "no"})).text
        assert not booked() and (await web.post(link, data={"answer": "yes"})).status_code == 404

        done = await web.post(await ask(), data={"answer": "yes"})
        assert done.status_code == 200, done.text
        assert len(booked()) == 1, done.text
        log = [e for e in store.book.events(proposal.proposal_id) if e.kind == "passport.accepted"]
        assert len(log) == 1


async def test_picking_a_company_in_the_browser_signs_claude_code_in(tmp_path):
    async with running(tmp_path) as (web, _):
        saved = tmp_path / "keys" / "passport-header.json"
        assert saved.stat().st_mode & 0o077 == 0
        token = {"access_token": json.loads(saved.read_text())["Authorization"].removeprefix("Bearer ")}
        ask = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        headers = {"authorization": f"Bearer {token['access_token']}"}
        assert (await web.post("/mcp", json=ask, headers=headers)).status_code == 401  # nobody picked yet

        async def pick(identity, answer="yes"):
            ticket = re.search(r"name=ticket value='([^']+)'", (await web.get("/")).text)[1]
            return await web.post("/", data={"ticket": ticket, "identity": identity, "answer": answer})

        # another site cannot pick for you: it does not have the page's ticket
        forged = await web.post("/", data={"identity": "volt", "answer": "yes"})
        assert forged.status_code == 400
        assert "signed in as <b>Volt Motors</b>" in (await pick("volt")).text
        volt = json.dumps(await call(web, token, "find_proposals"))
        await pick("meridian-atlas")  # the same token now speaks for the other company
        assert volt != json.dumps(await call(web, token, "find_proposals"))
        await pick("", "no")
        assert (await web.post("/mcp", json=ask, headers=headers)).status_code == 401


async def test_a_restart_keeps_the_sign_in_and_hides_the_file(tmp_path):
    async with running(tmp_path) as (web, _):
        token = await sign_in(web, "volt")
    again = create_signin_app(SIGNIN, STORE, tmp_path / "keys" / "state.json")
    assert await again.state.signin.load_access_token(token["access_token"])
    assert (tmp_path / "keys" / "state.json").stat().st_mode & 0o077 == 0
