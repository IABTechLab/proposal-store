"""The conformance kit passes the store's own adapters, modules and agents, and catches each
way a third-party one can break the contract."""

from __future__ import annotations

import pytest

from proposal_store.adapters import (
    EXECUTION_TYPES,
    BookedRef,
    DealsApiAdapter,
    GamAdapter,
    SandboxGamTransport,
)
from proposal_store.core.hooks import Module
from proposal_store.errors import AdapterError
from proposal_store.modules import AudiencesModule, CreativesModule, RuleAgent
from proposal_store.testing import (
    check_adapter,
    check_agent,
    check_demand_adapter,
    check_execution_adapter,
    check_module,
    standard_reports,
)

DOWN = {"base_url": "http://127.0.0.1:9"}  # nothing listens on the discard port


def one(problems: list[str], *needles: str) -> None:
    """Exactly the problem we broke, and nothing else."""
    assert len(problems) == 1, problems
    assert all(n in problems[0] for n in needles), problems


# --- the store's own pieces conform -------------------------------------------------------


async def test_the_launch_pieces_conform():
    assert await check_execution_adapter(GamAdapter(SandboxGamTransport())) == []
    assert await check_demand_adapter(DealsApiAdapter(), unreachable=DOWN) == []
    for module in (AudiencesModule, CreativesModule):
        assert await check_module(module) == [], module
    assert await check_agent(RuleAgent()) == []


@pytest.mark.parametrize("key", sorted(EXECUTION_TYPES))
async def test_every_adapter_found_conforms(key):
    """A donated adapter is checked here as soon as its folder exists."""
    assert await check_adapter(EXECUTION_TYPES[key]) == []


async def test_an_adapter_must_be_safe_to_retry_and_mark_its_secrets():
    from dataclasses import replace

    from proposal_store.adapters import ConnectionField, SalesforceAdapter

    keys = iter("abcdefgh")

    class Twice(SalesforceAdapter):
        async def record(self, request):
            return await super().record(request.model_copy(update={"idempotency_key": next(keys)}))

        async def close(self, idempotency_key, booked):
            return None

    base = EXECUTION_TYPES["salesforce"]
    bad = replace(base, build=lambda conn, ctx: Twice(base.build(conn, ctx).transport))
    one(await check_adapter(bad), "record()", "second record")
    open_secret = replace(base, fields=[ConnectionField("api_token", "Token")])
    one(await check_adapter(open_secret), "api_token", "secret=True")


async def test_an_agent_that_always_hands_back_conforms():
    class Passive:
        name = "passive"

        async def draft(self, request, templates):
            return None

        async def counter(self, proposal, counter):
            return None

    assert await check_agent(Passive()) == []


# --- execution adapters --------------------------------------------------------------------


async def test_execution_failures_must_be_adapter_errors():
    class Crashy(GamAdapter):
        async def status(self, booking):
            raise KeyError("line")

    one(await check_execution_adapter(Crashy(SandboxGamTransport())), "status()", "KeyError", "AdapterError")


async def test_execution_holds_must_be_idempotent():
    class DoubleHold(GamAdapter):
        n = 0

        async def hold(self, request, until):
            self.n += 1
            return [BookedRef(line_item_id=li.line_item_id, deal_id=f"hold-{self.n}") for li in request.lines]

    one(await check_execution_adapter(DoubleHold(SandboxGamTransport())), "hold()", "held twice")


async def test_execution_required_verbs_cannot_be_unsupported():
    from proposal_store.adapters import NotSupported

    class NoStatus(GamAdapter):
        async def status(self, booking):
            raise NotSupported("no")

    one(await check_execution_adapter(NoStatus(SandboxGamTransport())), "status() is required")


# --- demand adapters -----------------------------------------------------------------------


class Sandbox(DealsApiAdapter):
    """The Deals API sandbox, to break one verb at a time."""


async def test_demand_publish_must_return_a_ref():
    class NoRef(Sandbox):
        async def publish(self, route, proposal):
            await super().publish(route, proposal)
            return ""

    one(await check_demand_adapter(NoRef()), "publish()", "non-empty string")


async def test_demand_publish_failures_must_be_adapter_errors():
    class Crashy(Sandbox):
        async def publish(self, route, proposal):
            raise ConnectionError("refused")

    one(await check_demand_adapter(Crashy()), "publish()", "ConnectionError", "AdapterError")


async def test_demand_unreachable_route_must_fail_cleanly():
    class Swallows(Sandbox):
        async def _send(self, route, method, path, body):
            if route.config.get("base_url"):
                raise OSError("connection refused")  # not wrapped in AdapterError
            return await super()._send(route, method, path, body)

    one(await check_demand_adapter(Swallows(), unreachable=DOWN), "unreachable", "OSError")


