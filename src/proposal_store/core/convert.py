"""Moves a store saved before line items had records of their own to the current shape, once.

Before, each template held full copies of its lines, prices included, and price rules named a template.
Every template line becomes a line item, even where two look the same, since merging them would join
their stock. A line whose id is taken gets a new id here and keeps its old code in its own template
(see `library`), so sent proposals, bookings and holds still find it. The records as they were stay in
`before_line_items`.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

from ..models import Template
from ..storage import SqliteStorage
from .library import ALIASES, LINES, RATES, LineLibrary

BEFORE = "before_line_items"
ANY = "*"


def convert(storage: SqliteStorage, clock: Callable[[], datetime]) -> bool:
    old = [t for t in storage.list("templates") if any(isinstance(x, dict) for x in t["line_items"])]
    rules = [r for r in storage.list("floors") if "template_id" in r]
    if not old and not rules:
        return False
    with storage.transaction():
        _lines(storage, old, clock().isoformat())
        _rules(storage, rules)
    return True


def _lines(storage: SqliteStorage, old: list[dict[str, Any]], at: str) -> None:
    library = LineLibrary(storage, lambda *_: None)
    pools: list[tuple[str, str]] = []
    versions: dict[str, int] = {}
    codes: dict[str, list[str]] = {}
    for body in old:
        storage.put(BEFORE, f"templates/{body['template_id']}", body)
        template = Template.model_validate(body)  # reads any earlier shape
        for li in template.line_items:
            line_id = library.free_id(li.line_item_id)
            if line_id != li.line_item_id:
                library.alias(template.template_id, li.line_item_id, line_id)
            item = li.model_dump(mode="json") | {"line_item_id": line_id}
            pricing = item.pop("pricing")
            if li.capacity_pool:
                pools.append((line_id, li.capacity_pool))
            storage.put(
                LINES,
                line_id,
                {
                    "line_item_id": line_id,
                    "version": 1,
                    "retired": template.retired,
                    "created_at": template.created_at.isoformat(),
                    "updated_at": at,
                    "item": item,
                },
            )
            storage.put(RATES, line_id, {"line_item_id": line_id, "version": 1, "pricing": pricing})
        codes[template.template_id] = [li.line_item_id for li in template.line_items]
        versions[template.template_id] = template.version
        saved = template.model_dump(mode="json") | {"line_items": codes[template.template_id]}
        storage.put("templates", template.template_id, saved)
    for line_id, pool in pools:
        record = storage.get(LINES, line_id)
        assert record is not None
        owner = library.key(*pool.split("/", 1)) if "/" in pool else pool
        record["item"]["capacity_pool"] = owner if storage.get(LINES, owner) else None
        storage.put(LINES, line_id, record)
    sent = {e["subject"]: e["data"] for e in _issued(storage)}
    for p in storage.list("proposals"):
        if p["template_id"] not in codes:
            continue
        mine = {li["line_item_id"] for li in p["line_items"]}
        p["template_version"] = (sent.get(p["proposal_id"]) or {}).get("template_version") or versions[
            p["template_id"]
        ]
        p["line_versions"] = dict.fromkeys(sorted(mine), 1)
        p["left_out"] = [c for c in codes[p["template_id"]] if c not in mine]
        storage.put("proposals", p["proposal_id"], p)


def _issued(storage: SqliteStorage) -> list[dict[str, Any]]:
    return [e for e in storage.events(None, 10_000_000) if e["kind"] == "proposal.issued"]


def _rules(storage: SqliteStorage, rules: list[dict[str, Any]]) -> None:
    """Price rules named a template and a line in it; now they name a line item. A rule for a whole
    template becomes one for each of its lines that had no closer rule."""
    aliases = {a["at"]: a["line_item_id"] for a in storage.list(ALIASES)}
    held = {t["template_id"]: t["line_items"] for t in storage.list("templates")}
    made: dict[tuple[str, str], dict[str, Any]] = {}
    has = {(r["template_id"], r["line_item_id"], r["tier"]) for r in rules}
    for r in rules:
        t, line, tier = r["template_id"], r["line_item_id"], r["tier"]
        storage.put(BEFORE, f"floors/{t}:{line}:{tier}", r)
        storage.delete("floors", f"{t}:{line}:{tier}")
        if t == ANY:
            wanted = [ANY] if line == ANY and tier != ANY else []  # the only store-wide rule that applied
        elif line != ANY:
            wanted = [line]
        else:
            closer = {(t, ANY)} if tier == ANY else {(t, ANY), (t, tier)}
            wanted = [c for c in held.get(t, []) if not any((t, c, x) in has for _, x in closer)]
        for code in wanted:
            line_id = code if code == ANY else aliases.get(f"{t}/{code}", code)
            made[line_id, tier] = {
                "line_item_id": line_id,
                "who": tier,
                "percent": None,
                "gross_rate": r.get("gross_rate"),
                "floor": r.get("floor"),
            }
    for (line_id, who), rule in made.items():
        storage.put("floors", f"{line_id}:{who}", rule)


BEFORE_DISCOUNTS = "before_discounts"


def discounts(storage: SqliteStorage) -> bool:
    """Rates were a level (open, standard, preferred), with price rules for a level, a partner or everyone.
    Now a partner has one discount. What a partner had off every line item becomes its discount, and a
    price or floor that was for everyone goes on the rate card. A price of its own on one line item, or one
    above the list, has no place any more. The records as they were stay in `before_discounts`."""
    rules, limits = storage.list("floors"), storage.list("counter_limits")
    buyers = [b for b in storage.list("buyers") if "tier" in b]
    routes = [r for r in storage.list("routes") if "tier" in (r.get("config") or {})]
    if not (rules or limits or buyers or routes):
        return False
    by_key = {(r["line_item_id"], r["who"]): r for r in rules}

    def off(who: str, tier: str) -> float:
        found = (by_key.get((ANY, x)) or {} for x in (who, tier, ANY))
        percent = next((r["percent"] for r in found if r.get("percent") is not None), 0)
        return -percent if percent < 0 else 0

    with storage.transaction():
        for r in rules:
            storage.put(BEFORE_DISCOUNTS, f"floors/{r['line_item_id']}:{r['who']}", r)
            storage.delete("floors", f"{r['line_item_id']}:{r['who']}")
        for limit in limits:
            storage.put(BEFORE_DISCOUNTS, f"counter_limits/{limit['tier']}", limit)
            storage.delete("counter_limits", limit["tier"])
        for b in buyers:
            storage.put(BEFORE_DISCOUNTS, f"buyers/{b['buyer_id']}", b)
            tier = b.pop("tier")
            storage.put("buyers", b["buyer_id"], {**b, "discount": off(b["buyer_id"], tier)})
        for r in routes:
            storage.put(BEFORE_DISCOUNTS, f"routes/{r['route_id']}", r)
            config = {k: v for k, v in r["config"].items() if k != "tier"}
            new = {**r, "config": config, "discount": off(r["route_id"], r["config"]["tier"])}
            storage.put("routes", r["route_id"], new)
        for rate in storage.list(RATES):
            _for_everyone(storage, rate, by_key)
    return True


def _for_everyone(
    storage: SqliteStorage, rate: dict[str, Any], by_key: dict[tuple[str, str], dict[str, Any]]
) -> None:
    own, all_lines = (by_key.get((x, ANY)) or {} for x in (rate["line_item_id"], ANY))
    if not rate["pricing"]:
        return
    pricing = [dict(p) for p in rate["pricing"]]
    first = pricing[0]
    if own.get("percent") is not None:
        for p in pricing:
            p["gross_rate"] = round(p["gross_rate"] * (1 + own["percent"] / 100), 4)
    elif own.get("gross_rate") is not None:
        first["gross_rate"] = own["gross_rate"]
    floor = own.get("floor") if own.get("floor") is not None else all_lines.get("floor")
    if floor is not None:
        first["min_rate"] = floor
    for p in pricing:
        if p.get("min_rate") is not None:
            p["gross_rate"] = max(p["gross_rate"], p["min_rate"])
    if pricing != rate["pricing"]:
        line_id = rate["line_item_id"]
        storage.put(BEFORE_DISCOUNTS, f"rates/{line_id}", rate)
        storage.put(RATES, line_id, {**rate, "version": rate["version"] + 1, "pricing": pricing})
