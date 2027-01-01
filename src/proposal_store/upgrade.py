"""Reads records written in the earlier draft's shapes as OpenProposal 1.0.

Templates, proposals and bookings saved before 1.0 stay in the database as they were written. Each
function takes such a dict and returns the 1.0 shape; a dict already in 1.0 comes back unchanged, so
the models run them on every load and on every input. Nothing here needs the store.
"""

from __future__ import annotations

import re
from typing import Any

Json = dict[str, Any]

# The profile keys that sat on the line item itself before 1.0 (§5.7.1).
MOVED_TO_PROFILE = (
    "environments",
    "device",
    "frequency_cap",
    "addressable_scale",
    "activation_route",
    "buyer_supplied",
    "third_party_tags",
    "serving_mode",
)
# Dropped in 1.0: the order system, the buyer's account setup or issued_to carry them.
REMOVED = (
    "buying_route",
    "serving_platform",
    "buyer_requirements",
    "visibility",
    "required_credentials",
    "terms_acceptance_required",
    "eligible_bidders",
    "supported_order_systems",
    "correlation_id",
    "deal_id_issuance",
)
# No home in 1.0 for what these hold, so they are kept under ext rather than lost.
TO_EXT = ("production", "creative_policy", "content_detail")

PERIODS = {"hour": "PT1H", "day": "P1D", "week": "P7D", "month": "P30D"}
MEASURERS = {"ias": "ias.com", "doubleverify": "doubleverify.com", "dv": "doubleverify.com"}
NON_GUARANTEED = ("preferred_deal", "private_auction")
AT_MOST = ("ivt_rate",)
RENAMED_SELECTIONS = {"measurement_source": "measurement"}
DROPPED_SELECTIONS = ("production", "shortfall_remedy")


def _set(data: Json) -> Json:
    """A copy without nulls: stores before 1.0 saved every field a line or proposal left unset."""
    return {k: v for k, v in data.items() if v is not None}


def geo_entries(values: Any) -> list[Json]:
    """["US", "US-NY"] as GeoEntry (§5.3.2). Entries already in that shape pass through."""
    if isinstance(values, (str, dict)):
        values = [values]
    out: list[Json] = []
    for v in values or []:
        if isinstance(v, dict):
            out.append(v)
            continue
        kind = "region" if "-" in str(v) else "country"
        same = next((e for e in out if e.get("type") == kind and set(e) == {"type", "values"}), None)
        if same:
            same["values"].append(v)
        else:
            out.append({"type": kind, "values": [v]})
    return out


def selectable(value: Any) -> Any:
    return isinstance(value, dict) and ("available" in value or "available_from" in value)


def _option_key(option: Any) -> Any:
    if isinstance(option, dict):
        return option.get("id") or option.get("vendor") or option.get("feed_type") or option.get("method")
    return option


def line(data: Json) -> Json:
    """One line item (§5)."""
    d = _set(data)
    if d.get("channel") == "dooh":  # ooh with medium digital in 1.0
        d["channel"] = "ooh"
        d["medium"] = d.get("medium") or "digital"
    channel = d.get("channel")
    for key in REMOVED:
        d.pop(key, None)

    pricing = d.get("pricing")
    if isinstance(pricing, dict):  # one cost method written as an object
        pricing = [pricing]
    if isinstance(pricing, list):
        d["pricing"] = [_price(p, pricing) for p in pricing]

    _bounds(d)
    _guarantee(d)
    _creative(d)
    _measurement(d)

    hold = d.pop("hold_status", None)
    if isinstance(hold, dict) and not d.get("hold_terms"):
        terms: Json = {"available": bool(hold.get("hold_available"))}
        if terms["available"]:
            terms["duration"] = hold.get("hold_duration") or "P7D"
        d["hold_terms"] = terms

    if isinstance(d.get("reporting"), dict) and isinstance(d["reporting"].get("available"), list):
        d["reporting"] = {
            **d["reporting"],
            "available": [_report(o) if isinstance(o, dict) else o for o in d["reporting"]["available"]],
        }
    _mechanism(d)

    geo = d.get("geo")
    if isinstance(geo, dict) and "allowed" in geo:
        d["geo"] = {**geo, "allowed": geo_entries(geo["allowed"])}
        if geo.get("default") is not None:
            d["geo"]["default"] = geo_entries(geo["default"])
    elif isinstance(geo, (list, str)):  # a bare value was seller-set: all of it, nothing to choose
        d["geo"] = {"allowed": geo_entries(geo)}

    moved = {k: d.pop(k) for k in MOVED_TO_PROFILE if d.get(k) is not None}
    for k in MOVED_TO_PROFILE:
        d.pop(k, None)
    if moved and channel and channel != "service":
        d[channel] = {**moved, **(d.get(channel) or {})}
    profile = d.get(channel) if channel else None
    if isinstance(profile, dict) and profile.get("frequency_cap") is not None:
        d[channel] = {**profile, "frequency_cap": _frequency_cap(profile["frequency_cap"])}

    _buyer_data(d, channel)

    kept = {k: d.pop(k) for k in TO_EXT if d.get(k) is not None}
    for k in TO_EXT:
        d.pop(k, None)
    if kept:
        d["ext"] = {**(d.get("ext") or {}), **kept}
    return d


