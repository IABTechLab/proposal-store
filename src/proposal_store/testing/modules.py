"""Conformance test for modules: code that attaches at the Proposal Book's lifecycle hooks
(template, issue, price, book, deliver and supply). Module authors run it on their module:

    problems = await check_module(MyModule)          # a class or factory taking the store's storage
    problems = await check_module(MyModule(...))     # or an instance
    assert not problems, problems

It installs the module in a store and runs one proposal through every hook: shelve a template,
issue it, book it, send creative, push targeting again and report delivery. At each hook it checks
what the module returned against the rules of the module interface:

* every hook returns the object it was given, in the same shape, never None;
* a module adds to the object but never changes who or what it is: ids, versions, the buyer, the
  set of line items;
* `on_book` never changes what was committed (state, money, units, rates, deal ids), because only
  the core commits a booking; and running it again on its own result changes nothing, because the
  store runs it again when targeting is pushed;
* hooks don't raise on a normal proposal.
"""

from __future__ import annotations

import copy
import inspect
from collections.abc import Callable
from typing import Any

from ..core.hooks import HOOKS, HookContext, Module, SupplyDraft
from ..models import AssetIn, Booking, LineItem, Proposal, SupplyLine, SupplyRequest, Template
from ..storage import SqliteStorage
from .harness import ACTOR, BUYER, commitment, describe, line_ids, make_store, template_input, to_buyer

# What a module may not change, per hook.
FIXED: dict[str, tuple[str, ...]] = {
    "template": ("template_id", "version"),
    "issue": ("proposal_id", "audience", "issued_to", "template_id", "request_id", "version"),
    "price": ("line_item_id", "channel"),
    "book": (
        "booking_id",
        "proposal_id",
        "buyer_id",
        "state",
        "total",
        "commitment",
        "idempotency_key",
        "correlation_id",
    ),
}
COMMITTED = ("line_item_id", "deal_id", "amount", "units", "agreed_rate", "cost_method")


class _Recorder(Module):
    """Passes every call through to the module and keeps what went in and came out."""

    def __init__(self, module: Any) -> None:
        self.inner = module
        self.name = getattr(module, "name", "")
        self.calls: list[tuple[str, Any, Any, HookContext]] = []
        self.failures: list[str] = []

    async def _call(self, hook: str, value: Any, ctx: HookContext) -> Any:
        before = copy.deepcopy(value)
        try:
            result = getattr(self.inner, f"on_{hook}")(value, ctx)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            self.failures.append(f"on_{hook}() raised {describe(exc)}")
            raise
        self.calls.append((hook, before, result, ctx))
        return result

    async def on_template(self, template, ctx):  # type: ignore[override]
        return await self._call("template", template, ctx)

    async def on_issue(self, proposal, ctx):  # type: ignore[override]
        return await self._call("issue", proposal, ctx)

    async def on_price(self, line, ctx):  # type: ignore[override]
        return await self._call("price", line, ctx)

    async def on_book(self, booking, ctx):  # type: ignore[override]
        return await self._call("book", booking, ctx)

    async def on_deliver(self, report, ctx):  # type: ignore[override]
        return await self._call("deliver", report, ctx)

    async def on_supply(self, draft, ctx):  # type: ignore[override]
        return await self._call("supply", draft, ctx)


async def check_module(module: Module | Callable[[SqliteStorage], Module]) -> list[str]:
    store = make_store()
    if not isinstance(module, Module) and callable(module):
        try:
            module = module(store.storage) if _takes_an_argument(module) else module()
        except Exception as exc:
            return [f"could not build the module from the store's storage: {describe(exc)}"]
    problems = _shape(module)
    if problems:
        return problems
    recorder = _Recorder(module)
    store.gateway.hooks.modules.append(recorder)

    try:
        await _journey(store)
    except Exception as exc:
        if not recorder.failures:
            problems.append(f"a normal proposal failed with the module installed: {describe(exc)}")
    problems += recorder.failures
    for hook, before, after, ctx in recorder.calls:
        problems += _rules(hook, before, after)
        if hook == "book" and isinstance(after, Booking):
            again = module.on_book(copy.deepcopy(after), ctx)
            if inspect.isawaitable(again):
                again = await again
            if not isinstance(again, Booking) or again.model_dump() != after.model_dump():
                problems.append(
                    "on_book() changed the booking when run again on its own result; it must be idempotent"
                )
    seen = {c[0] for c in recorder.calls}
    if not recorder.failures:
        problems += [f"on_{h}() was never reached by the conformance journey" for h in HOOKS if h not in seen]
    store.close()
    return list(dict.fromkeys(problems))  # one line per problem, in order