async def test_demand_deal_sync_retry_must_be_safe():
    class Once(Sandbox):
        synced: set[str] = set()

        async def deal_booked(self, route, proposal, booking):
            if booking.booking_id in self.synced:
                raise ValueError("deal already exists")
            self.synced.add(booking.booking_id)

    one(await check_demand_adapter(Once()), "deal_booked() called again", "ValueError")


async def test_demand_deal_sync_failures_show():
    class Down(Sandbox):
        async def deal_booked(self, route, proposal, booking):
            raise AdapterError("ssp is down")

    problems = await check_demand_adapter(Down())
    assert problems[0] == "deal_booked() failed on a working route: ssp is down", problems


async def test_demand_custom_receive_needs_samples_and_must_produce_reports():
    class Native(Sandbox):
        async def receive(self, route, payload):
            return [
                {
                    "type": "win_loss",
                    "deal_id": payload["deal"],
                    "period_start": "2026-12-01",
                    "period_end": "2026-12-07",
                    "bids": payload["bids"],
                    "wins": payload["won"],
                }
            ]

    one(await check_demand_adapter(Native()), "pass samples")

    def native(ref, deal):
        return [{"deal": deal, "bids": 10, "won": 4}]

    assert await check_demand_adapter(Native(), samples=native) == []

    def wrong_deal(ref, deal):
        return [{"deal": "OP-NOT-OURS", "bids": 10, "won": 4}]

    one(await check_demand_adapter(Native(), samples=wrong_deal), "did not apply")

    class Sloppy(Native):
        async def receive(self, route, payload):
            return [{"type": "win_loss", "deal": payload.get("deal")}]

    problems = await check_demand_adapter(Sloppy(), samples=native)
    assert any("not a store report" in p for p in problems), problems


async def test_demand_receive_must_not_return_junk():
    class Dict(Sandbox):
        async def receive(self, route, payload):
            if "reports" in payload:
                return await super().receive(route, payload)
            return {"ok": True}

    one(await check_demand_adapter(Dict(), samples=standard_reports), "must return a list")


async def test_demand_withdraw_retry_must_be_safe():
    class Strict(Sandbox):
        gone: set[str] = set()

        async def withdraw(self, route, route_ref):
            if route_ref in self.gone:
                raise KeyError(route_ref)
            self.gone.add(route_ref)

    one(await check_demand_adapter(Strict()), "withdraw() called again", "KeyError")


def test_standard_reports_are_store_reports():
    from proposal_store.models import ROUTE_REPORT

    for payload in standard_reports("prop_x", "OP-1"):
        for report in payload["reports"]:
            ROUTE_REPORT.validate_python(report)


# --- modules -------------------------------------------------------------------------------


class Base(Module):
    name = "broken"


async def test_modules_may_not_change_what_was_committed():
    class Discount(Base):
        def on_book(self, booking, ctx):
            return booking.model_copy(update={"total": booking.total * 0.9})

    problems = await check_module(Discount())
    assert problems[0] == "on_book() changed total; a module may add to the object but not change it"
    assert "idempotent" in problems[1]  # and running it twice discounts twice

    class Redeal(Base):
        def on_book(self, booking, ctx):
            lines = [bl.model_copy(update={"deal_id": "MINE-1"}) for bl in booking.lines]
            return booking.model_copy(update={"lines": lines})

    problems = await check_module(Redeal())
    assert problems[0] == "on_book() changed deal_id on cf-display; only the core commits a booking", problems


async def test_on_book_must_be_idempotent():
    class Stacks(Base):
        def on_book(self, booking, ctx):
            lines = [
                bl.model_copy(update={"activations": [*bl.activations, {"route": "ad_server", "ref": "seg"}]})
                for bl in booking.lines
            ]
            return booking.model_copy(update={"lines": lines})

    one(await check_module(Stacks()), "on_book()", "idempotent")


async def test_modules_may_not_change_identity_or_lines():
    class Renames(Base):
        def on_issue(self, proposal, ctx):
            return proposal.model_copy(update={"proposal_id": "prop_mine"})

    problems = await check_module(Renames())
    assert "on_issue() changed proposal_id; a module may add to the object but not change it" in problems

    class Drops(Base):
        def on_template(self, template, ctx):
            return template.model_copy(update={"line_items": template.line_items[:1]})

    one(await check_module(Drops()), "on_template() changed the line items")


async def test_modules_must_return_the_object():
    class Forgets(Base):
        def on_price(self, line, ctx):
            line.name = line.name + " (priced)"  # changes it in place, returns nothing

    problems = await check_module(Forgets())
    assert problems and "on_price" in " ".join(problems), problems

    class WrongType(Base):
        async def on_deliver(self, report, ctx):
            return [report]

    problems = await check_module(WrongType())
    assert "on_deliver() must return a dict, got list" in problems or any(
        "on_deliver" in p for p in problems
    ), problems


