"""The seller's line items: each one is a record of its own, and proposals name the ones they hold.

    line_items   {line_item_id, version, retired, item}   what is sold and on what terms
    rates        {line_item_id, version, pricing}         its rate card entry: list rate and floor.
                 `years` has the prices set for a year: {"2027": pricing}

* A proposal that has not been sent (a `Template`) stores the ids of its lines. Reading it fills the
  lines in from here, so an edit to a line shows in every proposal that holds it.
* A sent proposal keeps a full copy of its lines (spec §5 has no inheritance), so nothing here
  changes what a buyer was sent.
* Price is written by `reprice` only. `revise` refuses a line whose price differs.
* A line is priced for the year it starts to run, or this year if that has passed. A year with no
  prices of its own uses the last earlier year that has, and before any, `pricing`.
* Stock is counted per line item (`Usage`), however many proposals sell it.
* A proposal may know a line by a local code that is not its id here: two templates written before
  line items had records of their own could both call a line `display`. `aliases` maps
  "template/code" to the id, and is kept after the line leaves the template, because copies already
  sent still use the code.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from ..errors import Conflict, Invalid, NotFound
from ..models import SELECTABLE_FIELDS, Delta, Interval, LineItem, check_line_items, now
from ..storage import SqliteStorage

if TYPE_CHECKING:
    from .catalog import Catalog

LINES, RATES, ALIASES = "line_items", "rates", "line_aliases"
SUFFIX = re.compile(r"-\d+$")

Log = Callable[[str, str, str, dict[str, Any]], Any]


class LineLibrary:
    def __init__(
        self,
        storage: SqliteStorage,
        log: Log,
        clock: Callable[[], datetime] = now,
        catalog: Catalog | None = None,
    ) -> None:
        self.storage = storage
        self.log = log
        self.clock = clock
        self.catalog = catalog

    # --- reading -------------------------------------------------------------

    def record(self, line_id: str) -> dict[str, Any]:
        body = self.storage.get(LINES, line_id)
        if body is None:
            raise NotFound(f"line item {line_id} not found")
        return body

    def records(self, include_retired: bool = False) -> list[dict[str, Any]]:
        return [r for r in self.storage.list(LINES) if include_retired or not r["retired"]]

    def get(self, line_id: str, window: Interval | None = None, starts: datetime | None = None) -> LineItem:
        """A line with its rate card price filled in: today's, or for a proposal with these dates.
        `starts`: when it runs from, if the proposal has dates of its own."""
        record = self.record(line_id)
        year = self.clock().year
        if starts is not None:
            year = max(year, starts.year)
        elif window is not None:
            start = ((record["item"].get("flight") or {}).get("allowed") or {}).get("start")
            year = max(year, datetime.fromisoformat(start).year if start else window.start.year)
        return LineItem.model_validate(self._body(record, year))

    def _body(self, record: dict[str, Any], year: int) -> dict[str, Any]:
        rate = self.storage.get(RATES, record["line_item_id"]) or {"pricing": []}
        return {**record["item"], "pricing": _in_force(rate, year)[1]}

    def rate_card(self, line_id: str) -> dict[str, dict[str, dict[str, float | None]]]:
        """List rate and floor by year and pricing_id: this year, the next, and any with its own prices."""
        rate, this = self.storage.get(RATES, line_id) or {"pricing": []}, self.clock().year
        years = {this, this + 1, *(int(y) for y in rate.get("years", {}))}
        return {
            str(y): {
                p["pricing_id"]: {"gross_rate": p["gross_rate"], "min_rate": p.get("min_rate")}
                for p in _in_force(rate, y)[1]
            }
            for y in sorted(years)
        }

    def key(self, template_id: str, code: str) -> str:
        """The id here of the line a template, or a copy sent from it, calls `code`."""
        alias = self.storage.get(ALIASES, f"{template_id}/{code}")
        return alias["line_item_id"] if alias else code

    def aliases(self) -> dict[str, str]:
        return {a["at"]: a["line_item_id"] for a in self.storage.list(ALIASES)}

    # --- writing -------------------------------------------------------------

    def create(self, line: LineItem, actor: str) -> str:
        """Add a line. Its price starts its rate card entry. Returns its id, which gets a number when
        another line already has it."""
        line = self._checked(line)
        with self.storage.transaction():
            line_id = self.free_id(line.line_item_id)
            at = self.clock().isoformat()
            item = _dump(line, line_id)
            pricing = item.pop("pricing")
            self.storage.put(
                LINES,
                line_id,
                {
                    "line_item_id": line_id,
                    "version": 1,
                    "retired": False,
                    "created_at": at,
                    "updated_at": at,
                    "item": item,
                },
            )
            self.storage.put(RATES, line_id, {"line_item_id": line_id, "version": 1, "pricing": pricing})
            self.log(line_id, "line_item.added", actor, {"name": line.name})
        return line_id

    def revise(self, line_id: str, line: LineItem, actor: str) -> LineItem:
        """Change a line's terms, for every proposal that holds it. Copies already sent keep theirs."""
        record, current = self.record(line_id), self.get(line_id)
        if record["retired"]:
            raise Conflict(f"line item {line_id} is retired")
        line = line.model_copy(update={"line_item_id": line_id})
        if [_price(p) for p in line.pricing] != [_price(p) for p in current.pricing]:
            raise Invalid("price is set on the rate card, not on the line item", reason="price_on_rate_card")
        if line.channel != current.channel:
            raise Invalid("a line item's channel cannot change; add a new line item")
        line = self._checked(line, line_id)
        item = _dump(line, line_id)
        item.pop("pricing")
        if item == record["item"]:
            return current
        self._save(record, item, actor)
        return self.get(line_id)

    def _save(self, record: dict[str, Any], item: dict[str, Any], actor: str) -> None:
        version = record["version"] + 1
        with self.storage.transaction():
            self.storage.put(
                LINES,
                record["line_item_id"],
                {**record, "version": version, "updated_at": self.clock().isoformat(), "item": item},
            )
            self.log(record["line_item_id"], "line_item.revised", actor, {"version": version})

    def reprice(
        self,
        line_id: str,
        prices: dict[str, dict[str, float | None]],
        actor: str,
        options: dict[str, dict[str, dict[str, Any] | None]] | None = None,
        year: int | None = None,
    ) -> LineItem:
        """Set list rates and floors by pricing_id, and what each of the line's own options adds. The
        prices are for `year` and the later ones without their own, or change the ones in force now."""
        record = self.record(line_id)
        rate = self.storage.get(RATES, line_id) or {"version": 0, "pricing": []}
        at, was = _in_force(rate, year or self.clock().year)
        body = {**record["item"], "pricing": [dict(p) for p in was]}
        unknown = sorted(set(prices) - {p["pricing_id"] for p in body["pricing"]})
        if unknown:
            raise Invalid(f"{line_id} has no price {', '.join(unknown)}")
        for p in body["pricing"]:
            p |= {k: v for k, v in prices.get(p["pricing_id"], {}).items() if k in ("gross_rate", "min_rate")}
            if p.get("min_rate") is not None and p["gross_rate"] < p["min_rate"]:
                raise Invalid(f"the rate cannot be below its floor of {p['min_rate']:,.2f}")
        try:
            line = LineItem.model_validate(body)
        except ValidationError as exc:
            raise Invalid("; ".join(e["msg"] for e in exc.errors())) from exc
        for field, deltas in (options or {}).items():
            sel = line.selectable(field) if field in SELECTABLE_FIELDS else None
            if sel is None:
                raise Invalid(f"{line_id} has no options for {field}")
            pricing = {**sel.pricing, **{k: Delta.model_validate(d) for k, d in deltas.items() if d}}
            pricing = {k: v for k, v in pricing.items() if deltas.get(k, True)}
            line = line.with_field(field, sel.model_copy(update={"pricing": pricing}))
        line = self._checked(line, line_id)
        item = _dump(line, line_id)
        pricing = item.pop("pricing")
        with self.storage.transaction():
            if item != record["item"]:
                self._save(record, item, actor)
            if pricing != was:
                version, key = rate["version"] + 1, str(year) if year else at
                new = {"years": {**rate.get("years", {}), key: pricing}} if key else {"pricing": pricing}
                self.storage.put(RATES, line_id, {**rate, "line_item_id": line_id, "version": version, **new})
                data = {"version": version, "prices": prices, **({"year": int(key)} if key else {})}
                self.log(line_id, "line_item.repriced", actor, data)
        return self.get(line_id)

    def duplicate(self, line_id: str, actor: str, name: str | None = None) -> str:
        """A copy to change for one buyer or deal. It sells the same inventory, so it shares the stock."""
        line = self.get(line_id)
        with self.storage.transaction():
            made = self.create(
                line.model_copy(
                    update={
                        "name": name or f"{line.name} (copy)",
                        "capacity_pool": line.capacity_pool or line_id,
                    }
                ),
                actor,
            )
            rate = self.storage.get(RATES, line_id) or {}
            self.storage.put(RATES, made, {**rate, "line_item_id": made, "version": 1})
        return made

    def set_retired(self, line_id: str, retired: bool, actor: str) -> None:
        record = self.record(line_id)
        with self.storage.transaction():
            self.storage.put(
                LINES, line_id, {**record, "retired": retired, "updated_at": self.clock().isoformat()}
            )
            self.log(line_id, "line_item.retired" if retired else "line_item.restored", actor, {})

    def move_catalog(self, catalog: str, was: int, version: int, actor: str) -> list[str]:
        """Point the lines on one version of a catalog at another. Returns the ids of those it moved."""
        moved = []
        with self.storage.transaction():
            for record in self.records():
                line = self.get(record["line_item_id"])
                fields = [
                    f
                    for f in SELECTABLE_FIELDS
                    if (s := line.selectable(f))
                    and s.available_from
                    and (s.available_from.catalog, s.available_from.version) == (catalog, was)
                ]
                if not fields:
                    continue
                for f in fields:
                    sel = line.selectable(f)
                    assert sel and sel.available_from
                    source = sel.available_from.model_copy(update={"version": version})
                    line = line.with_field(f, sel.model_copy(update={"available_from": source}))
                self.revise(record["line_item_id"], line, actor)
                moved.append(record["line_item_id"])
        return moved

    def alias(self, template_id: str, code: str, line_id: str) -> None:
        at = f"{template_id}/{code}"
        self.storage.put(ALIASES, at, {"at": at, "line_item_id": line_id})

    def free_id(self, wanted: str) -> str:
        if self.storage.get(LINES, wanted) is None:
            return wanted
        stem, n = SUFFIX.sub("", wanted), 2
        while self.storage.get(LINES, f"{stem}-{n}") is not None:
            n += 1
        return f"{stem}-{n}"

    # --- checks --------------------------------------------------------------

    def same(self, line_id: str, line: LineItem, window: Interval | None) -> bool:
        """Whether `line` says what the stored line says, once the template's dates are filled in."""
        try:
            stored = self.get(line_id, window)
        except NotFound:
            return False
        codes = set(line.service.applies_to) if line.service else set()
        return _dump(fit(self._pinned(line), window, codes), line_id) == _dump(
            fit(stored, window, codes), line_id
        )

    def _pinned(self, line: LineItem) -> LineItem:
        return self.catalog.pin(line)[0] if self.catalog else line

    def _checked(self, line: LineItem, line_id: str | None = None) -> LineItem:
        if self.catalog:
            line, problems = self.catalog.pin(line)
            if problems:
                raise Invalid("catalog collections do not resolve", problems=problems)
        elif any((s := line.selectable(f)) and s.available_from for f in SELECTABLE_FIELDS):
            raise Invalid("this store has no catalog for available_from to name")
        # Which lines a service goes with is checked in the proposal that holds them.
        others = [line.model_copy(update={"line_item_id": x}) for x in applies_to(line)]
        own = f"{line.line_item_id}: "
        problems = [p for p in check_line_items([line, *others]) if p.startswith(own)]
        if problems:
            raise Invalid("line items do not follow spec §5", problems=list(dict.fromkeys(problems)))
        self._check_pool(line, line_id)
        return line

    def _check_pool(self, line: LineItem, line_id: str | None) -> None:
        pool, problem = line.capacity_pool, None
        if not pool:
            return
        owner = self.storage.get(LINES, pool)
        if owner is None:
            problem = f"capacity_pool {pool} is not a line item"
        elif pool == line_id or owner["item"].get("capacity_pool"):
            problem = "capacity_pool must name the line that owns the pool"
        elif line_id and any(r["item"].get("capacity_pool") == line_id for r in self.records(True)):
            problem = "other line items share this line's stock, so it cannot share another's"
        if problem:
            raise Invalid("inventory pools do not resolve", problems=[f"{line.line_item_id}: {problem}"])


