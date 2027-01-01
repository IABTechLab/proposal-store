"""Buyer Passport: the checks of § 6.2, and what each proof level may see and do."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import httpx2
import pytest
from conftest import ADVERTISER, Clock, buyer, template_input, to, unnamed
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from proposal_store.api import create_app
from proposal_store.models import Advertiser, Commitment, Counter, Offer
from proposal_store.passport import PassportChecker, PassportRefused, still_matches
from proposal_store.storage import SqliteStorage
from proposal_store.testing.passport import Agent, Key, Registry

BASE = "https://store.example"
EXAMPLE = json.loads((Path(__file__).parent / "fixtures" / "passport-signed-request.json").read_text())
DEAL = {"amount": 50_000, "line_item_ids": ["disp"]}
COMMIT = {
    **DEAL,
    "flight_start": "2026-12-01",
    "flight_end": "2026-12-20",
    "idempotency_key": "passport-1",
    "version": 1,
}


# --- the specification's own example ------------------------------------------------


@pytest.fixture
def example():
    clock = Clock(datetime.fromtimestamp(EXAMPLE["check_at"], UTC).isoformat())
    registry = Registry(clock)
    registry.keys += EXAMPLE["registry_keys"]["keys"]
    checker = PassportChecker(
        SqliteStorage(), clock, registry.issuer, "https://store.harborstreet.example", registry.transport
    )
    r = EXAMPLE["request"]
    return checker, dict(r["headers"]), r["body"].encode(), clock


async def send(checker, headers, body, method="POST", target="/op/v1/requests"):
    return await checker.check(method, target, list(headers.items()), body)


async def test_accepts_the_specs_signed_request(example):
    checker, headers, body, _ = example
    p = await send(checker, headers, body)
    assert (p.buyer.domain, p.client.domain, p.level) == (
        EXAMPLE["expected"]["buyer"],
        EXAMPLE["expected"]["client"],
        EXAMPLE["expected"]["level"],
    )
    with pytest.raises(PassportRefused) as again:
        await send(checker, headers, body)
    assert again.value.reason == "replayed"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"method": "PUT"}, "signature_invalid"),
        ({"target": "/op/v1/proposals"}, "signature_invalid"),
        ({"target": "/op/v1/requests?x=1"}, "signature_invalid"),
        ({"body": b'{"advertiser":"voltmotors.example","message":"other"}'}, "signature_invalid"),
    ],
)
async def test_the_specs_request_cannot_be_changed(example, change, reason):
    checker, headers, body, _ = example
    with pytest.raises(PassportRefused) as refused:
        await send(checker, headers, change.pop("body", body), **change)
    assert refused.value.reason == reason


# --- a store with two clients on one buyer -------------------------------------------


def at(rate):
    """Display at a rate of this buyer's own."""
    return Offer(lines=[{"line_item_id": "disp", "rate": rate}])


@pytest.fixture
async def env(store, clock):
    registry = Registry(clock)
    store.passports = PassportChecker(store.book.storage, clock, registry.issuer, BASE, registry.transport)
    alpha = store.identity.buyer("alpha")
    store.identity.save_buyer(
        alpha.model_copy(
            update={
                "advertisers": ["volt", "north"],
                "advertiser_parties": {
                    **alpha.advertiser_parties,
                    "north": Advertiser(domain="north.example", legal_name="North Bank"),
                },
            }
        )
    )
    t = await store.book.shelve(template_input(), "operator:test")
    north = to("buyer", "alpha").model_copy(update={"advertiser": "north"})
    [volt] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "op", offer=at(18.0))
    [other] = await store.distribution.issue(t.template_id, [north], "op", offer=at(17.0))
    return Env(store, registry, Agent(clock, "agency-alpha.example"), volt.proposal_id, other.proposal_id)


class Env:
    def __init__(self, store, registry, agent, volt, north):
        self.store, self.registry, self.agent = store, registry, agent
        self.volt, self.north = volt, north
        self.app = create_app(store)

    def proof(self, level="client_confirmed", client="volt.example", **claims):
        return self.registry.proof(self.agent, level, client, **claims)

    async def call(self, method, path, proof, body=None, headers=None, base=BASE, **change):
        raw = json.dumps(body).encode() if body is not None else b""
        signed = self.agent.sign(proof, method, BASE + path, raw, **change)
        more = {"content-type": "application/json"} if raw else {}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=base) as c:
            return await c.request(method, path, content=raw, headers={**signed, **more, **(headers or {})})