async def test_modules_must_not_raise_and_must_have_every_hook():
    class Raises(Base):
        def on_supply(self, draft, ctx):
            raise KeyError("format")

    one(await check_module(Raises()), "on_supply() raised KeyError")

    class Partial:
        name = "partial"

        def on_book(self, booking, ctx):
            return booking

    problems = await check_module(Partial())
    assert "a module needs on_template(); subclass Module to get pass-through defaults" in problems


async def test_modules_may_not_change_delivery_lines_or_zero_rates():
    class Hides(Base):
        def on_deliver(self, report, ctx):
            return {**report, "lines": []}

    one(await check_module(Hides()), "on_deliver() changed which lines")

    class Free(Base):
        def on_price(self, line, ctx):
            return line.model_copy(
                update={"pricing": [p.model_copy(update={"gross_rate": 0.0}) for p in line.pricing]}
            )

    problems = await check_module(Free())
    assert "on_price() left a rate at zero or below" in problems, problems


async def test_a_module_factory_gets_the_store_storage():
    seen = []

    def factory(storage):
        seen.append(storage)
        return AudiencesModule(storage)

    assert await check_module(factory) == [] and seen


# --- agents --------------------------------------------------------------------------------


class Agent:
    name = "test-agent"

    async def draft(self, request, templates):
        t = templates[0]
        return {"template_id": t.template_id, "line_item_ids": [li.line_item_id for li in t.line_items]}

    async def counter(self, proposal, counter):
        return None


async def test_agents_must_name_real_templates_and_lines():
    class Ghost(Agent):
        async def draft(self, request, templates):
            return {"template_id": "tpl_ghost"}

    problems = await check_agent(Ghost())
    assert any("tpl_ghost" in p for p in problems), problems

    class Stray(Agent):
        async def draft(self, request, templates):
            return {"template_id": templates[0].template_id, "line_item_ids": ["cf-display", "cf-audio"]}

    problems = await check_agent(Stray())
    assert any("cf-audio" in p for p in problems), problems


async def test_agents_must_not_raise_or_return_bad_rates():
    class Raises(Agent):
        async def draft(self, request, templates):
            raise RuntimeError("model overloaded")

    one(await check_agent(Raises()), "draft() failed", "model overloaded")

    class Negative(Agent):
        async def counter(self, proposal, counter):
            return {"rates": {"cf-display": -1}}

    problems = await check_agent(Negative())
    assert "counter() rates must be positive numbers" in problems, problems

    class Elsewhere(Agent):
        async def counter(self, proposal, counter):
            return {"cf-audio": 18.0}

    problems = await check_agent(Elsewhere())
    assert any("not on the proposal" in p for p in problems), problems


async def test_agents_must_answer_in_time():
    import asyncio

    class Slow(Agent):
        async def counter(self, proposal, counter):
            await asyncio.sleep(0.3)
            return None

    problems = await check_agent(Slow(), timeout=0.1)
    assert any("counter() took" in p for p in problems), problems


async def test_agents_need_both_verbs():
    class Half:
        name = "half"

        async def draft(self, request, templates):
            return None

    assert await check_agent(Half()) == ["an agent needs an async counter()"]


@pytest.mark.parametrize("bad", [None, ""])
async def test_agents_need_a_name(bad):
    class Nameless(Agent):
        name = bad

    assert await check_agent(Nameless()) == ["an agent needs a non-empty name"]


async def test_a_vendor_agent_over_http_conforms():
    import json

    import httpx

    from proposal_store.modules import HttpAgent

    def vendor(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["kind"] == "counter":
            return httpx.Response(200, json={"rates": {"cf-display": 18.5}, "rationale": "meet halfway"})
        t = body["templates"][0]
        return httpx.Response(200, json={"template_id": t["template_id"], "rationale": "fits the brief"})

    agent = HttpAgent("https://vendor.test/agent", transport=httpx.MockTransport(vendor))
    assert await check_agent(agent) == []


async def test_the_claude_agent_conforms():
    import json
    from types import SimpleNamespace

    from proposal_store.modules import ClaudeAgent

    async def create(**kwargs):  # stands in for anthropic.AsyncAnthropic().beta.messages.create
        sent = json.loads(kwargs["messages"][0]["content"])
        if "shelf" in sent:
            t = sent["shelf"][0]
            option = {"name": "", "template_id": t["template_id"], "line_item_ids": [],
                      "rates": [], "rationale": "The package fits."}  # fmt: skip
            body = {"decision": "draft", "question": "", "options": [option]}
        else:
            body = {"rates": [{"line_item_id": "cf-display", "rate": 18.0}], "rationale": "Closer to list."}
        return SimpleNamespace(
            stop_reason="end_turn", content=[SimpleNamespace(type="text", text=json.dumps(body))]
        )

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    assert await check_agent(ClaudeAgent(client=client)) == []
