"""The module interface: the five lifecycle hooks in the Proposal Book, plus `supply`.

A module reads and adds to the object at its hook and returns it. Only the core
commits a booking, so `on_book` sees the booking before the execution adapter
does but cannot place it; it may run again for the same booking when targeting is
pushed, so it must be idempotent. Hooks may be plain or async functions.

Five hooks run up to booking (template, issue, price, book, deliver). Creative and
audience data arrive after booking, when none of those run, so modules get a sixth,
`supply`, to check, enrich or approve what the buyer sends.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar, runtime_checkable

from ..models import (
    Asset,
    BookedLine,
    Booking,
    Buyer,
    Counter,
    CustomRequest,
    LineItem,
    Proposal,
    Segment,
    Template,
)

T = TypeVar("T")

HOOKS = ("template", "issue", "price", "book", "deliver", "supply")


@dataclass
class HookContext:
    template: Template | None = None
    buyer: Buyer | None = None
    discount: float = 0  # percent off the rate card, already taken off at the `price` hook
    extra: dict[str, Any] = field(default_factory=dict)


class Module:
    """Subclass and override the hooks you need. The defaults pass the object through."""

    name = "module"

    def on_template(self, template: Template, ctx: HookContext) -> Template:
        return template

    def on_issue(self, proposal: Proposal, ctx: HookContext) -> Proposal:
        return proposal

    def on_price(self, line: LineItem, ctx: HookContext) -> LineItem:
        return line

    def on_book(self, booking: Booking, ctx: HookContext) -> Booking:
        return booking

    def on_deliver(self, report: dict[str, Any], ctx: HookContext) -> dict[str, Any]:
        return report

    def on_supply(self, draft: SupplyDraft, ctx: HookContext) -> SupplyDraft:
        return draft


@dataclass
class SupplyLineDraft:
    """One line of a supply call as modules see it. Modules may change `assets`, `booked`, `problems`."""

    line_item_id: str
    line: LineItem  # catalog references resolved
    booked: BookedLine
    assets: list[Asset]  # new or replacing assets in this call; url_or_tag may be "" for a reuse
    segments: list[Segment] | None = None
    suppression_list: dict[str, Any] | None = None


@dataclass
class SupplyDraft:
    proposal: Proposal
    booking: Booking
    buyer_id: str
    lines: list[SupplyLineDraft]
    problems: list[str] = field(default_factory=list)
    notes: list[tuple[str, dict[str, Any]]] = field(default_factory=list)  # events modules want logged


@runtime_checkable
class AgentModule(Protocol):
    """Drafts custom proposals and counteroffers. Tech Lab specifies no agent logic.

    Every draft still passes the Execution Gateway's checks, and the store runs
    without one installed.
    """

    name: str

    async def draft(self, request: CustomRequest, templates: list[Template]) -> dict[str, Any] | None:
        """`request.messages` is the conversation so far, the brief first. Return one of:

        * a question for the buyer, sent at once without a person: {"ask": "Which cities?"}
        * a draft: {"template_id", "line_item_ids"?, "rates"?: {line_id: rate}, "rationale"?}. Leave
          `template_id` out to mix line items from anywhere, by their `library_id`.
        * several, the one you recommend first: {"options": [{"name", ...a draft}, ...]}
        * None, to hand the request to the publisher's team."""

    async def counter(self, proposal: Proposal, counter: Counter) -> dict[str, Any] | None:
        """Return {"rates": {line_id: rate}, "rationale"?} (or a bare {line_id: rate}) to answer a
        counter, or None to use the core rule. The core never lets a rate go below the floor or
        above the current rate, whatever the agent says."""


MAX_OPTIONS = 5


@dataclass(frozen=True)
class Draft:
    template_id: str | None
    line_item_ids: list[str] | None = None
    rates: dict[str, float] | None = None
    rationale: str | None = None
    name: str | None = None


@dataclass(frozen=True)
class Ask:
    text: str


def clean_draft(raw: Any) -> Ask | list[Draft] | None:
    """An agent's answer in a known shape: a question, or its drafts with the recommended one first.
    Raises ValueError on anything malformed."""
    if raw is None or raw == {}:
        return None
    if not isinstance(raw, dict):
        raise ValueError("an agent answers with an object")
    if "ask" in raw:
        if not isinstance(raw["ask"], str) or not raw["ask"].strip():
            raise ValueError("ask must be the question to send the buyer")
        return Ask(raw["ask"].strip()[:5000])
    options = raw.get("options", [raw])
    if not isinstance(options, list) or not options:
        raise ValueError("options must be a list of drafts")
    return [_draft(o) for o in options[:MAX_OPTIONS]]


def _draft(raw: Any) -> Draft:
    template_id = raw.get("template_id") if isinstance(raw, dict) else None
    lines = raw.get("line_item_ids") if isinstance(raw, dict) else None
    if lines is not None and (not isinstance(lines, list) or not all(isinstance(x, str) for x in lines)):
        raise ValueError("line_item_ids must be a list of line ids")
    if template_id is not None and not isinstance(template_id, str):
        raise ValueError("template_id must be a string")
    if not template_id and not lines:
        raise ValueError("a draft needs a template_id, or the line_item_ids to put together")
    name = _text(raw.get("name"))
    return Draft(
        template_id or None,
        list(dict.fromkeys(lines)) if lines else None,
        _rates(raw.get("rates")),
        _text(raw.get("rationale")),
        name[:120] if name else None,
    )


def clean_counter(raw: Any) -> tuple[dict[str, float], str | None] | None:
    """An agent's counter answer as (rates, rationale). Raises ValueError on anything malformed."""
    if raw is None or raw == {}:
        return None
    if not isinstance(raw, dict):
        raise ValueError("a counter answer must be an object")
    if "rates" in raw:
        rates = _rates(raw["rates"])
        return (rates, _text(raw.get("rationale"))) if rates else None
    return _rates(raw), None


def _rates(value: Any) -> dict[str, float] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("rates must map line ids to numbers")
    out = {}
    for line, rate in value.items():
        if isinstance(rate, bool) or not isinstance(rate, int | float) or rate <= 0 or rate != rate:
            raise ValueError(f"rate for {line!r} must be a positive number")
        out[str(line)] = float(rate)
    return out or None


def describe_agent_error(exc: BaseException) -> str:
    """How an agent failure reads in the event log."""
    if isinstance(exc, TimeoutError):
        return "the agent did not answer in time"
    return f"{type(exc).__name__}: {exc}"[:500]


def _text(value: Any) -> str | None:
    return str(value)[:2000] if value else None


class HookRunner:
    def __init__(self, modules: list[Module] | None = None) -> None:
        self.modules = list(modules or [])

    def names(self) -> list[str]:
        return [m.name for m in self.modules]

    async def run(self, hook: str, value: T, ctx: HookContext) -> T:
        if hook not in HOOKS:
            raise ValueError(f"unknown hook {hook!r}")
        for module in self.modules:
            fn = getattr(module, f"on_{hook}")
            result = fn(value, ctx)
            if inspect.isawaitable(result):
                result = await result
            if result is None:
                raise TypeError(f"module {module.name!r} returned nothing from on_{hook}")
            value = result
        return value
