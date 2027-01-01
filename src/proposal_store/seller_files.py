"""Checks the seller against the public files the industry already keeps: each website's ads.txt, and
each ad system's sellers.json (spec §4.1.4 and §5.2.1).

Three answers. **yes**: a file agrees. **no**: a file was read and leaves the seller out. **unknown**: it
can't be told, because a file is missing, can't be read, or doesn't say. The spec calls that unverifiable,
not invalid, so only a "no" stops a proposal from being listed on a marketplace.

The store only reads. It asks for one fixed path on a domain, over https, never at a private address.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import BaseModel, Field

from .core.supply import account
from .core.wire import DEALS
from .errors import StoreError
from .models import LineItem, Route, RouteNode
from .passport import DOMAIN

if TYPE_CHECKING:
    from .store import ProposalStore

FILES = "seller_files"
KEEP, RETRY = timedelta(hours=24), timedelta(minutes=15)
ADS_TXT_MAX, SELLERS_MAX, ENTRY_MAX = 5_000_000, 300_000_000, 1_000_000  # characters
ADS_TXT_SECONDS, SELLERS_SECONDS = 15, 90  # the largest sellers.json files are over 100 MB
AT_ONCE, MOST_SITES, HOPS = 10, 200, 5
USER_AGENT = "openproposal-proposal-store/0.1"
# Google publishes its file here, not at google.com.
SELLERS_AT = {"google.com": "realtimebidding.google.com"}
# Google publishes its file here, not at google.com.
SELLERS_AT = {"google.com": "realtimebidding.google.com"}
SELLERS = re.compile(r'"sellers"\s*:\s*\[')

Answer = Literal["yes", "no", "unknown"]


class Check(BaseModel):
    answer: Answer
    why: str = ""


class Site(BaseModel):
    """A website the seller sells, and by what right it says it does."""

    domain: str
    name: str
    relationship: str
    app: bool = False


class Unreadable(Exception):
    """Why a file says nothing. `missing`: the site answered that it has none."""

    def __init__(self, why: str, missing: bool = False) -> None:
        super().__init__(why)
        self.why, self.missing = why, missing


class AdsTxt(BaseModel):
    """What the store uses of an ads.txt file: who may sell, and who owns and manages the site."""

    accounts: dict[str, str] = Field(
        default_factory=dict, description='"ad system/account": DIRECT, RESELLER'
    )
    owner: str | None = None
    managers: list[str] = Field(default_factory=list)

    @classmethod
    def parse(cls, text: str) -> AdsTxt:
        out = cls()
        for raw in text.lstrip("\ufeff").splitlines():
            line = raw.split("#")[0].strip()
            name, eq, value = line.partition("=")
            if eq and "," not in name:
                value = value.split(",")[0].split(";")[0].strip().lower()  # MANAGERDOMAIN can add a country
                if name.strip().upper() == "OWNERDOMAIN" and value:
                    out.owner = out.owner or value
                elif name.strip().upper() == "MANAGERDOMAIN" and value:
                    out.managers.append(value)
                continue
            parts = [p.strip() for p in line.split(";")[0].split(",")]
            if len(parts) >= 3 and parts[2].upper() in ("DIRECT", "RESELLER"):
                key = f"{parts[0].lower()}/{parts[1]}"
                if out.accounts.get(key) != "DIRECT":  # it may be listed as both
                    out.accounts[key] = parts[2].upper()
        return out


def same_company(a: str, b: str) -> bool:
    return a == b or a.endswith(f".{b}") or b.endswith(f".{a}")


class SellerFiles:
    def __init__(self, store: ProposalStore, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.store, self.storage = store, store.storage
        self.transport = transport  # tests answer for the web; then no address is looked up either
        self._slots = asyncio.Semaphore(AT_ONCE)

    @property
    def seller(self) -> str:
        return self.store.settings.seller_domain.strip().lower()

    # --- what there is to check --------------------------------------------------------

    def sites(self, lines: list[LineItem], reader: str | None = None) -> list[Site]:
        """The websites and apps these lines can run on, including every one this buyer or marketplace
        could pick. With no `reader`, every one anyone could."""
        found: dict[tuple[str, str], Site] = {}
        for line in lines:
            sel = line.selectable("properties")
            options = list(sel.available) if sel else []
            if sel and sel.available_from and self.store.book.catalog:
                source = sel.available_from
                options += self.store.book.catalog.get(source.catalog, source.version).seen_by(reader)
            for p in options:
                ids = p.get("ids") or [] if isinstance(p, dict) else []
                domains = [i["value"].strip().lower() for i in ids if i.get("type") == "domain"]
                apps = [i["value"] for i in ids if i.get("type") == "app"] if not domains else []
                for value in [*domains, *apps]:
                    relation = p.get("seller_relationship") or "owner"
                    site = Site(
                        domain=value, name=p.get("name") or value, relationship=relation, app=bool(apps)
                    )
                    found.setdefault((value, relation), site)
        return list(found.values())[:MOST_SITES]

    def _selling(self) -> list[LineItem]:
        now = self.store.clock()
        on_sale = (t for t in self.store.book.templates() if not t.retired and t.valid_until > now)
        return [li for t in on_sale for li in t.line_items]

    def _carried(self, line: LineItem, connection_id: str) -> bool:
        """Whether a deal for this line would be sent to the connection."""
        sel = line.selectable("transaction_mechanism")
        options = [o if isinstance(o, str) else o.get("id") for o in sel.available] if sel else []
        if not any(o in DEALS for o in options):
            return False
        try:
            books = self.store.connections.for_line(line.channel, line.execution_connection)
        except StoreError:  # the system it is pinned to is off
            books = None
        follows = [c.connection_id for c in self.store.connections.active() if c.every_order]
        return connection_id in follows or bool(books and books.connection_id == connection_id)

    def accounts(self) -> list[dict[str, Any]]:
        """Each marketplace and exchange the seller uses, with its account there, if one is on record."""
        out: list[dict[str, Any]] = []
        selling = self._selling()
        for r in self.store.distribution.routes():
            if r.active:
                listed = [
                    li
                    for p in self.store.book.proposals()
                    if p.audience.kind == "route" and p.audience.id == r.route_id and p.stage == "open"
                    for li in p.line_items
                ]
                node = _first(r)
                out.append(
                    {"kind": "marketplace", "id": r.route_id, "name": r.name, "node": node, "lines": listed}
                )
        for c in self.store.connections.active():
            kind = self.store.connections.types.get(c.type)
            if kind and kind.asi:
                carried = [li for li in selling if self._carried(li, c.connection_id)]
                node = account(self.store, c.connection_id) or RouteNode(domain=kind.asi, role="reseller")
                out.append(
                    {
                        "kind": "connection",
                        "id": c.connection_id,
                        "name": c.name,
                        "node": node,
                        "lines": carried,
                    }
                )
        return out

    # --- the answers -------------------------------------------------------------------------

    async def overview(self, read: bool = False, again: bool = False) -> dict[str, Any]:
        """Every account and website with what the files say. Without `read`, only what is already saved:
        `waiting` is then whether some file is still to be read, or read again."""
        sites, accounts = self.sites(self._selling()), self.accounts()
        reader = _Reader(self, read, again)
        sold = [{s.domain for s in self.sites(a["lines"])} for a in accounts]
        nodes: list[RouteNode | None] = [a["node"] for a in accounts]
        in_sellers = await asyncio.gather(*(self._in_sellers(reader, n) for n in nodes))
        rows = await asyncio.gather(*(self._site(reader, s, nodes) for s in sites))
        return {
            "most_sites": MOST_SITES,
            "seller_domain": self.seller or None,
            "waiting": reader.missed,
            "accounts": [
                {
                    **{k: a[k] for k in ("kind", "id", "name")},
                    "asi": n.asi or n.domain if n else None,
                    "sid": n.sid if n else None,
                    "sellers_json": check.model_dump(),
                }
                for a, n, check in zip(accounts, nodes, in_sellers, strict=True)
            ],
            "sites": [
                {
                    **s.model_dump(),
                    "owner": row[0].model_dump(),
                    "accounts": [
                        {**c.model_dump(), "sold": s.domain in there}
                        for c, there in zip(row[1:], sold, strict=True)
                    ],
                }
                for s, row in zip(sites, rows, strict=True)
            ],
        }

    async def against(self, route: Route, lines: list[LineItem]) -> list[str]:
        """Why this marketplace's buyers would refuse these lines: a file that was read and leaves the
        seller's account there out. Nothing when no account is on record, or a file can't be read."""
        node = _first(route)
        if node is None or not node.sid:
            return []
        reader = _Reader(self, read=True)
        checks = [
            self._in_sellers(reader, node),
            *(self._listed(reader, s, node) for s in self.sites(lines, route.route_id)),
        ]
        found = [c.why for c in await asyncio.gather(*checks) if c.answer == "no"]
        return [*found[:3], f"and {len(found) - 3} more"] if len(found) > 3 else found

    async def _site(self, reader: _Reader, site: Site, nodes: list[RouteNode | None]) -> list[Check]:
        listed = (self._listed(reader, site, n) for n in nodes)
        return list(await asyncio.gather(self._owner(reader, site), *listed))

    async def _in_sellers(self, reader: _Reader, node: RouteNode | None) -> Check:
        """Whether the ad system's sellers.json lists the account, and says it is this seller's."""
        if node is None or not node.asi or not node.sid:
            return Check(answer="unknown", why="Add your seller ID")
        try:
            entry = await reader.seller(node.asi.lower(), node.sid)
        except Unreadable as exc:
            return Check(answer="unknown", why=exc.why)
        if entry is None:
            return Check(answer="no", why=f"{node.asi}/sellers.json doesn't list {node.sid}")
        if str(entry.get("is_confidential") or 0) == "1" or not entry.get("domain"):
            return Check(answer="unknown", why="Listed, but without a name")
        listed = str(entry["domain"]).strip().lower().removeprefix("www.")
        if not self.seller:
            return Check(answer="unknown", why=f"Listed as {listed}. Your own domain isn't set")
        if not same_company(listed, self.seller):
            return Check(answer="unknown", why=f"Listed as {listed}, not {self.seller}")
        return Check(answer="yes")

    async def _listed(self, reader: _Reader, site: Site, node: RouteNode | None) -> Check:
        """Whether the site's ads.txt lets this account sell it."""
        if node is None or not node.asi or not node.sid:
            return Check(answer="unknown", why="Add your seller ID")
        if site.app:
            return Check(answer="unknown", why="Apps aren't checked")
        try:
            ads = await reader.ads_txt(site.domain)
        except Unreadable as exc:
            return Check(answer="unknown", why=exc.why)
        said = ads.accounts.get(f"{node.asi.lower()}/{node.sid}")
        if said is None:
            return Check(answer="no", why=f"{site.domain}/ads.txt doesn't list {node.asi}, {node.sid}")
        if said == "RESELLER" and site.relationship != "reseller":
            return Check(answer="unknown", why="Listed as a reseller")
        return Check(answer="yes")

    async def _owner(self, reader: _Reader, site: Site) -> Check:
        """Whether the seller's own right to the site, apart from any ad system, can be seen."""
        if not self.seller:
            return Check(answer="unknown", why="Your own domain isn't set")
        if site.app:
            return Check(answer="unknown", why="Apps aren't checked")
        if same_company(site.domain, self.seller):
            return Check(answer="yes")
        try:
            ads = await reader.ads_txt(site.domain)
        except Unreadable as exc:
            return Check(answer="unknown", why=exc.why)
        if ads.owner and same_company(ads.owner, self.seller):
            return Check(answer="yes")
        if site.relationship == "owner":
            other = (
                f"ads.txt names {ads.owner} as the owner" if ads.owner else "ads.txt doesn't name an owner"
            )
            return Check(answer="unknown", why=other)
        if any(same_company(m, self.seller) for m in ads.managers):
            return Check(answer="yes")
        if any(key.split("/")[0] == self.seller for key in ads.accounts):
            return Check(answer="yes")
        return Check(answer="unknown", why="ads.txt doesn't name you")

    # --- reading ------------------------------------------------------------------------------

    async def _fetch_ads_txt(self, domain: str) -> dict[str, Any]:
        """A site's file, or its parent's: news.example.com is covered by example.com/ads.txt."""
        at = domain
        while True:
            try:
                async with asyncio.timeout(ADS_TXT_SECONDS):
                    text = "".join([part async for part in self._open(at, "ads.txt", ADS_TXT_MAX)])
                return AdsTxt.parse(text).model_dump()
            except Unreadable as exc:
                at = at.partition(".")[2]
                if not exc.missing or "." not in at:
                    raise

    async def _fetch_seller(self, asi: str, sid: str) -> dict[str, Any] | None:
        """One entry of a sellers.json, read as it arrives so the whole file is never held."""
        async with asyncio.timeout(SELLERS_SECONDS):
            buffer, inside, decoder = "", False, json.JSONDecoder()
            async for part in self._open(SELLERS_AT.get(asi, asi), "sellers.json", SELLERS_MAX):
                buffer += part
                if not inside:
                    start = SELLERS.search(buffer)
                    if not start:
                        if len(buffer) > ENTRY_MAX:
                            break
                        continue
                    buffer, inside = buffer[start.end() :], True
                at = 0
                while True:
                    while at < len(buffer) and buffer[at] in " \t\r\n,":
                        at += 1
                    if at < len(buffer) and buffer[at] == "]":
                        return None
                    try:
                        entry, at = decoder.raw_decode(buffer, at)
                    except ValueError:  # the rest of it is still to come
                        break
                    if isinstance(entry, dict) and str(entry.get("seller_id", "")).strip() == sid:
                        return {k: entry.get(k) for k in ("domain", "name", "seller_type", "is_confidential")}
                buffer = buffer[at:]
                if len(buffer) > ENTRY_MAX:
                    break
                await asyncio.sleep(0)  # a large file must not hold up everyone else
        raise Unreadable(f"{asi}/sellers.json isn't in the right form")

    async def _open(self, domain: str, name: str, most: int) -> AsyncIterator[str]:
        """The text of https://domain/name as it arrives. It may be sent on inside the site, and once to
        another one, as the ads.txt rules allow."""
        where, url, left = f"{domain}/{name}", f"https://{domain}/{name}", 1
        agent = {"user-agent": USER_AGENT, "accept": "text/plain, application/json;q=0.9, */*;q=0.5"}
        async with httpx.AsyncClient(transport=self.transport, timeout=10, headers=agent) as web:
            for _ in range(HOPS):
                host = (urlsplit(url).hostname or "").lower()
                await self._public(url, host, where)
                async with web.stream("GET", url) as r:
                    if r.is_redirect:
                        url = urljoin(url, r.headers.get("location", ""))
                        url = re.sub(r"^http://", "https://", url)  # some still name the old address
                        url = re.sub(r"^http://", "https://", url)  # some still name the old address
                        to = (urlsplit(url).hostname or "").lower()
                        left -= not same_company(to, host)
                        if left < 0:
                            raise Unreadable(f"{where} is sent on to another site twice")
                        continue
                    if r.status_code in (404, 410):
                        raise Unreadable(f"{where} doesn't exist", missing=True)
                    if r.status_code != 200:
                        raise Unreadable(f"{where} answered {r.status_code}")
                    if "html" in r.headers.get("content-type", ""):
                        raise Unreadable(f"{where} is a web page, not the file", missing=True)
                    size = 0
                    async for part in r.aiter_text():
                        size += len(part)
                        if size > most:
                            raise Unreadable(f"{where} is too long")
                        yield part
                    return
        raise Unreadable(f"{where} is sent on too many times")

    async def _public(self, url: str, host: str, where: str) -> None:
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.port not in (None, 443) or not re.fullmatch(DOMAIN, host):
            raise Unreadable(f"{where} isn't at a public https address")
        if self.transport is not None:
            return
        try:
            found = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except OSError:
            raise Unreadable(f"{host} can't be found") from None
        if not all(ipaddress.ip_address(a[4][0]).is_global for a in found):
            raise Unreadable(f"{where} isn't at a public https address")