BUYER_FLAGS = ("segments_allowed", "suppression_allowed", "match_rate_expected")


def _buyer_data(d: Json, channel: Any) -> None:
    """buyer_supplied is the buyer's to write in 1.0 (§5.7.1). What the seller said about it, such as
    whether segments are taken, is the store's own and stays in ext.buyer_data."""
    profile = d.get(channel) if channel else None
    supplied = profile.get("buyer_supplied") if isinstance(profile, dict) else None
    if not isinstance(supplied, dict):
        return
    flags = {k: supplied[k] for k in BUYER_FLAGS if k in supplied}
    rest = {k: v for k, v in supplied.items() if k not in BUYER_FLAGS}
    d[channel] = {k: v for k, v in profile.items() if k != "buyer_supplied"}
    if rest:
        d[channel]["buyer_supplied"] = rest
    if flags:
        ext = d.get("ext") or {}
        d["ext"] = {**ext, "buyer_data": {**flags, **(ext.get("buyer_data") or {})}}


def _price(price: Any, every: list[Any]) -> Any:
    if not isinstance(price, dict):
        return price
    p = dict(price)
    floor = p.pop("floor", None)
    if floor is not None and p.get("min_rate") is None:
        p["min_rate"] = floor
    p.pop("seller_rate", None)
    p.pop("net_rate", None)  # derived
    if not p.get("pricing_id"):
        p["pricing_id"] = str(p.get("cost_method") or "CPM").lower()
    return p


def _bounds(d: Json) -> None:
    old, spend = d.pop("commitment_bounds", None) or {}, d.pop("min_spend", None)
    commitment = d.get("commitment")
    if isinstance(commitment, dict):  # the buyer's part belongs to the issued record, not the offer
        d["commitment"] = {"bounds": commitment.get("bounds") or []}
    bounds: list[Json] = []
    lows = [v for v in (old.get("min_budget"), spend) if v is not None]
    if lows or old.get("max_budget") is not None:
        bounds.append(_bound("spend", max(lows, default=None), old.get("max_budget")))
    for unit, low, high in (
        ("impressions", old.get("min_impressions"), old.get("max_impressions")),
        ("units", old.get("min_units"), old.get("max_units")),
    ):
        if low is not None or high is not None:
            bounds.append(_bound(unit, low, high))
    if bounds and not (d.get("commitment") or {}).get("bounds"):
        d["commitment"] = {"bounds": bounds}


def _bound(unit: str, low: Any, high: Any) -> Json:
    return {
        "unit": unit,
        **({"min": low} if low is not None else {}),
        **({"max": high} if high is not None else {}),
    }


def _guarantee(d: Json) -> None:
    metrics, remedy = d.pop("committed_metrics", None), d.pop("shortfall_remedy", None)
    if d.get("guarantee") or (not metrics and not remedy):
        return
    guarantee: Json = {}
    if metrics:
        guarantee["metrics"] = [
            {
                "metric": m["metric"],
                "level": m["value"],
                "direction": "at_most" if m["metric"] in AT_MOST else "at_least",
            }
            if isinstance(m, dict) and "value" in m
            else m
            for m in metrics
        ]
    terms = remedy.get("remedy_terms") if isinstance(remedy, dict) else None
    if isinstance(terms, dict) and terms.get("window"):
        guarantee["makegood"] = {"window": terms["window"], "type": "comparable_unit"}
    elif remedy:
        d["ext"] = {**(d.get("ext") or {}), "shortfall_remedy": remedy}
    d["guarantee"] = guarantee


