from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from proposal_store import ProposalStore, Settings
from proposal_store.adapters import Account, DealsApiAdapter, GamAdapter, SandboxGamTransport
from proposal_store.models import (
    Advertiser,
    Audience,
    AudienceKind,
    Buyer,
    IssueTo,
    Principal,
    Route,
    Seat,
    TemplateInput,
)

SEED = Path(__file__).resolve().parents[1] / "examples" / "seed.json"


class Clock:
    def __init__(self, at: str = "2026-11-13T12:00:00+00:00") -> None:
        self.at = datetime.fromisoformat(at)

    def __call__(self) -> datetime:
        return self.at

    def set(self, at: str) -> None:
        self.at = datetime.fromisoformat(at).astimezone(UTC)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def gam(clock: Clock) -> SandboxGamTransport:
    return SandboxGamTransport(clock=clock)


@pytest.fixture
def deals() -> DealsApiAdapter:
    return DealsApiAdapter()


def make_store(
    clock: Clock, gam: SandboxGamTransport, deals: DealsApiAdapter, db: str = ":memory:", **kw
) -> ProposalStore:
    settings = Settings(
        modules="",  # the core alone; Audiences and Creatives have their own tests
        db_path=db,
        seller_id="reg:harbor",
        seller_name="Harbor Street Media",
        approval_threshold=100_000,
        max_counter_rounds=3,
        max_counter_discount=None,  # test_execute_checks.py covers it
    )
    return ProposalStore.create(
        settings, execution=GamAdapter(gam), demand={"deals_api": deals}, clock=clock, **kw
    )


@pytest.fixture
def store(clock: Clock, gam: SandboxGamTransport, deals: DealsApiAdapter) -> ProposalStore:
    s = make_store(clock, gam, deals)
    add_parties(s)
    return s


def add_parties(s: ProposalStore) -> None:
    s.identity.save_buyer(
        Buyer(
            buyer_id="alpha",
            name="Agency Alpha",
            domain="agency-alpha.example",
            advertisers=["volt"],
            advertiser_parties={"volt": Advertiser(domain="volt.example", legal_name="Volt Motors, Inc.")},
        )
    )
    s.identity.save_buyer(
        Buyer(
            buyer_id="beta",
            name="Beta Agency",
            domain="beta.example",
            advertisers=["acme"],
            advertiser_parties={"acme": Advertiser(domain="acme.example", legal_name="Acme Corp.")},
        )
    )
    s.accounts.set("alpha", Account(msa_signed=True, credit_limit=1_000_000))
    s.accounts.set("beta", Account(msa_signed=True, credit_limit=500_000))
    s.distribution.save_route(Route(route_id="ssp", name="SSP · Deals API", adapter="deals_api"))


def give_seats(s: ProposalStore) -> None:
    """A DSP seat for each buyer, which systems that send deals need."""
    for who in ("alpha", "beta"):
        seat = Seat(platform="dv360.example", seat_id=f"{who}-1")
        s.identity.save_buyer(s.identity.buyer(who).model_copy(update={"seats": [seat]}))


PG = {"available": ["programmatic_guaranteed"], "included": ["programmatic_guaranteed"], "max_select": 1}


def template_input(**overrides) -> TemplateInput:
    body = {
        "name": "Markets package",
        "description": "Display and video for finance readers.",
        "sold_as": {"mode": "separately"},  # most tests buy one line at a time; test_packages covers whole
        "offer_window": {"start": "2026-10-01T00:00:00Z", "end": "2027-01-31T00:00:00Z"},
        "line_items": [
            {
                "line_item_id": "disp",
                "name": "Display",
                "channel": "display",
                "pricing": {"gross_rate": 20.0, "min_rate": 16.0},
                "commitment": {"bounds": [{"unit": "spend", "min": 1000, "max": 400_000}]},
                "transaction_mechanism": PG,
                "inventory_refs": ["au-article-mrec"],
                "capacity_units": 5_000_000,
                "geo": {"allowed": [{"type": "country", "values": ["US"]}]},
            },
            {
                "line_item_id": "vid",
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
    if not {"valid_from", "valid_until"}.isdisjoint(overrides):
        window = {"start": overrides.pop("valid_from", None), "end": overrides.pop("valid_until", None)}
        body["offer_window"] = {**body["offer_window"], **{k: v for k, v in window.items() if v}}
    body.update(overrides)
    return TemplateInput.model_validate(body)


def buyer(id: str = "alpha", acting_for: str | None = None) -> Principal:
    return Principal(kind="buyer", id=id, acting_for=acting_for)


# The advertiser a test buyer's copy is for. A buyer can agree only a copy that names one (spec §5.5.2).
ADVERTISER = {"alpha": "volt", "beta": "acme"}


def to(kind: str, id: str) -> Audience:
    """Who to issue a copy to. A test buyer's copy names its advertiser; `unnamed` leaves it out."""
    if kind == "buyer" and id in ADVERTISER:
        return IssueTo(kind=AudienceKind.BUYER, id=id, advertiser=ADVERTISER[id])
    return Audience(kind=AudienceKind(kind), id=id)


def unnamed(id: str = "alpha") -> Audience:
    return Audience(kind=AudienceKind.BUYER, id=id)
