"""ProposalStore: the core parts wired together, with the adapters and modules you choose.

    store = ProposalStore.create(Settings(db_path="store.db"))

swaps in your own pieces through keyword arguments:

    store = ProposalStore.create(
        settings,
        execution=MyOmsAdapter(),
        demand={"deals_api": DealsApiAdapter(), "my_ssp": MySspAdapter()},
        modules=[MyAudiencesModule()],
        agent=MyAgent(),
    )
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from .adapters import (
    AccountAdapter,
    Connections,
    DealsApiAdapter,
    DemandAdapter,
    ExecutionAdapter,
    ExecutionRouter,
    GamAdapter,
    OpenDirectAdapter,
    SandboxGamTransport,
    SandboxOpenDirectTransport,
    StoredAccounts,
)
from .config import Settings
from .core.book import ProposalBook
from .core.catalog import Catalog
from .core.changes import OrderChanges
from .core.distribution import DistributionEngine
from .core.gateway import ExecutionGateway
from .core.hooks import AgentModule, HookRunner, Module
from .core.identity import Identity
from .core.issues import Issues
from .core.limits import RateLimiter
from .core.reports import Reports
from .core.requests import AGENT_MODES
from .core.signin import SignIn
from .core.workflow import Workflow
from .errors import Conflict, Invalid
from .mail import smtp
from .models import now
from .modules import AudiencesModule, CreativesModule
from .modules.agents import build_agent
from .passport import PassportChecker
from .registry import AgentRegistry, RegistryConfig
from .seller_files import SellerFiles
from .storage import SqliteStorage

CONFIG = "config"


class ProposalStore:
    def __init__(
        self,
        settings: Settings,
        storage: SqliteStorage,
        book: ProposalBook,
        identity: Identity,
        gateway: ExecutionGateway,
        distribution: DistributionEngine,
        accounts: AccountAdapter,
        execution: ExecutionRouter,
        demand: dict[str, DemandAdapter],
        clock: Callable[[], datetime],
        registry: AgentRegistry | None = None,
        passports: PassportChecker | None = None,
    ) -> None:
        self.settings = settings
        self.storage = storage
        self.book = book
        self.identity = identity
        self.gateway = gateway
        self.changes = OrderChanges(gateway)  # changes to an order after it is booked
        self.issues = Issues(gateway)  # problems a buyer reports on one
        self.distribution = distribution
        self.accounts = accounts
        self.execution = execution  # routes each line to its ad server connection
        self.connections = execution.connections
        self.workflow = gateway.workflow  # what happens when a buyer accepts
        self.demand = demand
        self.clock = clock
        self.reports = Reports(self)  # delivery across every booking
        self.limiter = RateLimiter(settings.rate_limit)
        # Agent Registry lookups for Partners; off unless .env or the console turns it on
        self.registry = registry or AgentRegistry(storage, clock, registry_defaults(settings))
        # Buyer Passport; off unless settings name the registry to trust
        self.passports = passports or PassportChecker(
            storage, clock, settings.passport_issuer, settings.passport_url
        )
        if settings.passport_sign_in and not self.passports.on:
            raise ValueError("passport_sign_in needs passport_issuer and passport_url")
        self.signin = SignIn(self, smtp(settings))  # off unless settings turn it on
        # ads.txt and sellers.json; a proposal they leave out isn't listed on a marketplace
        self.files = distribution.files = SellerFiles(self)

    @classmethod
    def create(
        cls,
        settings: Settings | None = None,
        *,
        storage: SqliteStorage | None = None,
        execution: ExecutionAdapter | None = None,
        demand: dict[str, DemandAdapter] | None = None,
        accounts: AccountAdapter | None = None,
        modules: list[Module] | None = None,
        agent: AgentModule | None = None,
        registry: AgentRegistry | None = None,
        passports: PassportChecker | None = None,
        clock: Callable[[], datetime] = now,
    ) -> ProposalStore:
        settings = settings or Settings.from_env()
        storage = storage or SqliteStorage(settings.db_path)
        profile = storage.get(CONFIG, "seller")
        if profile:  # the seller identity saved in the store wins over defaults
            settings.seller_id, settings.seller_name = profile["seller_id"], profile["seller_name"]
            settings.seller_domain = profile.get("seller_domain") or settings.seller_domain
        enabled = {m.strip() for m in settings.modules.split(",") if m.strip()}
        # "floors" was a module; the rate card is part of the core now, so an older .env may still name it
        unknown = enabled - {"floors", "audiences", "creatives"}
        if unknown:
            raise ValueError(f"unknown modules {sorted(unknown)}; choose from audiences, creatives")
        launch: list[Module] = []
        if "audiences" in enabled:
            launch.append(AudiencesModule(storage, namespace=lambda: settings.seller_id.split(":")[-1]))
        if "creatives" in enabled:
            launch.append(CreativesModule(storage))
        hooks = HookRunner(launch + list(modules or []))
        if execution is None:
            if settings.execution == "gam":
                execution = GamAdapter(
                    SandboxGamTransport(clock=clock, storage=storage), settings.gam_network_code
                )
            elif settings.execution == "opendirect":
                execution = OpenDirectAdapter(
                    SandboxOpenDirectTransport(clock=clock, storage=storage), settings.seller_id
                )
            else:
                raise ValueError(f"unknown execution {settings.execution!r}: use gam or opendirect")
        # Ad server connections set up in the console; .env's (or code's) adapter books the rest.
        connections = Connections(storage, clock, lambda: settings.seller_id)
        router = ExecutionRouter(connections, execution)
        demand = demand if demand is not None else {"deals_api": DealsApiAdapter()}
        accounts = accounts or StoredAccounts(storage)
        if agent is None:
            agent = build_agent(settings)  # PROPOSAL_STORE_AGENT; none by default
        settings.agent_mode = (storage.get(CONFIG, "agent") or {}).get("mode", settings.agent_mode)
        if settings.agent_mode not in AGENT_MODES:
            raise ValueError(f"agent_mode must be off, suggest or issue, not {settings.agent_mode!r}")

        saved = storage.get(CONFIG, "counters") or {}
        settings.max_counter_discount = saved.get("most_off", settings.max_counter_discount)
        most = settings.max_counter_discount
        if most is not None and not 0 <= most <= 100:
            raise ValueError(f"max_counter_discount is a percent from 0 to 100, not {most}")

        catalog = Catalog(storage, lambda: settings.seller_id.split(":")[-1], clock)
        book = ProposalBook(storage, hooks, clock, catalog)
        identity = Identity(storage, clock)
        workflow = Workflow(
            storage, connections, settings, lambda: settings.execution_label or router.fallback.label
        )
        gateway = ExecutionGateway(
            book, identity, router, workflow, accounts, demand, hooks, settings, agent, clock
        )
        distribution = DistributionEngine(book, identity, gateway, demand, hooks, settings, agent, clock)
        distribution.fix_issued_to()
        return cls(
            settings,
            storage,
            book,
            identity,
            gateway,
            distribution,
            accounts,
            router,
            demand,
            clock,
            registry,
            passports,
        )

    def set_seller(self, seller_id: str, seller_name: str, seller_domain: str = "") -> None:
        """Save the seller identity (domain, legal name and IAB registry id). New issues carry it."""
        self.storage.put(
            CONFIG,
            "seller",
            {"seller_id": seller_id, "seller_name": seller_name, "seller_domain": seller_domain},
        )
        self.settings.seller_domain = seller_domain
        self.settings.seller_id, self.settings.seller_name = seller_id, seller_name

    def set_agent_mode(self, mode: str) -> None:
        """Who answers requests: off (a person), suggest (the agent, and a person says yes) or issue."""
        if self.gateway.agent is None:
            raise Conflict("no agent is installed")
        if mode not in AGENT_MODES:
            raise Invalid(f"mode is off, suggest or issue, not {mode!r}")
        self.storage.put(CONFIG, "agent", {"mode": mode})
        self.settings.agent_mode = mode

    def set_counter_limit(self, most_off: float | None) -> None:
        """The most any counteroffer may take off the sent price, in percent. None: down to the floor."""
        self.storage.put(CONFIG, "counters", {"most_off": most_off})
        self.settings.max_counter_discount = most_off

    def module(self, name: str) -> Any:
        """An installed module by name, or None."""
        return next((m for m in self.gateway.hooks.modules if m.name == name), None)

    def info(self) -> dict[str, Any]:
        return {
            "seller_id": self.settings.seller_id,
            "seller_name": self.settings.seller_name,
            "seller_domain": self.settings.seller_domain or None,
            "seller_files": True,  # tells the shared console that this store checks ads.txt and sellers.json
            "execution": self.execution.fallback.name,
            "execution_label": self.execution.label
            if self.execution.configured()
            else self.settings.execution_label or self.execution.fallback.label,
            "connections": [c.name for c in self.connections.active()],
            "demand": sorted(self.demand),
            "modules": self.gateway.hooks.names(),
            "agent": self.gateway.agent.name if self.gateway.agent else None,
            "agent_mode": self.settings.agent_mode if self.gateway.agent else None,
            "max_counter_discount": self.settings.max_counter_discount,
            "approval_threshold": next((s.over for s in self.workflow.steps() if s.kind == "approval"), None),
            "registry": self.registry.config().mode,
            "passport": self.passports.issuer or None,
        }

    def close(self) -> None:
        self.storage.close()


def registry_defaults(settings: Settings) -> RegistryConfig:
    if settings.registry not in ("off", "sandbox", "temporary", "permanent"):
        raise ValueError(f"registry must be off, sandbox, temporary or permanent, not {settings.registry!r}")
    return RegistryConfig(
        mode=settings.registry,  # type: ignore[arg-type]
        url=settings.registry_url.rstrip("/"),
        token=settings.registry_token,
    )