def _mechanism(d: Json) -> None:
    value = d.get("transaction_mechanism")
    if isinstance(value, str):
        value = {"available": [value], "included": [value]}
    if isinstance(value, dict):
        lower = {k: [str(x).lower() for x in value.get(k) or []] for k in ("available", "included")}
        d["transaction_mechanism"] = {**value, **lower, "max_select": 1}
        if value.get("pricing"):
            d["transaction_mechanism"]["pricing"] = {k.lower(): v for k, v in value["pricing"].items()}
    guarantee = d.get("guarantee")
    if not isinstance(guarantee, dict) or not guarantee.get("delivery_type"):
        picked = ((d.get("transaction_mechanism") or {}).get("included") or ["direct_io"])[0]
        delivery = "non_guaranteed" if picked in NON_GUARANTEED else "guaranteed"
        d["guarantee"] = {**(guarantee or {}), "delivery_type": delivery}


DELIVERY_METHODS = {
    "buyer_hosted": "tag",
    "publisher_hosted": "upload",
    "seller_hosted": "upload",
    "third_party": "platform",
}


def _creative(d: Json) -> None:
    due, approval = d.pop("materials_due", None), d.pop("approval", None)
    delivery = d.get("creative_delivery")
    delivery = dict(delivery) if isinstance(delivery, dict) else {}
    if delivery:
        delivery["method"] = DELIVERY_METHODS.get(
            delivery.get("method") or "", delivery.get("method") or "upload"
        )
        delivery.pop("protocol", None)
    if due is not None:
        delivery = {"method": "upload", **delivery, "due": due_value(due)}
    if isinstance(approval, dict) and approval:
        review = {k: approval[k] for k in ("sla", "revisions_allowed", "standards") if k in approval}
        delivery = {"method": "upload", **delivery, "review": review}
    if delivery:
        d["creative_delivery"] = delivery
    specs = d.get("specs")
    if isinstance(specs, dict):
        d["specs"] = [{"format": k, "registry_version": "2026.1", "tighten": v} for k, v in specs.items()]


def due_value(due: Any) -> Any:
    """A date as the end of that day, or "P10D" as that long before the flight starts (§5.4.3)."""
    if not isinstance(due, str):
        return due
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", due):
        return f"{due}T23:59:59+00:00"
    if due.startswith("P"):
        return {"before": "flight_start", "by": due}
    return due


def _measurement(d: Json) -> None:
    old = d.pop("measurement_source", None)
    if old is None or d.get("measurement"):
        return
    if not selectable(old):
        old = {"available": [old], "included": [str(_option_key(old))]}
    options = []
    for o in old["available"]:
        vendor = str(_option_key(o))
        options.append({"id": vendor, "measured_by": MEASURERS.get(vendor.lower(), vendor.lower())})
    options.append({"id": "seller", "measured_by": "seller"})
    included = list(old.get("included") or [])
    d["measurement"] = {
        **old,
        "available": options,
        "included": ["seller", *[x for x in included if x != "seller"]],
        "invoiced_on": "seller",
    }


def _report(option: Json) -> Json:
    if "report_type" in option or "feed_type" not in option:
        return option
    o = dict(option)
    kind = o.pop("feed_type")
    method = o.pop("delivery_mechanism", None)
    return {
        "id": o.pop("id", kind),
        "report_type": kind,
        **o,
        **({"delivery_method": method} if method else {}),
    }


def cap_count(cap: Any) -> Any:
    """`max` as `count` (§5.7.1), as the released 1.0 names the most exposures."""
    if not isinstance(cap, dict) or "max" not in cap:
        return cap
    rest = {k: v for k, v in cap.items() if k not in ("max", "min")}
    return {"count": cap["max"], **rest} if "count" not in cap else rest