async def refusal(env, proof=None, **kw):
    r = await env.call("GET", "/op/v1/proposals", proof or env.proof(), **kw)
    assert r.headers["content-type"] == "application/problem+json", r.text
    assert r.json()["status"] == r.status_code
    return r.status_code, r.json()["reason"]


async def test_a_confirmed_buyer_sees_and_books_only_that_client(env):
    found = (await env.call("GET", "/op/v1/proposals", env.proof())).json()["proposals"]
    assert [p["proposal_id"] for p in found] == [env.volt]
    assert found[0]["line_items"][0]["pricing"][0]["agreed_rate"] == 18
    assert (await env.call("GET", f"/op/v1/proposals/{env.north}", env.proof())).status_code == 404
    quote = await env.call("POST", f"/op/v1/proposals/{env.volt}/quote", env.proof(), DEAL)
    assert quote.status_code == 200, quote.text
    booked = await env.call("POST", f"/op/v1/proposals/{env.volt}/accept", env.proof(), COMMIT)
    assert booked.status_code == 201, booked.text
    [e] = [e for e in env.store.book.events(env.volt) if e.kind == "passport.accepted"]
    assert e.data["client"] == "volt.example" and e.data["level"] == "client_confirmed"


async def test_a_buyer_not_yet_confirmed_sees_list_rates(env):
    proof = env.proof("agency_declared")
    for path in (f"/op/v1/proposals/{env.volt}", "/op/v1/proposals"):
        r = await env.call("GET", path, proof)
        assert "18.0" not in r.text and "16.0" not in r.text, "the client's rate and the floor stay hidden"
        body = r.json().get("proposals", [r.json()])[0]
        price = body["line_items"][0]["pricing"][0]
        assert price["gross_rate"] == 20 and "agreed_rate" not in price
        assert body["ext"]["buyer_passport"]["level"] == "agency_declared"


async def test_a_company_with_no_client_sees_products_without_prices(env, store):
    t = store.book.templates()[0]
    [open_offer] = await store.distribution.issue(t.template_id, [unnamed()], "op")
    proof = env.proof("company_verified", None)
    for path in (
        f"/op/v1/proposals/{open_offer.proposal_id}",
        "/op/v1/proposals",
        "/op/v1/proposals?view=full",
    ):
        r = await env.call("GET", path, proof)
        assert r.status_code == 200
        for word in ("rate", "pricing", "delta", "spend", "commitment", "sold_as"):
            assert f'"{word}' not in r.text.replace('"rates"', ""), (path, word)
        assert env.volt not in r.text and env.north not in r.text
    assert "Display" in r.text


ACTIONS = [
    ("quote", DEAL),
    ("quote", {**DEAL, "line_item_ids": []}),
    ("quote", {"amount": 50_000}),
    ("hold", DEAL),
    ("select", {"selections": {"disp": {"formats": []}}}),
    ("counter", {"asks": [{"line_item_id": "disp", "gross_rate": 17}]}),
    ("accept", COMMIT),
    ("accept", {**COMMIT, "line_item_ids": []}),
    ("decline", {}),
    ("supply", {"lines": {"disp": {"assets": []}}}),
]


@pytest.mark.parametrize(("action", "body"), ACTIONS)
async def test_only_a_confirmed_buyer_can_deal(env, action, body):
    r = await env.call("POST", f"/op/v1/proposals/{env.volt}/{action}", env.proof("agency_declared"), body)
    assert r.status_code == 403 and r.json()["details"]["reason"] == "client_not_confirmed", r.text


