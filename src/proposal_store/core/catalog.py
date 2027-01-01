"""Seller catalog: the collections a selectable field's options come from (spec §2.2).

    available_from: { catalog: "examplepub/audiences", version: 3, count: 1240 }

* A collection is a named list of entries, such as every audience a publisher sells. A line names
  one at a pinned version instead of listing it, beside any featured entries in `available`.
* A collection version never changes once written. `publish` adds the next version, and so does
  `put`, which adds or replaces one entry.
* A buyer searches the collection for one line of its own proposal and picks by entry id.
* Picks are written out in full with `source: {catalog, version}` before the buyer commits, so the
  agreed record needs no lookup: `select` publishes them as the proposal's next version, and a
  commitment to a pick that version only names by id is refused.
* Entries may hold seller-side keys (PRIVATE) that no buyer sees: the ad server's audience id,
  `buyers` (the buyer or route ids that may see the entry; none means all) and `buyer_pricing`
  (a price for one of them).

Records saved before 1.0 may hold `{"catalog_ref": "ns/collection/entry@2"}` in place of an option.
1.0 removed it; `resolve` puts the entry's value in its place, and nothing writes one.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from ..errors import Invalid, NotFound
from ..models import SELECTABLE_FIELDS, AvailableFrom, Delta, LineItem, Proposal, Selectable, now
from ..storage import SqliteStorage

COLLECTIONS = "collections"
INFO = "catalog_info"  # what a catalog keeps across its versions: where its entries come from
LEGACY = "catalog"  # per-entry records from before 1.0, read only
PRIVATE = ("activation", "buyers", "buyer_pricing")
PART = re.compile(r"[^/@\s]+")


class Collection(BaseModel):
    catalog: str = Field(description="namespace/collection, e.g. examplepub/audiences.")
    version: int
    entries: list[dict[str, Any]]
    pricing: dict[str, Delta] = Field(
        default_factory=dict, description="Price change per entry id. A price on the line itself wins."
    )
    created_at: datetime = Field(default_factory=now)

    @property
    def key(self) -> str:
        return f"{self.catalog}@{self.version}"

    @property
    def source(self) -> dict[str, Any]:
        return {"catalog": self.catalog, "version": self.version}

    def entry(self, entry_id: str) -> dict[str, Any] | None:
        return next((e for e in self.entries if e["id"] == entry_id), None)

    def seen_by(self, reader: str | None) -> list[dict[str, Any]]:
        """The entries one buyer or route may see; None is the seller, who sees them all."""
        return [e for e in self.entries if _allowed(e, reader)]

    def price(self, entry: dict[str, Any], reader: str | None) -> Delta | None:
        """What an entry adds to the rate: this buyer's own price, or the collection's."""
        own = (entry.get("buyer_pricing") or {}).get(reader)
        return Delta.model_validate(own) if own else self.pricing.get(entry["id"])


def _allowed(entry: dict[str, Any], reader: str | None) -> bool:
    return reader is None or not entry.get("buyers") or reader in entry["buyers"]


def public(entry: Any) -> Any:
    """An option as a buyer reads it."""
    return {k: v for k, v in entry.items() if k not in PRIVATE} if isinstance(entry, dict) else entry


class Catalog:
    def __init__(
        self, storage: SqliteStorage, namespace: Callable[[], str], clock: Callable[[], datetime] = now
    ) -> None:
        self.storage = storage
        self._namespace = namespace
        self.clock = clock
        self._import_legacy()

    @property
    def namespace(self) -> str:
        """The seller's own namespace, from its registry id (reg:harborstreet-media -> harborstreet-media)."""
        return self._namespace()

    def name(self, collection: str, namespace: str | None = None) -> str:
        """ "audiences" as "harborstreet-media/audiences"; a full name passes through."""
        parts = collection.split("/") if "/" in collection else [namespace or self.namespace, collection]
        if len(parts) != 2 or not all(PART.fullmatch(p) for p in parts):
            raise Invalid(f"a catalog is named namespace/collection, not {collection!r}")
        return "/".join(parts)

    # --- writing -------------------------------------------------------------

    def publish(
        self,
        collection: str,
        entries: list[dict[str, Any]],
        pricing: dict[str, Any] | None = None,
        namespace: str | None = None,
    ) -> Collection:
        """Add the next version of a collection. Earlier versions stay exactly as they were."""
        catalog = self.name(collection, namespace)
        ids = [e.get("id") if isinstance(e, dict) else None for e in entries]
        if not entries or not all(isinstance(i, str) and i for i in ids):
            raise Invalid("a collection is a list of entries, each an object with an id")
        twice = sorted({i for i in ids if ids.count(i) > 1})
        if twice:
            raise Invalid(f"entry ids must be unique in a collection: {', '.join(map(str, twice))}")
        problems = [p for e in entries for p in _entry_problems(e)]
        if problems:
            raise Invalid("some entries are not valid", problems=problems)
        unknown = sorted(set(pricing or {}) - set(ids))
        if unknown:
            raise Invalid(f"pricing names entries that are not in the collection: {', '.join(unknown)}")
        with self.storage.transaction():
            last = max((c.version for c in self.versions(catalog)), default=0)
            made = Collection(
                catalog=catalog,
                version=last + 1,
                entries=entries,
                pricing=pricing or {},
                created_at=self.clock(),
            )
            if not self.storage.insert(COLLECTIONS, made.key, made.model_dump(mode="json")):
                raise Invalid(f"{made.key} already exists")
        return made

    def put(
        self,
        collection: str,
        entry_id: str,
        value: dict[str, Any],
        price: dict[str, Any] | None = None,
        namespace: str | None = None,
    ) -> Collection:
        """Add or replace one entry, as the next version of its collection."""
        if not isinstance(value, dict):
            raise Invalid("an entry's value is an object")
        value = {"id": entry_id, **value}
        catalog = self.name(collection, namespace)
        with self.storage.transaction():
            last = next(iter(reversed(self.versions(catalog))), None)
            entries = list(last.entries) if last else []
            pricing: dict[str, Any] = {k: v.model_dump() for k, v in last.pricing.items()} if last else {}
            at = next((i for i, e in enumerate(entries) if e["id"] == value["id"]), None)
            if at is None:
                entries.append(value)
            else:
                entries[at] = value
            if price is not None:
                pricing[value["id"]] = price
            return self.publish(catalog, entries, pricing)

    def reprice(self, catalog: str, pricing: dict[str, dict[str, Any] | None]) -> Collection:
        """Change what picking an entry adds to the rate, as the next version. None makes it included."""
        last = self.get(catalog)
        prices = {k: v.model_dump() for k, v in last.pricing.items()} | pricing
        return self.publish(last.catalog, last.entries, {k: v for k, v in prices.items() if v})

    def origin(self, catalog: str) -> str | None:
        """Where the seller says a catalog's entries come from, such as "Google Ad Manager"."""
        return (self.storage.get(INFO, catalog) or {}).get("origin")

    def set_origin(self, catalog: str, origin: str | None) -> None:
        self.storage.put(INFO, self.get(catalog).catalog, {"origin": origin or None})

    # --- reading -------------------------------------------------------------

    def versions(self, catalog: str) -> list[Collection]:
        return [c for c in self._all() if c.catalog == catalog]

    def _all(self) -> list[Collection]:
        found = [Collection.model_validate(b) for b in self.storage.list(COLLECTIONS)]
        return sorted(found, key=lambda c: (c.catalog, c.version))

    def collections(self) -> list[Collection]:
        """The latest version of each collection."""
        return list({c.catalog: c for c in self._all()}.values())

    def get(self, catalog: str, version: int | None = None) -> Collection:
        catalog = self.name(catalog)
        if version is None:
            found = next(iter(reversed(self.versions(catalog))), None)
        else:
            body = self.storage.get(COLLECTIONS, f"{catalog}@{version}")
            found = Collection.model_validate(body) if body else None
        if found is None:
            at = f" version {version}" if version is not None else ""
            raise NotFound(f"catalog {catalog}{at} not found")
        return found

    def search(
        self,
        collection: Collection,
        q: str | None = None,
        taxonomy_id: str | None = None,
        provenance: str | None = None,
        min_scale: int | None = None,
        offset: int = 0,
        limit: int = 50,
        reader: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """§2.2: by taxonomy id, provenance and scale, plus words in the name or id. Returns a page
        and how many entries match."""
        words = (q or "").lower().split()

        def fits(e: dict[str, Any]) -> bool:
            text = f"{e['id']} {e.get('name', '')}".lower()
            return (
                all(w in text for w in words)
                and (taxonomy_id is None or taxonomy_id in _taxonomy_ids(e))
                and (provenance is None or e.get("provenance") == provenance)
                and (min_scale is None or (e.get("addressable_scale") or 0) >= min_scale)
            )

        found = [e for e in collection.seen_by(reader) if fits(e)]
        return found[offset : offset + limit], len(found)

    # --- on a line -----------------------------------------------------------

    def pin(self, line: LineItem) -> tuple[LineItem, list[str]]:
        """A line as it is shelved: each collection it names exists, its count is filled in, and what
        the line includes or prices is in it."""
        line, problems = self.resolve_line(line), []
        for field, sel in _collected(line):
            assert sel.available_from is not None
            try:
                found = self.get(sel.available_from.catalog, sel.available_from.version)
            except (Invalid, NotFound) as exc:
                problems.append(f"{line.line_item_id}: {field}: {exc.message}")
                continue
            listed = {_id(o) for o in sel.available} | {e["id"] for e in found.entries}
            unknown = [x for x in dict.fromkeys([*sel.included, *sel.pricing]) if x not in listed]
            if unknown:
                problems.append(f"{line.line_item_id}: {field}: {', '.join(unknown)} not in {found.key}")
            limited = [x for x in listed if x in {*sel.included, *(_id(o) for o in sel.available)}]
            limited = sorted(x for x in limited if (found.entry(x) or {}).get("buyers"))
            if limited:  # every buyer reads what is on the line, so it cannot show what only some may see
                problems.append(f"{line.line_item_id}: {field}: {', '.join(limited)} is for some buyers only")
            source = AvailableFrom(**found.source, count=len(found.entries))
            line = line.with_field(field, sel.model_copy(update={"available_from": source}))
        return line, problems

    def for_reader(self, line: LineItem, reader: str) -> LineItem:
        """A line as it is issued: its count is the entries this buyer or route can search. The version
        is pinned, so the count stays true, and it is the one the record_digest covers."""
        for field, sel in _collected(line):
            assert sel.available_from is not None
            found = self.get(sel.available_from.catalog, sel.available_from.version)
            source = sel.available_from.model_copy(update={"count": len(found.seen_by(reader))})
            line = line.with_field(field, sel.model_copy(update={"available_from": source}))
        return line

    def offering(self, line: LineItem, field: str, ids: list[str], reader: str) -> LineItem:
        """The line with only these options to pick from, written out in full, beside what it includes."""
        sel = line.selectable(field)
        if sel is None:
            raise Invalid(f"{line.name} has no {field} to choose from")
        out = self.write_out(line, {field: ids}, reader).selectable(field)
        assert out is not None
        keep = dict.fromkeys([*sel.included, *ids])
        available = [o for o in out.available if _id(o) in keep]
        if unknown := sorted(set(ids) - {_id(o) for o in available}):
            raise Invalid(f"{line.name} does not offer {', '.join(unknown)}")
        if not available:
            raise Invalid(f"choose at least one of the {field} on {line.name}")
        pricing = {k: v for k, v in out.pricing.items() if k in keep}
        update = {"available_from": None, "available": available, "pricing": pricing}
        return line.with_field(field, out.model_copy(update=update))

    def unwritten(self, line: LineItem, picks: dict[str, list[str]] | None = None) -> list[str]:
        """The picks this line still only names by id. What it includes is the seller's, and is always
        shown in full."""
        return [
            oid
            for field, sel in _collected(line)
            for oid in dict.fromkeys((picks or {}).get(field, sel.chosen))
            if oid not in sel.included and oid not in {_id(o) for o in sel.available}
        ]

    def write_out(
        self, line: LineItem, picks: dict[str, list[str]] | None = None, reader: str | None = None
    ) -> LineItem:
        """The line with its included entries, and any picked ones, written out beside the featured
        options, each with the collection it came from and its price. A pick this reader may not see is
        left out, so it is refused like any other unknown option."""
        line = self.resolve_line(line)
        for field, sel in _collected(line):
            assert sel.available_from is not None
            found = self.get(sel.available_from.catalog, sel.available_from.version)
            have = {_id(o) for o in sel.available}
            wanted = dict.fromkeys([*sel.included, *((picks or {}).get(field) or sel.chosen)])
            added = [e for i in wanted if i not in have and (e := found.entry(i)) and _allowed(e, reader)]
            if not added:
                continue
            pricing = dict(sel.pricing)
            for e in added:
                if (price := found.price(e, reader)) and e["id"] not in sel.included:
                    pricing.setdefault(e["id"], price)
            hidden = ("buyers", "buyer_pricing")  # `activation` stays, for the seller's own targeting
            kept = ({k: v for k, v in e.items() if k not in hidden} for e in added)
            options = [*sel.available, *({**e, "source": found.source} for e in kept)]
            line = line.with_field(field, sel.model_copy(update={"available": options, "pricing": pricing}))
        return line

    def browse(self, proposal: Proposal, line_item_id: str, field: str, **query: Any) -> dict[str, Any]:
        """The collection behind one field of one line, as the buyer it was issued to sees it."""
        line = proposal.line(line_item_id)
        sel = line.selectable(field)
        if sel is None or sel.available_from is None:
            raise NotFound(f"{line_item_id}: {field} does not come from a catalog")
        found = self.get(sel.available_from.catalog, sel.available_from.version)
        reader = proposal.audience.id
        page, total = self.search(found, reader=reader, **query)
        pricing = {e["id"]: p for e in page if (p := found.price(e, reader))} | sel.pricing
        ids = {e["id"] for e in page}
        return {
            **found.source,
            "count": len(found.seen_by(reader)),
            "matches": total,
            "line_item_id": line_item_id,
            "field": field,
            "entries": [public(e) for e in page],
            "included": [i for i in sel.included if i in ids],
            "pricing": {
                k: d.model_dump(exclude_none=True)
                for k, d in pricing.items()
                if k in ids and k not in sel.included
            },
        }

    # --- records from before 1.0 ---------------------------------------------

    def _import_legacy(self) -> None:
        """Entries saved one by one become version 1 of their collection, once."""
        rows = self.storage.list(LEGACY)
        if not rows or self.storage.list(COLLECTIONS):
            return
        latest: dict[str, dict[str, dict[str, Any]]] = {}
        for r in sorted(rows, key=lambda r: r["version"]):
            if isinstance(r["value"], dict):
                group = latest.setdefault(f"{r['namespace']}/{r['collection']}", {})
                group[r["entry_id"]] = {"id": r["entry_id"], **r["value"]}
        for catalog, entries in latest.items():
            self.publish(catalog, list({e["id"]: e for e in entries.values()}.values()))

    def resolve_line(self, line: LineItem) -> LineItem:
        body = line.model_dump(mode="json")
        return LineItem.model_validate(self.resolve(body)) if _has_ref(body) else line

    def resolve(self, value: Any) -> Any:
        """A copy of `value` with every pre-1.0 {"catalog_ref": ...} replaced by the entry's value."""
        if isinstance(value, dict):
            ref = value.get("catalog_ref")
            if isinstance(ref, str):
                body = self.storage.get(LEGACY, ref)
                if body is None:
                    raise Invalid(
                        f"catalog_ref {ref!r} does not resolve; 1.0 names a collection in available_from",
                        problems=[f"{ref} is not in the catalog"],
                    )
                return body["value"]
            return {k: self.resolve(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.resolve(v) for v in value]
        return value


def _collected(line: LineItem) -> Iterable[tuple[str, Selectable]]:
    for field in SELECTABLE_FIELDS:
        sel = line.selectable(field)
        if sel is not None and sel.available_from is not None:
            yield field, sel


def _id(option: Any) -> str:
    return str(option.get("id")) if isinstance(option, dict) else str(option)


def _entry_problems(entry: dict[str, Any]) -> list[str]:
    """Who may see an entry and at what price, where the seller says so."""
    problems = []
    buyers = entry.get("buyers")
    if buyers is not None and not (isinstance(buyers, list) and all(isinstance(b, str) for b in buyers)):
        problems.append(f"{entry['id']}: buyers is a list of buyer or route ids")
    own = entry.get("buyer_pricing")
    try:
        if own is not None:
            {k: Delta.model_validate(v) for k, v in own.items()}
    except (AttributeError, ValueError):
        problems.append(f"{entry['id']}: buyer_pricing gives a price change per buyer or route id")
    if "source" in entry or "catalog_ref" in entry:
        problems.append(f"{entry['id']}: an entry cannot carry source or catalog_ref")
    return problems


def _has_ref(value: Any) -> bool:
    if isinstance(value, dict):
        return "catalog_ref" in value or any(_has_ref(v) for v in value.values())
    return isinstance(value, list) and any(_has_ref(v) for v in value)


def _taxonomy_ids(entry: dict[str, Any]) -> set[str]:
    refs = [entry.get("taxonomy_ref"), *(entry.get("content_categories") or [])]
    return {str(r["id"]) if isinstance(r, dict) else str(r) for r in refs if r}