def _frequency_cap(cap: Any) -> Any:
    if not isinstance(cap, dict):
        return cap
    if "allowed" in cap:
        allowed = cap["allowed"]
        if not isinstance(allowed, dict) or "max" not in allowed or "count" in allowed:
            return cap
        rest = {k: v for k, v in allowed.items() if k not in ("max", "min")}
        span = {k: allowed[k] for k in ("min", "max") if allowed.get(k) is not None}
        return {**{k: cap_count(v) for k, v in cap.items()}, "allowed": {**rest, "count": span}}
    top = cap.get("max")
    low = top.get("min") if isinstance(top, dict) else None
    top = top.get("max", top.get("min")) if isinstance(top, dict) else top
    out: Json = {
        "allowed": {
            "basis": cap.get("basis") or "device",
            "count": {"min": low, "max": top} if low is not None and low > 1 else {"max": top},
            "period": PERIODS.get(cap.get("period") or "day", cap.get("period")),
        }
    }
    if cap.get("default") is not None:
        out["default"] = {"count": cap["default"]}
    return out


def window(data: Json) -> Json:
    """valid_from / valid_until as offer_window (§4.1.6)."""
    d = _set(data)
    start, end = d.pop("valid_from", None), d.pop("valid_until", None)
    if (start is not None or end is not None) and d.get("offer_window") is None:
        d["offer_window"] = {"start": start, "end": end}
    return d


def description(data: Json) -> Json:
    """The merchandising fields folded into description, the one place 1.0 has for them (§4.2)."""
    d = _set(data)
    specs, best = d.pop("specifications", None), d.pop("best_for", None)
    avoid, season = d.pop("not_suitable_for", None), d.pop("seasonality_notes", None)
    parts = [str(d.get("description") or "")]
    if specs:
        parts.append(str(specs))
    points = [
        f"- **Best for:** {', '.join(best)}" if best else None,
        f"- **Not suitable for:** {', '.join(avoid)}" if avoid else None,
        f"- **Seasonality:** {season}" if season else None,
    ]
    if any(points):
        parts.append("\n".join(p for p in points if p))
    if len(parts) > 1:
        d["description"] = "\n\n".join(p for p in parts if p)
    return d


ACTIONS = {
    ("seller", "proposed"): "published",
    ("seller", "accepted"): "granted",
    ("buyer", "countered"): "requested",
}
NEW_ACTIONS = ("published", "requested", "granted")
FIELD = re.compile(r"^line_items\[(?P<line>[^\]]+)\]\.(?P<rest>.+)$")


def history(entries: Any) -> Any:
    """negotiation_history[] (§4.1.8). A buyer's acceptance is in assent[] only, so its entry goes."""
    if not isinstance(entries, list):
        return entries
    out = []
    for e in entries:
        if not isinstance(e, dict) or "paths" in e or e.get("action") in NEW_ACTIONS:
            out.append(e)
            continue
        if (e.get("actor"), e.get("action")) == ("buyer", "accepted"):
            continue
        e = dict(e)
        fields = e.pop("fields_changed", None) or []
        e["action"] = ACTIONS.get((e.get("actor"), e.get("action")), e.get("action"))
        paths = [p for p in (_path(f) for f in fields) if p]
        out.append({**e, **({"paths": paths} if paths else {})})
    return out


def _path(field: str) -> Json | None:
    m = FIELD.match(field)
    if not m:
        return None
    rest = m["rest"]
    pointer = "/creative_delivery/due" if rest == "materials_due" else None
    if rest.startswith("committed_metrics"):
        pointer = "/guarantee/metrics"
    return {"line_item_id": m["line"], "pointer": pointer or "/pricing/0/gross_rate"}


def proposal(data: Json) -> Json:
    d = description(window(data))
    d.pop("type", None)
    if "seller" not in d and ("seller_id" in d or "seller_name" in d):
        d["seller"] = {"legal_name": d.get("seller_name") or "", "registry_id": d.get("seller_id")}
    d.pop("seller_id", None)
    d.pop("seller_name", None)
    d["negotiation_history"] = history(d.get("negotiation_history") or [])
    if isinstance(d.get("assent"), dict):  # one object before assent[]; it had no digest to carry over
        d["assent"] = []
    return d


def selections(value: Any) -> Any:
    """A booked line's picks under their 1.0 field names and terms."""
    if not isinstance(value, dict):
        return value
    out = {RENAMED_SELECTIONS.get(k, k): v for k, v in value.items() if k not in DROPPED_SELECTIONS}
    if isinstance(out.get("transaction_mechanism"), list):
        out["transaction_mechanism"] = [str(m).lower() for m in out["transaction_mechanism"]]
    return out