class _Reader:
    """Saved answers, and new ones when asked for. One file is read once, however many checks need it."""

    def __init__(self, files: SellerFiles, read: bool, again: bool = False) -> None:
        self.files, self.read, self.again, self.missed = files, read, again, False
        self._now: dict[str, asyncio.Task[dict[str, Any]]] = {}

    async def ads_txt(self, domain: str) -> AdsTxt:
        body = await self._get(f"{domain}/ads.txt", lambda: self.files._fetch_ads_txt(domain))
        return AdsTxt.model_validate(body)

    async def seller(self, asi: str, sid: str) -> dict[str, Any] | None:
        found: dict[str, Any] | None = await self._get(
            f"{asi}/sellers.json#{sid}", lambda: self.files._fetch_seller(asi, sid)
        )
        return found

    async def _get(self, key: str, fetch: Callable[[], Any]) -> Any:
        saved = self.files.storage.get(FILES, key)
        fresh = False
        if saved:
            age = self.files.store.clock() - datetime.fromisoformat(saved["at"])
            fresh = age < (RETRY if saved.get("why") else KEEP)
        if not fresh or self.again:
            if self.read:
                if key not in self._now:
                    self._now[key] = asyncio.create_task(self._fetch(key, fetch))
                saved = await self._now[key]
            else:
                self.missed = self.missed or not fresh
        if saved is None:
            raise Unreadable("Not checked yet")
        if saved.get("why"):
            raise Unreadable(saved["why"])
        return saved["body"]

    async def _fetch(self, key: str, fetch: Callable[[], Any]) -> dict[str, Any]:
        where = key.split("#")[0]
        async with self.files._slots:
            try:
                saved = {"body": await fetch()}
            except Unreadable as exc:
                saved = {"why": exc.why}
            except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError):
                saved = {"why": f"{where} can't be reached"}
        saved["at"] = self.files.store.clock().isoformat()
        self.files.storage.put(FILES, key, saved)
        return saved


def _first(route: Route) -> RouteNode | None:
    """The company the seller has its account with: the first one on the route, seller side first."""
    return route.nodes[0] if route.nodes else None