async def test_scope_limits_prices_and_deals_line_by_line(env):
    proof = env.proof(scope={"channels": ["display"], "countries": ["US"]})
    r = await env.call("GET", f"/op/v1/proposals/{env.volt}", proof)
    lines = {li["line_item_id"]: li for li in r.json()["line_items"]}
    assert lines["disp"]["pricing"][0]["agreed_rate"] == 18 and "pricing" not in lines["vid"]
    assert "40.0" not in r.text
    ask = {"amount": 50_000, "line_item_ids": ["disp", "vid"]}
    path = f"/op/v1/proposals/{env.volt}/quote"
    refused = await env.call("POST", path, proof, ask)
    assert refused.status_code == 403 and refused.json()["details"]["lines"] == ["vid"]
    assert (await env.call("POST", path, proof, DEAL)).status_code == 200
    for scope in ({"countries": ["GB"]}, {"brands": [{"name": "Volt Trucks"}]}):
        r = await env.call("POST", path, env.proof(scope=scope), DEAL)
        assert r.status_code == 403, scope


async def test_a_negotiated_rate_is_not_shown_before_confirmation(env, store):
    ask = Counter.model_validate({"asks": [{"line_item_id": "disp", "gross_rate": 17.5}]})
    await store.gateway.counter(store.book.proposal(env.volt), buyer(acting_for=ADVERTISER["alpha"]), ask)
    r = await env.call("GET", f"/op/v1/proposals/{env.volt}?version=1", env.proof("agency_declared"))
    assert "17.5" not in r.text and "18.0" not in r.text


# --- refusals ------------------------------------------------------------------------


async def test_proof_refusals(env, clock):
    other = Registry(clock)
    stranger = other.proof(env.agent, "own_brand", "volt.example")
    assert await refusal(env, stranger) == (401, "proof_invalid")
    assert await refusal(env, "nonsense") == (401, "proof_invalid")
    now = env.registry.now()
    for claims in (
        {"iss": "https://elsewhere.example"},
        {"sub": "beta.example"},
        {"client": None},
        {"confirmed_on": None},
        {"version": "2.0"},
        {"exp": now + 90_000},
        {"cnf": {"jwk": {**env.agent.key.jwk, "d": "secret"}}},
        {"scope": {"period": {"end": "2026-11-13T13:00:00Z"}}},
    ):
        assert await refusal(env, env.proof(**claims)) == (401, "proof_invalid"), claims
    assert await refusal(env, env.proof(iat=now - 4000, exp=now - 61)) == (401, "proof_expired")
    assert (await env.call("GET", "/op/v1/proposals", env.proof(iat=now - 4000, exp=now - 59))).is_success


async def test_signature_refusals(env):
    now = env.registry.now()
    assert await refusal(env, covers=["@method", "buyer-passport"]) == (401, "signature_invalid")
    assert await refusal(env, tag="other") == (401, "signature_invalid")
    assert await refusal(env, nonce="short") == (401, "signature_invalid")
    assert await refusal(env, keyid=Key().kid) == (401, "signature_invalid")
    assert await refusal(env, created=now - 400) == (401, "signature_expired")
    assert await refusal(env, expires=now + 301) == (401, "signature_expired")
    assert await refusal(env, nonce="n" * 22, headers={"signature": "sig1=:AAAA:"}) == (
        401,
        "signature_invalid",
    )


async def test_the_address_comes_from_settings_not_the_host_header(env):
    ok = await env.call("GET", "/op/v1/proposals", env.proof(), base="http://127.0.0.1:8400")
    assert ok.status_code == 200
    env.store.passports.url = "https://another-store.example"
    assert await refusal(env) == (401, "signature_invalid")


async def test_a_replay_is_refused_after_a_restart(env, clock):
    proof = env.proof()
    assert (await env.call("GET", "/op/v1/proposals", proof, nonce="n" * 22)).status_code == 200
    old = env.store.passports
    env.store.passports = PassportChecker(old.storage, clock, old.issuer, old.url, old.transport)
    assert await refusal(env, proof, nonce="n" * 22) == (401, "replayed")


async def test_a_message_for_another_client_is_refused(env):
    for body in ({"advertiser": "north.example"}, {"issued_to": {"buyer": {"domain": "beta.example"}}}):
        r = await env.call("POST", "/op/v1/requests", env.proof(), {"message": "CTV", **body})
        assert (r.status_code, r.json()["reason"]) == (403, "client_mismatch")
    r = await refusal(env, headers={"op-acting-for": "north"})
    assert r == (403, "client_mismatch")


