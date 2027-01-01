"""A small in-memory store the conformance checks plug a candidate into.

It holds one buyer and one template on the sandbox ad server, so every check runs the
candidate through the same calls a real store makes, in the same order.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from ..adapters import Account, DemandAdapter, ExecutionAdapter
from ..config import Settings
from ..core.hooks import AgentModule, Module
from ..models import (
    Advertiser,
    Audience,
    AudienceKind,
    Buyer,
    Commitment,
    IssueTo,
    Principal,
    Proposal,
    Route,
    TemplateInput,
    new_id,
)
from ..store import ProposalStore

ACTOR = "operator:conformance"
ADVERTISER = "conformance-advertiser"
BUYER = Principal(kind="buyer", id="conformance-buyer", acting_for=ADVERTISER)


PG = {"available": ["programmatic_guaranteed"], "included": ["programmatic_guaranteed"], "max_select": 1}


def template_input() -> TemplateInput:
    return TemplateInput.model_validate(
        {
            "name": "Conformance package",
            "description": "Display and video, used by the conformance checks.",
            "sold_as": {"mode": "separately"},  # the checks commit one line at a time
            "offer_window": {"start": "2020-01-01T00:00:00Z", "end": "2099-12-31T00:00:00Z"},
            "line_items": [
                {
                    "line_item_id": "cf-display",
                    "name": "Display",
                    "channel": "display",
                    "pricing": {"gross_rate": 20.0, "min_rate": 16.0},
                    "transaction_mechanism": PG,
                    "formats": {"available": ["display/300x250"], "included": ["display/300x250"]},
                    "inventory_refs": ["au-article-mrec"],
                    "capacity_units": 5_000_000,
                },
                {
                    "line_item_id": "cf-video",
                    "name": "Video",
                    "channel": "video",
                    "pricing": {"gross_rate": 40.0, "min_rate": 35.0},
                    "transaction_mechanism": PG,
                    "video": {"placement": {"plcmt": 1}},
                    "inventory_refs": ["au-markets-video"],
                    "capacity_units": 5_000_000,
                },
            ],
        }
    )


def make_store(
    *,
    execution: ExecutionAdapter | None = None,
    demand: dict[str, DemandAdapter] | None = None,
    modules: list[Module] | None = None,
    agent: AgentModule | None = None,
    agent_timeout: float = 30.0,
) -> ProposalStore:
    settings = Settings(
        db_path=":memory:",
        modules="",
        seller_id="reg:conformance",
        seller_name="Conformance Publisher",
        approval_threshold=None,
        agent_timeout=agent_timeout,
    )
    store = ProposalStore.create(
        settings, execution=execution, demand=demand or {}, modules=modules, agent=agent
    )
    store.identity.save_buyer(
        Buyer(
            buyer_id=BUYER.id,
            name="Conformance Buyer",
            domain="conformance-buyer.example",
            advertisers=[ADVERTISER],
            advertiser_parties={
                ADVERTISER: Advertiser(
                    domain="conformance-advertiser.example", legal_name="Conformance Advertiser"
                )
            },
        )
    )
    store.accounts.set(BUYER.id, Account(msa_signed=True, credit_limit=10_000_000))  # type: ignore[attr-defined]
    return store


def to_buyer() -> Audience:
    """The test buyer, for its advertiser: a copy is agreed only once it names one (spec §5.5.2)."""
    return IssueTo(kind=AudienceKind.BUYER, id=BUYER.id, advertiser=ADVERTISER)


def to_route(route: Route) -> Audience:
    return Audience(kind=AudienceKind.ROUTE, id=route.route_id)


def commitment(amount: float = 20_000, lines: list[str] | None = None) -> Commitment:
    start = date.today() + timedelta(days=7)
    return Commitment(
        amount=amount,
        flight_start=start,
        flight_end=start + timedelta(days=27),
        idempotency_key=new_id("conformance"),
        line_item_ids=lines,
    )


def events(store: ProposalStore, subject: str) -> list[str]:
    return [e.kind for e in store.book.events(subject)]


def errors(store: ProposalStore, subject: str, kind: str) -> list[str]:
    return [str(e.data.get("error")) for e in store.book.events(subject) if e.kind == kind]


def describe(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def line_ids(obj: Any) -> list[str]:
    return [li.line_item_id for li in getattr(obj, "line_items", None) or getattr(obj, "lines", [])]


__all__ = [
    "ACTOR",
    "BUYER",
    "Proposal",
    "commitment",
    "describe",
    "errors",
    "events",
    "line_ids",
    "make_store",
    "template_input",
    "to_buyer",
    "to_route",
]
