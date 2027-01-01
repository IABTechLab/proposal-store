"""record_digest (spec §4.1.5): what a commitment, an acceptance or a hold is bound to.

The binding record is the proposal as the buyer reads it, with the buyer's writes applied, holding
only the lines being assented to, less the paths below. Its digest is the SHA-256 of its RFC 8785
form, so either side can work it out from the Full Representation alone.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

TOP = ("version", "status", "assent", "negotiation_history", "case_studies")
ON_LINE = ("status", "hold", "availability", "assets", "external_references")
UNDER_LINE = ("addressable_scale", "audience_metrics")  # $.line_items[*].*.<key>
IN_PROFILE = (("linear_tv", "rotation"), ("ooh", "frames"), ("print", "material_reference"))
BUYER_DATA = ("segments", "suppression_list")  # $.line_items[*].*.buyer_supplied.<key>


def binding_record(body: dict[str, Any], line_item_ids: list[str]) -> dict[str, Any]:
    record = {k: copy.deepcopy(v) for k, v in body.items() if k not in TOP}
    record["line_items"] = [li for li in record["line_items"] if li["line_item_id"] in set(line_item_ids)]
    for li in record["line_items"]:
        for key in ON_LINE:
            li.pop(key, None)
        for price in li.get("pricing", []):
            price.pop("min_rate", None)
        for profile, key in IN_PROFILE:
            if isinstance(li.get(profile), dict):
                li[profile].pop(key, None)
        for value in li.values():
            if not isinstance(value, dict):
                continue
            for key in UNDER_LINE:
                value.pop(key, None)
            if isinstance(value.get("buyer_supplied"), dict):
                for key in BUYER_DATA:
                    value["buyer_supplied"].pop(key, None)
    return record


def record_digest(body: dict[str, Any], line_item_ids: list[str]) -> str:
    text = canonical(binding_record(body, line_item_ids))
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def canonical(value: Any) -> str:
    """RFC 8785: keys in UTF-16 order, no spaces, numbers as ECMAScript writes them."""
    if isinstance(value, dict):
        keys = sorted(value, key=lambda k: k.encode("utf-16-be"))
        return (
            "{" + ",".join(f"{json.dumps(k, ensure_ascii=False)}:{canonical(value[k])}" for k in keys) + "}"
        )
    if isinstance(value, list):
        return "[" + ",".join(canonical(v) for v in value) + "]"
    if isinstance(value, float):
        return _number(value)
    return json.dumps(value, ensure_ascii=False)


def _number(value: float) -> str:
    """ECMAScript Number::toString. Python finds the same shortest digits and lays them out differently."""
    if value == 0:
        return "0"
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError("a JSON number is finite")
    sign = "-" if value < 0 else ""
    mantissa, _, exp = f"{abs(value)!r}".partition("e")
    whole, _, fraction = mantissa.partition(".")
    fraction = "" if fraction == "0" else fraction
    digits = whole + fraction
    point = len(whole) + int(exp or 0)  # where the decimal point sits in `digits`
    stripped = digits.lstrip("0")
    point -= len(digits) - len(stripped)
    digits = stripped.rstrip("0")
    n = len(digits)
    if n <= point <= 21:
        return sign + digits + "0" * (point - n)
    if 0 < point <= 21:
        return f"{sign}{digits[:point]}.{digits[point:]}"
    if -6 < point <= 0:
        return f"{sign}0.{'0' * -point}{digits}"
    e = point - 1
    tail = f".{digits[1:]}" if n > 1 else ""
    return f"{sign}{digits[0]}{tail}e{'+' if e > 0 else '-'}{abs(e)}"