async def test_a_bad_passport_is_not_rescued_by_an_api_key(env):
    key = env.store.identity.mint_key("route", "ssp")
    assert await refusal(env, "nonsense", headers={"authorization": f"Bearer {key}"}) == (
        401,
        "proof_invalid",
    )


async def test_a_new_company_asks_for_access_by_connecting(env, clock):
    env.agent, store = Agent(clock, "new.example"), env.store

    def new():
        return [b for b in store.identity.buyers() if b.domain == "new.example"]

    await env.call("GET", "/op/v1/proposals", env.proof(iss="https://other.example"))
    assert not new(), "a bad passport adds nobody"
    for _ in range(2):
        r = await env.call("GET", "/op/v1/proposals", env.proof())
        assert (r.status_code, r.json()["details"]["reason"]) == (403, "access_pending")
    [asked] = new()
    assert asked.status == "pending" and asked.advertisers == ["volt.example"]
    assert store.identity.passports(asked.buyer_id)[0]["level"] == "client_confirmed"

    key = {"authorization": f"Bearer {store.identity.mint_key('operator', 'test')}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url=BASE) as c:
        allowed = await c.post(f"/admin/v1/buyers/{asked.buyer_id}/approve", headers=key)
    assert allowed.status_code == 200 and "api_key" not in allowed.json()
    assert (await env.call("GET", "/op/v1/proposals", env.proof())).status_code == 200

    store.identity.save_buyer(new()[0].model_copy(update={"status": "suspended"}))
    assert (await env.call("GET", "/op/v1/proposals", env.proof())).status_code == 403
    assert [b.status for b in new()] == ["suspended"], "a blocked company can't ask again"


async def test_an_unconfirmed_client_is_not_put_on_record(env, clock):
    env.agent = Agent(clock, "new.example")
    await env.call("GET", "/op/v1/proposals", env.proof("agency_declared"))
    [asked] = [b for b in env.store.identity.buyers() if b.domain == "new.example"]
    assert asked.status == "pending" and asked.advertisers == []


async def test_a_passport_corrects_the_name_typed_in_the_form(env, clock):
    env.agent = Agent(clock, "new.example")
    typed = env.store.distribution.request_access("Someone Else", "new.example", "agency", [])
    await env.call("GET", "/op/v1/proposals", env.proof("company_verified", None))
    [asked] = [b for b in env.store.identity.buyers() if b.domain == "new.example"]
    assert asked.buyer_id == typed.buyer_id and asked.name != "Someone Else"


async def test_requests_are_kept_apart_by_client(env):
    await env.store.distribution.submit_request(buyer(), "sent before passports", {})
    await env.call("POST", "/op/v1/requests", env.proof(client="north.example"), {"message": "for north"})
    for level, client in (("client_confirmed", "volt.example"), ("company_verified", None)):
        r = await env.call("GET", "/op/v1/requests", env.proof(level, client))
        assert r.json()["requests"] == []
    r = await env.call("GET", "/op/v1/requests", env.proof(client="north.example"))
    assert len(r.json()["requests"]) == 1


# --- the registry's list and keys ------------------------------------------------------


async def test_a_cancelled_proof_stops_working(env, clock):
    proof = env.proof(jti="j" * 22)
    assert (await env.call("GET", "/op/v1/proposals", proof)).status_code == 200
    env.registry.cancelled = ["j" * 22]
    clock.set("2026-11-13T13:01:00+00:00")  # the copy is now over an hour old
    assert await refusal(env, proof) == (401, "proof_cancelled")


async def test_an_older_list_never_replaces_a_newer_one(env, clock):
    env.registry.cancelled = ["j" * 22]
    await env.call("GET", "/op/v1/proposals", env.proof())
    env.registry.cancelled, env.registry.list_at = [], env.registry.now() - 60
    clock.set("2026-11-13T13:05:00+00:00")
    assert await refusal(env, env.proof(jti="j" * 22)) == (401, "proof_cancelled")


async def test_goes_on_with_its_copy_when_the_registry_is_down(env, clock):
    env.registry.down = True
    assert await refusal(env) == (503, "registry_unavailable")
    env.registry.down = False
    clock.set("2026-11-13T12:05:00+00:00")
    assert (await env.call("GET", "/op/v1/proposals", env.proof())).status_code == 200
    env.registry.down = True
    clock.set("2026-11-13T15:00:00+00:00")
    assert (await env.call("GET", "/op/v1/proposals", env.proof())).status_code == 200


async def test_picks_up_a_new_registry_key_without_being_made_to_ask_too_often(env, clock):
    await env.call("GET", "/op/v1/proposals", env.proof())
    new = Key()
    env.registry.key = new
    env.registry.keys.append({**new.jwk, "kid": new.kid, "use": "sig"})
    clock.set("2026-11-13T12:02:00+00:00")
    assert (await env.call("GET", "/op/v1/proposals", env.proof())).status_code == 200
    reads = env.registry.reads
    for _ in range(5):
        assert (await refusal(env, Registry(clock).proof(env.agent, "own_brand", "volt.example")))[0] == 401
    assert env.registry.reads == reads


# --- off, discovery and MCP ----------------------------------------------------------------


async def test_off_by_default(store, clock):
    assert not store.passports.on and store.info()["passport"] is None
    app = create_app(store)
    proof = Registry(clock).proof(agent := Agent(clock, "agency-alpha.example"), "own_brand", "volt.example")
    headers = agent.sign(proof, "GET", f"{BASE}/op/v1/proposals")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=BASE) as c:
        assert (await c.get("/op/v1/proposals", headers=headers)).status_code == 401
        assert "buyer_passport" not in (await c.get("/.well-known/openproposal")).text


