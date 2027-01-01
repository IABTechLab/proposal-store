"""The IAB Tech Lab Agent Registry: look up buyer agents to add as buyers, and re-check them later.

The registry lists agents that companies run, with the company's verified domain, legal name and
GPP id. The store only reads it. Three ways to reach it, chosen in the console (Partners → Agent
Registry) or in `.env` (`PROPOSAL_STORE_REGISTRY`):

* **temporary**: no setup. The registry's anonymous flow (its `/auth.md`): an identity assertion
  from `POST /agent/identity`, exchanged at `POST /oauth2/token` for a 60-minute read-only token.
  The store keeps the token until it expires, because new anonymous tokens are rate-limited.
  Reads `GET /api/v1/agents`.
* **permanent**: a Tools Portal account's token, saved in the console or set in `.env`
  (`PROPOSAL_STORE_REGISTRY_TOKEN`). Reads `GET /api/agents`, which can also match a domain
  exactly. If the registry refuses it, the store can fall back to a temporary token.
* **sandbox**: a fixed list of made-up agents, for demos and tests, with no network.

Whatever the mode, the store fetches the whole list (it is small and has no paging), keeps it for
a few minutes, and filters it itself. Registry text such as descriptions is the listing company's
own words: the store keeps it as data and never acts on it.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from .errors import AdapterError, Invalid, NotFound
from .models import BuyerKind, RegistryLink, now

CONFIG = "config"
KEY = "registry"
DEFAULT_URL = "https://registry.iabtechlab.ai"
USER_AGENT = "openproposal-proposal-store/0.1"  # the registry's CDN refuses clients that send none
SECRET_MASK = "••••••"
LIST_TTL = timedelta(minutes=10)
TOKEN_MARGIN = timedelta(minutes=2)  # renew a temporary token this long before it expires
DESCRIPTION_MAX = 280
# Registry categories that buy media. Entries can also carry the BUYER industry role.
BUY_SIDE = {"agency", "dsp", "advertiser", "trading-desk"}

Mode = Literal["off", "sandbox", "temporary", "permanent"]
MODES = ("off", "sandbox", "temporary", "permanent")


class RegistryAgent(BaseModel):
    """One registry entry: the fields the store uses, nothing else."""

    id: int
    agent_name: str
    primary_domain: str
    legal_name: str | None = None
    category: str | None = None
    protocol_type: str | None = None
    endpoint_url: str | None = None
    domain_verified: bool = False
    gpp_id: int | None = None
    gpp_verified: bool = False
    iab_member: bool = False
    industry_roles: list[str] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)
    status: str | None = None
    description: str = ""

    @property
    def buy_side(self) -> bool:
        return (self.category or "") in BUY_SIDE or "BUYER" in self.industry_roles

    @classmethod
    def parse(cls, raw: dict[str, Any]) -> RegistryAgent:
        """Read an entry the way the registry sends it: unset lists come as null, and endorsements
        are objects. Unknown fields are dropped."""
        endorsements = raw.get("endorsements") or []
        return cls(
            id=int(raw["id"]),
            agent_name=str(raw.get("agent_name") or ""),
            primary_domain=str(raw.get("primary_domain") or "").lower(),
            legal_name=raw.get("legal_name") or None,
            category=raw.get("category") or None,
            protocol_type=raw.get("protocol_type") or None,
            endpoint_url=raw.get("endpoint_url") or None,
            domain_verified=bool(raw.get("domain_verified")),
            gpp_id=raw.get("gpp_id") if isinstance(raw.get("gpp_id"), int) else None,
            gpp_verified=bool(raw.get("gpp_verified")),
            iab_member=bool(raw.get("iab_member")),
            industry_roles=[str(r) for r in raw.get("industry_roles") or []],
            certifications=[
                str(e.get("certification") or e.get("issuer"))
                for e in endorsements
                if isinstance(e, dict) and (e.get("certification") or e.get("issuer"))
            ],
            status=raw.get("status") or None,
            description=" ".join(str(raw.get("description") or "").split())[:DESCRIPTION_MAX],
        )


class RegistryConfig(BaseModel):
    mode: Mode = "off"
    url: str = DEFAULT_URL
    token: str = ""  # permanent mode; never sent back to the console
    fallback: bool = True  # permanent refused: use a temporary token instead


def suggest_buyer(agent: RegistryAgent) -> dict[str, Any]:
    """What the Add buyer form starts from. The publisher still decides its discount and advertisers."""
    kind = {"agency": BuyerKind.AGENCY, "dsp": BuyerKind.DSP, "advertiser": BuyerKind.ADVERTISER}.get(
        agent.category or "", BuyerKind.AGENT
    )
    label = agent.primary_domain.split(".")[0] if agent.primary_domain else str(agent.id)
    return {
        "buyer_id": "buyer_" + (re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_") or str(agent.id)),
        "name": agent.legal_name or agent.agent_name,
        "kind": kind.value,
        "domain": agent.primary_domain or None,
    }


class AgentRegistry:
    """Reads the registry for the console. Settings saved in the store win over `.env`'s."""

    def __init__(
        self,
        storage: Any,
        clock: Callable[[], datetime] = now,
        defaults: RegistryConfig | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sandbox: list[dict[str, Any]] | None = None,
    ) -> None:
        self.storage = storage
        self.clock = clock
        self.defaults = defaults or RegistryConfig()
        self.transport = transport  # tests pass an httpx.MockTransport
        self.sandbox = sandbox if sandbox is not None else SANDBOX_AGENTS
        self._token: tuple[str, datetime] | None = None  # (temporary token, expires)
        self._list: tuple[str, datetime, list[RegistryAgent], str] | None = None
        self.last: dict[str, Any] = {}  # the last fetch: ok, error, mode used, count, when

    # --- settings ----------------------------------------------------------

    def config(self) -> RegistryConfig:
        saved = self.storage.get(CONFIG, KEY)
        if saved is None:
            return self.defaults
        conf = RegistryConfig.model_validate(saved)
        if not conf.token and self.defaults.token:  # a token set only in .env
            conf = conf.model_copy(update={"token": self.defaults.token})
        return conf

    def token_source(self) -> str | None:
        saved = (self.storage.get(CONFIG, KEY) or {}).get("token")
        return "console" if saved else ("env" if self.defaults.token else None)

    def save(self, mode: str, url: str | None, token: str | None, fallback: bool) -> RegistryConfig:
        if mode not in MODES:
            raise Invalid(f"mode must be one of {', '.join(MODES)}")
        url = (url or DEFAULT_URL).strip().rstrip("/")
        if not url.startswith(("https://", "http://localhost", "http://127.0.0.1")):
            raise Invalid("the registry URL must use https")
        saved = self.storage.get(CONFIG, KEY) or {}
        kept = saved.get("token", "")
        token = (token or "").strip()
        new_token = kept if token in ("", SECRET_MASK) else token
        if mode == "permanent" and not (new_token or self.defaults.token):
            raise Invalid("permanent access needs a Tools Portal token")
        conf = RegistryConfig(mode=mode, url=url, token=new_token, fallback=fallback)  # type: ignore[arg-type]
        self.storage.put(CONFIG, KEY, conf.model_dump())
        self._token, self._list = None, None
        return self.config()

    def view(self) -> dict[str, Any]:
        conf = self.config()
        return {
            "mode": conf.mode,
            "url": conf.url,
            "token": SECRET_MASK if conf.token else "",
            "token_source": self.token_source(),
            "fallback": conf.fallback,
            "status": self.last or None,
        }

    # --- reading -----------------------------------------------------------

    async def agents(self, refresh: bool = False) -> tuple[list[RegistryAgent], str]:
        """Every listed agent, and how they were read (sandbox, temporary, permanent, or
        "temporary (fallback)"). Kept for ten minutes."""
        conf = self.config()
        if conf.mode == "off":
            raise Invalid("the Agent Registry is off; set it up under Partners")
        version = f"{conf.mode}|{conf.url}|{bool(conf.token)}"
        at = self.clock()
        if not refresh and self._list and self._list[0] == version and self._list[1] > at:
            return self._list[2], self._list[3]
        try:
            if conf.mode == "sandbox":
                raw, used = self.sandbox, "sandbox"
            else:
                raw, used = await self._fetch(conf)
        except AdapterError as exc:
            self.last = {"ok": False, "error": exc.message, "checked_at": at.isoformat()}
            raise
        agents = []
        for item in raw:
            try:
                agents.append(RegistryAgent.parse(item))
            except (KeyError, TypeError, ValueError):
                continue  # one malformed entry does not hide the rest
        self._list = (version, at + LIST_TTL, agents, used)
        self.last = {"ok": True, "mode_used": used, "agents": len(agents), "checked_at": at.isoformat()}
        return agents, used

    async def search(self, q: str = "", side: str = "buyer", limit: int = 25) -> dict[str, Any]:
        agents, used = await self.agents()
        q = q.strip().lower()
        found = [
            a
            for a in agents
            if (side != "buyer" or a.buy_side)
            and (
                not q
                or q in a.agent_name.lower()
                or q in a.primary_domain
                or q in (a.legal_name or "").lower()
            )
        ]
        # A domain typed in full puts its exact matches first; then verified, then by name.
        found.sort(key=lambda a: (a.primary_domain != q, not a.domain_verified, a.agent_name.lower()))
        return {"agents": found[:limit], "total": len(found), "mode_used": used}

    async def agent(self, agent_id: int) -> RegistryAgent:
        agents, _ = await self.agents()
        found = next((a for a in agents if a.id == agent_id), None)
        if found is None:
            raise NotFound(f"no agent {agent_id} in the Agent Registry")
        return found

    async def by_domain(self, domain: str) -> list[RegistryAgent]:
        """Entries whose verified-or-not primary domain is exactly this one (search is free text,
        so a partial match never counts)."""
        agents, _ = await self.agents()
        return [a for a in agents if a.primary_domain == domain.strip().lower()]

    async def link(self, agent_id: int) -> RegistryLink:
        """The evidence a buyer keeps: what the registry said about its agent, and when."""
        agent = await self.agent(agent_id)
        _, used = await self.agents()
        return RegistryLink(
            agent_id=agent.id,
            agent_name=agent.agent_name,
            legal_name=agent.legal_name,
            primary_domain=agent.primary_domain,
            category=agent.category,
            endpoint_url=agent.endpoint_url,
            domain_verified=agent.domain_verified,
            gpp_id=agent.gpp_id,
            gpp_verified=agent.gpp_verified,
            iab_member=agent.iab_member,
            certifications=agent.certifications,
            checked_at=self.clock(),
            checked_with=used,
        )

    async def test(self) -> dict[str, Any]:
        try:
            agents, used = await self.agents(refresh=True)
        except (AdapterError, Invalid) as exc:
            return {"ok": False, "error": exc.message}
        return {
            "ok": True,
            "agents": len(agents),
            "buy_side": sum(a.buy_side for a in agents),
            "mode_used": used,
        }

    # --- HTTP --------------------------------------------------------------

    def _client(self, conf: RegistryConfig) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=conf.url,
            transport=self.transport,
            timeout=20.0,
            headers={"user-agent": USER_AGENT, "accept": "application/json"},
        )

    async def _fetch(self, conf: RegistryConfig) -> tuple[list[dict[str, Any]], str]:
        async with self._client(conf) as http:
            if conf.mode == "permanent":
                if not conf.token:
                    raise AdapterError("permanent access needs a Tools Portal token")
                r = await self._get(http, "/api/agents", conf.token)
                if r.status_code not in (401, 403):
                    return self._agents_of(r), "permanent"
                if not conf.fallback:
                    raise AdapterError(
                        f"the Agent Registry refused the Tools Portal token (HTTP {r.status_code})"
                    )
                return await self._temporary(http), "temporary (fallback)"
            return await self._temporary(http), "temporary"

    async def _temporary(self, http: httpx.AsyncClient) -> list[dict[str, Any]]:
        r = await self._get(http, "/api/v1/agents", await self._temp_token(http))
        if r.status_code == 401:  # revoked or expired early: one fresh token, once
            self._token = None
            r = await self._get(http, "/api/v1/agents", await self._temp_token(http))
        return self._agents_of(r)

    async def _get(self, http: httpx.AsyncClient, path: str, token: str) -> httpx.Response:
        try:
            return await http.get(path, params={"limit": 500}, headers={"authorization": f"Bearer {token}"})
        except httpx.HTTPError as exc:
            raise AdapterError(f"could not reach the Agent Registry: {type(exc).__name__}") from None

    async def _temp_token(self, http: httpx.AsyncClient) -> str:
        at = self.clock()
        if self._token and self._token[1] - TOKEN_MARGIN > at:
            return self._token[0]
        try:
            r = await http.post("/agent/identity", json={"type": "anonymous"})
            self._check(r, "an anonymous identity")
            assertion = r.json().get("identity_assertion")
            if not assertion:
                raise AdapterError("the Agent Registry sent no identity assertion")
            r = await http.post(
                "/oauth2/token",
                data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
            )
            self._check(r, "a temporary token")
            body = r.json()
        except httpx.HTTPError as exc:
            raise AdapterError(f"could not reach the Agent Registry: {type(exc).__name__}") from None
        token = body.get("access_token")
        if not token:
            raise AdapterError("the Agent Registry sent no access token")
        self._token = (token, at + timedelta(seconds=int(body.get("expires_in") or 3600)))
        return token

    @staticmethod
    def _check(r: httpx.Response, what: str) -> None:
        if r.status_code == 429:
            raise AdapterError(
                f"the Agent Registry is rate-limiting {what}; try again in a few minutes, or use "
                "permanent access"
            )
        if r.status_code == 403 and "1010" in r.text:
            raise AdapterError("the Agent Registry's network refused this client (Cloudflare 1010)")
        if r.status_code >= 400:
            raise AdapterError(f"the Agent Registry refused {what} (HTTP {r.status_code})")

    def _agents_of(self, r: httpx.Response) -> list[dict[str, Any]]:
        self._check(r, "the agent list")
        try:
            data = r.json().get("data")
        except ValueError:
            raise AdapterError("the Agent Registry sent something that is not JSON") from None
        agents = data.get("agents") if isinstance(data, dict) else data
        if not isinstance(agents, list):
            raise AdapterError("the Agent Registry's answer has no agent list")
        return [a for a in agents if isinstance(a, dict)]


