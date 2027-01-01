"""Composition: what a buyer's choices on one line item resolve to (spec §3).

`selectable` and `settable` fields resolve without a round trip: everything
needed to validate and price them is declared on the line. `compose` checks
the buyer's picks against those declarations and returns the agreed rate,
flat fees and addressable scale for exactly that composition (spec §3.3).

Pricing rules:
* An option in `included[]` is in the base rate.
* Any other picked option adds its delta: `delta_cpm` to the rate,
  `delta_pct` as a percentage of the base rate, `delta_flat` as a one-off fee.
* The base rate is the negotiated `agreed_rate` if there is one, else `gross_rate`.

An unset selectable takes `included[]`; an unset settable takes its declared
`default`, else its whole envelope. Options from a collection (`available_from`) are
written onto the line before it gets here (Catalog.write_out), so every pick is in `available`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from .. import upgrade
from ..models import (
    SELECTABLE_FIELDS,
    SETTABLE_FIELDS,
    LineItem,
    Settable,
    money,
)
from ..upgrade import geo_entries


@dataclass
class Composition:
    line_item_id: str
    cost_method: str
    currency: str
    base_rate: float
    agreed_rate: float
    fees: float
    selections: dict[str, list[str]] = field(default_factory=dict)
    settings: dict[str, Any] = field(default_factory=dict)
    addressable_scale: int | None = None
    pricing_id: str | None = None
    problems: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "line_item_id": self.line_item_id,
            "cost_method": self.cost_method,
            "currency": self.currency,
            "base_rate": self.base_rate,
            "agreed_rate": self.agreed_rate,
            "fees": self.fees,
            "selections": self.selections,
            "settings": self.settings,
            "addressable_scale": self.addressable_scale,
        }


def option_id(option: Any) -> str:
    """How `included[]` and `pricing{}` name an option."""
    return str(option.get("id")) if isinstance(option, dict) else str(option)


def compose(
    line: LineItem,
    selections: dict[str, list[str]] | None = None,
    settings: dict[str, Any] | None = None,
    cost_method: str | None = None,
) -> Composition:
    selections = selections or {}
    settings = settings or {}
    problems: list[str] = []
    name = line.line_item_id

    try:
        price = line.price(cost_method)
    except Exception as exc:  # Invalid
        price = line.price()
        problems.append(str(exc))
    base = price.agreed_rate if price.agreed_rate is not None else price.gross_rate

    # --- selectable fields ---------------------------------------------------
    for key in selections:
        if key not in SELECTABLE_FIELDS:
            problems.append(f"{name}: {key} is not a selectable field")
        elif line.selectable(key) is None:
            problems.append(f"{name}: {key} is seller-set on this line; it has no options to choose from")

    chosen_all: dict[str, list[str]] = {}
    rate_delta = pct_delta = fees = 0.0
    scale_from_audiences: int | None = None
    for key in SELECTABLE_FIELDS:
        sel = line.selectable(key)
        if sel is None:
            continue
        known = {option_id(o): o for o in sel.available}
        chosen = list(dict.fromkeys(selections.get(key, sel.chosen)))
        for oid in chosen:
            if oid not in known:
                problems.append(f"{name}: {oid!r} is not an option for {key}")
        if sel.max_select is not None and len(chosen) > sel.max_select:
            problems.append(f"{name}: {key} allows at most {sel.max_select} choice(s), got {len(chosen)}")
        if sel.included and not chosen:
            problems.append(f"{name}: choose at least one option for {key}")
        for oid in chosen:
            if oid in sel.included:
                continue
            delta = sel.pricing.get(oid)
            if delta is None:
                continue
            rate_delta += delta.delta_cpm or 0.0
            pct_delta += delta.delta_pct or 0.0
            fees += delta.delta_flat or 0.0
        chosen_all[key] = chosen
        if key == "audiences":
            scales = [
                int(known[o]["addressable_scale"])
                for o in chosen
                if isinstance(known.get(o), dict) and known[o].get("addressable_scale") is not None
            ]
            scale_from_audiences = sum(scales) if scales else None

    # --- settable fields -----------------------------------------------------
    for key in settings:
        if key not in SETTABLE_FIELDS:
            problems.append(f"{name}: {key} is not a settable field")
    resolved_settings: dict[str, Any] = {}
    for key in SETTABLE_FIELDS:
        declared = line.get(key)
        if declared is None:
            if key in settings:
                problems.append(f"{name}: {key} is not offered on this line")
            continue
        if isinstance(declared, Settable):
            value, issue = SETTERS.get(key, _settable)(key, declared, settings.get(key))
        else:  # a bare value is seller-set (spec §3.2)
            value, issue = declared, (f"{key} is seller-set on this line" if key in settings else None)
        if issue:
            problems.append(f"{name}: {issue}")
        resolved_settings[key] = value

    agreed = money(base * (1 + pct_delta / 100) + rate_delta)
    return Composition(
        line_item_id=name,
        cost_method=price.cost_method,
        pricing_id=price.pricing_id,
        currency=price.currency,
        base_rate=money(base),
        agreed_rate=agreed,
        fees=money(fees),
        selections=chosen_all,
        settings=resolved_settings,
        addressable_scale=scale_from_audiences
        if scale_from_audiences is not None
        else line.addressable_scale,
        problems=problems,
    )


def _settable(key: str, declared: Settable, value: Any) -> tuple[Any, str | None]:
    """A list of choices, or a number inside a range."""
    allowed = declared.allowed
    if value is None:
        return declared.default if declared.default is not None else allowed, None
    if isinstance(allowed, dict):
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return value, f"{key} takes a number"
        if allowed.get("min") is not None and value < allowed["min"]:
            return value, f"{key} {value} is below the minimum {allowed['min']}"
        if allowed.get("max") is not None and value > allowed["max"]:
            return value, f"{key} {value} is above the maximum {allowed['max']}"
        return value, None
    options = allowed if isinstance(allowed, list) else [allowed]
    values = value if isinstance(value, list) else [value]
    if not values:
        return value, f"{key} needs at least one value"
    outside = [v for v in values if v not in options]
    if outside:
        return value, f"{key} {json.dumps(outside)} is outside the allowed {json.dumps(options)}"
    return values, None


def _geo(key: str, declared: Settable, value: Any) -> tuple[Any, str | None]:
    """§5.3.2: `{include, exclude}` of GeoEntry. A buyer may also send codes: ["US-NY", "US-CA"]."""
    allowed = declared.allowed or []
    if value is None:
        return {"include": declared.default or allowed, "exclude": []}, None
    written = value if isinstance(value, dict) and ("include" in value or "exclude" in value) else None
    include = geo_entries(written.get("include")) if written else geo_entries(value)
    exclude = geo_entries(written.get("exclude")) if written else []
    if written is None and not include:
        return value, f"{key} needs at least one value"
    outside = [c for e in [*include, *exclude] for c in _outside(e, allowed)]
    out = {"include": include or allowed, "exclude": exclude}
    if outside:
        codes = [c for a in allowed for c in a.get("values", [])]
        return out, f"{key} {json.dumps(outside)} is outside the allowed {json.dumps(codes)}"
    return out, None


def _outside(entry: Any, allowed: list[Any]) -> list[Any]:
    """The places in an entry that no allowed entry covers. Regions sit inside countries, and postal
    codes and DMAs inside the country they belong to; anything else has to be listed as it is."""
    if not isinstance(entry, dict) or not entry.get("type") or not entry.get("values"):
        return [entry]
    countries = {c for a in allowed if a.get("type") == "country" for c in a["values"]}
    kind = entry["type"]
    if kind == "postal" and entry.get("country") in countries:
        return []
    if kind == "metro" and entry.get("system") == "nielsen_dma" and "US" in countries:
        return []
    scope = [a for a in allowed if all(a.get(k) == entry.get(k) for k in ("type", "system", "country"))]
    listed = [v for a in scope for v in a["values"]]
    return [
        v
        for v in entry["values"]
        if v not in listed and not (kind == "region" and str(v).split("-")[0] in countries)
    ]


def _frequency_cap(key: str, declared: Settable, value: Any) -> tuple[Any, str | None]:
    """§5.7.1: `{basis, count, period}`. The buyer sets a lower count over the seller's period and basis."""
    bounds = declared.allowed if isinstance(declared.allowed, dict) else {"count": declared.allowed}
    scope = {k: bounds[k] for k in ("basis", "period") if k in bounds}
    span = bounds.get("count")
    low, high = (span.get("min") or 1, span.get("max")) if isinstance(span, dict) else (1, span)
    if value is None:
        default = declared.default
        n = default.get("count") if isinstance(default, dict) else default
        return {**scope, "count": n if n is not None else high}, None
    asked = upgrade.cap_count(value) if isinstance(value, dict) else {"count": value}
    n = asked.get("count")
    if not isinstance(n, int) or isinstance(n, bool):
        return value, "frequency_cap must be a whole number of exposures"
    for k, v in scope.items():
        if asked.get(k, v) != v:
            return value, f"frequency_cap {k} {asked[k]!r} is not offered; it is {v!r}"
    if n < low or (high is not None and n > high):
        return value, f"frequency_cap {n} is outside {low}–{high} per {bounds.get('period', 'flight')}"
    return {**scope, "count": n}, None


SETTERS = {"geo": _geo, "frequency_cap": _frequency_cap}