async def test_discovery_says_which_registry_and_address(env):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url=BASE) as c:
        found = (await c.get("/.well-known/openproposal")).json()
    assert "buyer_passport" in found["auth"]
    assert found["buyer_passport"] == {"issuer": env.registry.issuer, "url": BASE}


def test_needs_an_https_address_when_on(clock):
    for issuer, url in (
        ("https://r.example", ""),
        ("http://r.example", BASE),
        ("https://r.example", "http://s.example"),
    ):
        with pytest.raises(ValueError, match="https"):
            PassportChecker(SqliteStorage(), clock, issuer, url)


class Signed(httpx2.Auth):
    """Signs every MCP message, as an agent with a passport does."""

    requires_request_body = True

    def __init__(self, env, proof):
        self.env, self.proof = env, proof

    def auth_flow(self, request):
        headers = self.env.agent.sign(self.proof, request.method, str(request.url), request.content)
        request.headers.update(headers)
        yield request


async def test_mcp_takes_a_passport_and_keeps_its_limits(env):
    app = env.app
    async with app.router.lifespan_context(app):
        for level, rate in (("client_confirmed", 18), ("agency_declared", None)):
            http = httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), auth=Signed(env, env.proof(level))
            )
            async with http, Client(streamable_http_client(f"{BASE}/mcp", http_client=http)) as c:
                found = (await c.call_tool("find_proposals", {})).structured_content["proposals"]
                assert [p["proposal_id"] for p in found] == [env.volt]
                assert found[0]["line_items"][0]["pricing"][0].get("agreed_rate") == rate
                hidden = await c.call_tool("get_proposal", {"proposal_id": env.north})
                assert hidden.is_error
                quote = await c.call_tool("quote", {"proposal_id": env.volt, **DEAL})
                assert quote.is_error == (level == "agency_declared")


async def test_mcp_refuses_a_bad_passport(env):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    r = await env.call("POST", "/mcp", "nonsense", body)
    assert r.status_code == 401 and r.json()["reason"] == "proof_invalid"


async def test_the_store_remembers_the_passports_each_buyer_showed(env, clock):
    seen = env.store.identity.passports
    assert seen("alpha") == []
    await env.call("GET", "/op/v1/proposals", env.proof())
    await env.call("GET", "/op/v1/proposals", env.proof("agency_declared", "north.example"))
    assert {p["domain"]: p["level"] for p in seen("alpha")} == {
        "volt.example": "client_confirmed",
        "north.example": "agency_declared",
    }
    await env.call("GET", "/op/v1/proposals", env.proof("agency_declared"))  # no longer confirmed
    assert [(p["domain"], p["level"]) for p in seen("alpha")][0] == ("volt.example", "agency_declared")
    assert len(seen("alpha")) == 2