# Made-up entries for sandbox mode. The domains match the example seed's buyers, so a demo can
# link them; the rest show a seller, an unverified buyer and two agents on one domain.
SANDBOX_AGENTS: list[dict[str, Any]] = [
    {
        "id": 9001,
        "agent_name": "Agency Alpha Buying Agent",
        "primary_domain": "agency-alpha.example",
        "legal_name": "Agency Alpha LLC",
        "category": "agency",
        "protocol_type": "mcp",
        "endpoint_url": "https://agents.agency-alpha.example/mcp",
        "domain_verified": True,
        "gpp_id": 4101,
        "gpp_verified": True,
        "iab_member": True,
        "industry_roles": ["BUYER"],
        "endorsements": [{"issuer": "iab-tech-lab", "certification": "TAG Certified Against Fraud"}],
        "status": "ga",
        "description": "Plans and buys premium video and display for Agency Alpha's clients.",
    },
    {
        "id": 9002,
        "agent_name": "Brightline Buyer",
        "primary_domain": "brightline.example",
        "legal_name": "Brightline Media Inc.",
        "category": "dsp",
        "protocol_type": "mcp",
        "endpoint_url": "https://mcp.brightline.example",
        "domain_verified": True,
        "gpp_id": None,
        "industry_roles": None,
        "endorsements": None,
        "status": "beta",
        "description": "Programmatic guaranteed buying across CTV and audio.",
    },
    {
        "id": 9003,
        "agent_name": "Cobalt Media Planner",
        "primary_domain": "cobalt.example",
        "legal_name": "Cobalt Media Group",
        "category": "agency",
        "protocol_type": "a2a",
        "endpoint_url": "https://cobalt.example/a2a",
        "domain_verified": False,
        "status": "alpha",
        "description": "Media planning agent. Domain not yet verified.",
    },
    {
        "id": 9004,
        "agent_name": "Northwind Trading Desk",
        "primary_domain": "northwind.example",
        "legal_name": "Northwind Digital Ltd",
        "category": "dsp",
        "protocol_type": "mcp",
        "endpoint_url": "https://desk.northwind.example/mcp",
        "domain_verified": True,
        "gpp_id": 4188,
        "gpp_verified": True,
        "industry_roles": ["BUYER"],
        "status": "ga",
        "description": "Trading desk agent for retail and travel advertisers.",
    },
    {
        "id": 9005,
        "agent_name": "Northwind Sales Agent",
        "primary_domain": "northwind.example",
        "legal_name": "Northwind Digital Ltd",
        "category": "publisher",
        "protocol_type": "mcp",
        "endpoint_url": "https://sell.northwind.example/mcp",
        "domain_verified": True,
        "status": "ga",
        "description": "Sells Northwind's owned and operated inventory.",
    },
    {
        "id": 9006,
        "agent_name": "Harbor Street Seller Agent",
        "primary_domain": "harborstreet.example",
        "legal_name": "Harbor Street Media",
        "category": "publisher",
        "protocol_type": "mcp",
        "endpoint_url": "https://store.harborstreet.example/mcp",
        "domain_verified": True,
        "status": "ga",
        "description": "Harbor Street's Proposal Store.",
    },
    {
        "id": 9007,
        "agent_name": "Larkspur Media Agent",
        "primary_domain": "larkspur.example",
        "legal_name": "Larkspur Media",
        "category": "agency",
        "protocol_type": "mcp",
        "endpoint_url": "https://agents.larkspur.example/mcp",
        "domain_verified": True,
        "industry_roles": ["BUYER"],
        "status": "ga",
        "description": "Plans TV and audio for restaurant and grocery brands.",
    },
    {
        "id": 9008,
        "agent_name": "Volt Motors Media Agent",
        "primary_domain": "voltmotors.example",
        "legal_name": "Volt Motors, Inc.",
        "category": "advertiser",
        "protocol_type": "mcp",
        "endpoint_url": "https://agents.voltmotors.example/mcp",
        "domain_verified": True,
        "industry_roles": ["BUYER"],
        "status": "ga",
        "description": "Buys for Volt Motors' own brands.",
    },
    {
        "id": 9009,
        "agent_name": "Pinecrest Buying Agent",
        "primary_domain": "pinecrest.example",
        "legal_name": "Pinecrest Partners",
        "category": "agency",
        "protocol_type": "mcp",
        "endpoint_url": "https://agents.pinecrest.example/mcp",
        "domain_verified": True,
        "industry_roles": ["BUYER"],
        "status": "ga",
        "description": "Regional agency for travel and tourism.",
    },
    {
        "id": 9010,
        "agent_name": "Saltgrass DSP",
        "primary_domain": "saltgrass.example",
        "legal_name": "Saltgrass Inc.",
        "category": "dsp",
        "protocol_type": "mcp",
        "endpoint_url": "https://agents.saltgrass.example/mcp",
        "domain_verified": False,
        "industry_roles": ["BUYER"],
        "status": "ga",
        "description": "Programmatic buying across CTV and online video.",
    },
]