def applies_to(line: LineItem) -> list[str]:
    return list(line.service.applies_to) if line.service else []


def fit(line: LineItem, window: Interval | None, codes: set[str]) -> LineItem:
    """A stored line as one proposal holds it: running on the proposal's dates unless the line has its
    own, and a service applying to the lines that came with it."""
    if line.flight is None and window is not None:
        line = LineItem.model_validate(
            {**line.model_dump(mode="json"), "flight": {"allowed": window.model_dump(mode="json")}}
        )
    if line.service:
        kept = [x for x in line.service.applies_to if x in codes]
        line = line.model_copy(update={"service": line.service.model_copy(update={"applies_to": kept})})
    return line


def _in_force(rate: dict[str, Any], year: int) -> tuple[str | None, list[dict[str, Any]]]:
    """The prices for a year, and the year they were set for. None: the ones from before any year's."""
    key = max((y for y in rate.get("years", {}) if int(y) <= year), key=int, default=None)
    return key, rate["years"][key] if key else rate["pricing"]


def _dump(line: LineItem, line_id: str) -> dict[str, Any]:
    return line.model_copy(update={"line_item_id": line_id}).model_dump(mode="json")


def _price(p: Any) -> tuple[Any, ...]:
    return (p.pricing_id, p.cost_method, p.gross_rate, p.min_rate, p.currency)