async def test_a_buyer_waiting_for_access_is_remembered_but_a_bad_passport_is_not(env):
    alpha = env.store.identity.buyer("alpha")
    env.store.identity.save_buyer(alpha.model_copy(update={"status": "pending"}))
    bad = await env.call("GET", "/op/v1/proposals", env.proof(iss="https://other.example"))
    assert bad.status_code in (401, 403) and env.store.identity.passports("alpha") == []
    assert (await env.call("GET", "/op/v1/proposals", env.proof())).status_code == 403
    assert [p["level"] for p in env.store.identity.passports("alpha")] == ["client_confirmed"]


# --- the signed yes, kept with the order ------------------------------------------------


async def order(env):
    """The seller's view of the order, as the console reads it."""
    key = env.store.identity.mint_key("operator", "test")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url=BASE) as c:
        r = await c.get(f"/admin/v1/proposals/{env.volt}", headers={"authorization": f"Bearer {key}"})
    assert r.status_code == 200, r.text
    return r.json(), r.text


async def test_the_order_keeps_the_message_the_buyer_signed(env, clock):
    proof = env.proof()
    r = await env.call("POST", f"/op/v1/proposals/{env.volt}/accept", proof, COMMIT)
    assert r.status_code == 201, r.text
    env.registry.key = Key()  # the kept message doesn't lean on what the registry publishes later
    clock.at += timedelta(days=30)
    seen, text = await order(env)
    signed = {k: seen["signed"][k] for k in ("buyer", "client", "level", "matches")}
    assert signed == {
        "buyer": "agency-alpha.example",
        "client": "volt.example",
        "level": "client_confirmed",
        "matches": True,
    }
    assert proof not in text and proof not in r.text  # § 9: a proof goes no further
    key = env.store.identity.mint_key("operator", "ops")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url=BASE) as c:
        r = await c.get("/admin/v1/bookings", headers={"authorization": f"Bearer {key}"})
    [booking] = r.json()["bookings"]  # Approvals shows what the passport proved
    assert booking["signed"]["level"] == "client_confirmed" and proof not in r.text


async def test_a_kept_message_that_was_edited_no_longer_matches(env):
    await env.call("POST", f"/op/v1/proposals/{env.volt}/accept", env.proof(), COMMIT)
    kept = env.store.book.signed(env.store.book.proposal(env.volt).booking_id)
    assert still_matches(kept) and json.loads(kept["body"]) == COMMIT
    assert not still_matches({**kept, "body": kept["body"].replace("50000", "10000")})
    assert not still_matches({**kept, "base": kept["base"].replace(env.volt, env.north)})
    assert not still_matches({**kept, "registry_key": Key().x})
    assert not still_matches({})


async def test_only_the_message_that_made_the_order_is_kept(env):
    path = f"/op/v1/proposals/{env.volt}/accept"
    await env.call("POST", path, env.proof(), COMMIT)
    booking = env.store.book.proposal(env.volt).booking_id
    first = env.store.book.signed(booking)
    for body in (COMMIT, {**COMMIT, "amount": 60_000}):  # retries with the same idempotency key
        assert (await env.call("POST", path, env.proof(), body)).status_code == 201
    assert env.store.book.signed(booking) == first


async def test_an_order_agreed_before_passports_is_not_signed(env):
    await env.store.gateway.accept(
        env.store.book.proposal(env.volt), buyer(acting_for="volt"), Commitment(**COMMIT)
    )
    assert (await order(env))[0]["signed"] is None
    # nor does a signed retry that asks for something else make it so
    path = f"/op/v1/proposals/{env.volt}/accept"
    await env.call("POST", path, env.proof(), {**COMMIT, "amount": 60_000})
    assert (await order(env))[0]["signed"] is None