def _takes_an_argument(factory: Callable[..., Any]) -> bool:
    try:
        params = inspect.signature(factory).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL) for p in params)


def _shape(module: Any) -> list[str]:
    problems = []
    if not isinstance(getattr(module, "name", None), str) or not module.name:
        problems.append("a module needs a non-empty name")
    for hook in HOOKS:
        if not callable(getattr(module, f"on_{hook}", None)):
            problems.append(f"a module needs on_{hook}(); subclass Module to get pass-through defaults")
    return problems


async def _journey(store: Any) -> None:
    template = await store.book.shelve(template_input(), ACTOR)  # template
    [proposal] = await store.distribution.issue(template.template_id, [to_buyer()], ACTOR)  # issue, price
    booking = await store.gateway.accept(proposal, BUYER, commitment(20_000, ["cf-display"]))  # book
    proposal = store.book.proposal(proposal.proposal_id)
    asset = AssetIn(
        asset_id="cf-asset-1",
        format_ref="display/300x250",
        url_or_tag="https://cdn.example/conformance-300x250.html",
        mime_type="text/html",
        width=300,
        height=250,
    )
    await store.gateway.supply(
        proposal, BUYER, SupplyRequest(lines={"cf-display": SupplyLine(assets=[asset])})
    )  # supply
    await store.gateway.retarget(booking.booking_id, ACTOR)  # book again
    await store.gateway.refresh(booking.booking_id)  # deliver


def _rules(hook: str, before: Any, after: Any) -> list[str]:
    expected = {
        "template": Template,
        "issue": Proposal,
        "price": LineItem,
        "book": Booking,
        "deliver": dict,
        "supply": SupplyDraft,
    }[hook]
    if not isinstance(after, expected):
        return [f"on_{hook}() must return a {expected.__name__}, got {type(after).__name__}"]
    problems = []
    for field in FIXED.get(hook, ()):
        if getattr(before, field) != getattr(after, field):
            problems.append(f"on_{hook}() changed {field}; a module may add to the object but not change it")
    if hook in ("template", "issue") and line_ids(before) != line_ids(after):
        problems.append(f"on_{hook}() changed the line items; a module may not add, drop or reorder them")
    if hook == "price":
        rates = [p.gross_rate for p in after.pricing if p.gross_rate is not None]
        if any(r <= 0 for r in rates):
            problems.append("on_price() left a rate at zero or below")
    if hook == "book":
        if line_ids(before) != line_ids(after):
            problems.append("on_book() changed the booked lines; only the core commits a booking")
        for b, a in zip(before.lines, after.lines, strict=False):
            for field in COMMITTED:
                if getattr(b, field) != getattr(a, field):
                    problems.append(
                        f"on_book() changed {field} on {b.line_item_id}; only the core commits a booking"
                    )
    if hook == "deliver":
        lines = after.get("lines")
        if after.get("booking_id") != before.get("booking_id") or not isinstance(lines, list):
            problems.append("on_deliver() must keep the report's booking_id and its list of lines")
        elif [x.get("line_item_id") for x in lines] != [x["line_item_id"] for x in before["lines"]]:
            problems.append("on_deliver() changed which lines the report covers")
        elif any(not isinstance(x.get("delivered_units"), int) or x["delivered_units"] < 0 for x in lines):
            problems.append("on_deliver() must leave delivered_units a whole number, zero or more")
    if hook == "supply":
        if (
            after.proposal.proposal_id != before.proposal.proposal_id
            or after.booking.booking_id != before.booking.booking_id
        ):
            problems.append("on_supply() changed the proposal or booking it was given")
        if [x.line_item_id for x in after.lines] != [x.line_item_id for x in before.lines]:
            problems.append("on_supply() changed which lines the buyer supplied")
        if not all(isinstance(p, str) for p in after.problems):
            problems.append("on_supply() problems must be strings the buyer can read")
    return problems