async def test_the_signed_yes_is_kept_over_mcp_too(env):
    async with env.app.router.lifespan_context(env.app):
        http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=env.app), auth=Signed(env, env.proof()))
        async with http, Client(streamable_http_client(f"{BASE}/mcp", http_client=http)) as c:
            done = await c.call_tool("accept", {"proposal_id": env.volt, **COMMIT})
            assert not done.is_error, done.content
    kept = env.store.book.signed(env.store.book.proposal(env.volt).booking_id)
    assert still_matches(kept)
    call = json.loads(kept["body"])["params"]
    assert call["name"] == "accept" and call["arguments"]["proposal_id"] == env.volt


# --- who saw which price ----------------------------------------------------------------


def looks(env, **where):
    return env.store.distribution.price_looks(**where)


async def test_a_look_at_a_price_is_recorded_with_the_client_and_the_rate(env, clock):
    first = clock().isoformat()
    await env.call("GET", f"/op/v1/proposals/{env.volt}", env.proof())
    [look] = looks(env, proposal_id=env.volt)
    assert (look["buyer_name"], look["client"]["domain"]) == ("Agency Alpha", "volt.example")
    assert (look["level"], look["via"], look["times"]) == ("client_confirmed", None, 1)
    disp = next(x for x in look["prices"] if x["line_item_id"] == "disp")
    assert disp["rates"] == "client" and disp["pricing"][0]["agreed_rate"] == 18
    # an agent that reads it again at once, or finds it in the list, is still one look
    await env.call("GET", "/op/v1/proposals", env.proof())
    assert looks(env, proposal_id=env.volt) == [look]
    clock.set("2026-11-13T15:00:00+00:00")
    await env.call("GET", "/op/v1/proposals", env.proof())
    [again] = looks(env, proposal_id=env.volt)
    assert (again["times"], again["first_at"]) == (2, first) and again["last_at"] > first


async def test_a_list_price_is_recorded_as_one_and_a_hidden_price_is_not_recorded(env):
    await env.call("GET", f"/op/v1/proposals/{env.volt}", env.proof("agency_declared"))
    [look] = looks(env, buyer_id="alpha")
    assert {x["rates"] for x in look["prices"]} == {"list"}
    assert all("agreed_rate" not in p for x in look["prices"] for p in x["pricing"])
    await env.call("GET", "/op/v1/proposals", env.registry.proof(env.agent, "company_verified", None))
    await env.call("GET", f"/op/v1/proposals/{env.north}", env.proof())  # another client's: refused
    assert looks(env) == [look]


async def test_a_quote_counts_as_a_look(env):
    r = await env.call("POST", f"/op/v1/proposals/{env.volt}/quote", env.proof(), DEAL)
    assert r.status_code == 200, r.text
    assert [x["proposal_id"] for x in looks(env)] == [env.volt]


async def test_a_new_rate_is_a_new_record(env, clock):
    await env.call("GET", f"/op/v1/proposals/{env.volt}", env.proof())
    p = env.store.book.proposal(env.volt)
    lines = [
        li.model_copy(update={"pricing": [li.pricing[0].model_copy(update={"agreed_rate": 15.0})]})
        for li in p.line_items
    ]
    env.store.book.save(p.model_copy(update={"version": 2, "line_items": lines}))
    clock.set("2026-11-13T12:01:00+00:00")
    await env.call("GET", f"/op/v1/proposals/{env.volt}", env.proof())
    assert [(x["version"], x["prices"][0]["pricing"][0]["agreed_rate"]) for x in looks(env)] == [
        (2, 15.0),
        (1, 18.0),
    ]


async def test_only_the_seller_reads_who_looked(env):
    await env.call("GET", f"/op/v1/proposals/{env.volt}", env.proof())
    assert (await env.call("GET", "/admin/v1/price-looks", env.proof())).status_code in (401, 403)
    operator = {"authorization": f"Bearer {env.store.identity.mint_key('operator', 'me')}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=env.app), base_url=BASE, headers=operator
    ) as c:
        r = await c.get("/admin/v1/price-looks", params={"buyer_id": "alpha"})
        assert [x["proposal_id"] for x in r.json()["looks"]] == [env.volt]
        assert (await c.get("/admin/v1/price-looks", params={"buyer_id": "beta"})).json() == {"looks": []}
