"""Audiences module: how every audience on a booked line reaches delivery.

Publisher audiences. The publisher maps each segment it offers to an activation:
`ad_server` (a segment in GAM, targeted on the line item) or `bidstream` (a segment
id the SSP carries on the deal). The map lives in this module's table, or on the
option itself as `activation: {route, ref}` (handy in a catalog entry). At the
`book` hook each booked line gets the activations for the audiences the buyer
chose; an audience with no map is recorded as `unmapped` so the seller can fix it
and push targeting again.

Buyer audiences. Segments and suppression lists a buyer supplies arrive through a
clean room (spec §5.3: `activation_route` clean_room or id_partner). At the
`supply` hook the module refuses them on a line bought with publisher-side
activation, matches them through the clean room connector, and records the matched
audience as an activation (an exclusion for suppression lists).
"""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any, Literal, Protocol

from pydantic import BaseModel

from ..core.hooks import HookContext, Module, SupplyDraft
from ..models import Booking, LineItem, Segment
from ..storage import SqliteStorage

MAP = "audience_map"
BUYER_ROUTES = ("clean_room", "id_partner")


class Activation(BaseModel):
    route: Literal["ad_server", "bidstream"]
    ref: str
    name: str | None = None


class CleanRoom(Protocol):
    """A clean room or ID partner the buyer's first-party data is matched through."""

    providers: tuple[str, ...]

    def match(self, provider: str, segment: Segment, match_rate: float, namespace: str) -> dict[str, Any]:
        """Return {"ref": audience id usable for targeting, "matched_size": int | None}."""


class SandboxCleanRoom:
    """Deterministic stand-in: matches `size × match_rate` and names the audience after the segment."""

    providers = ("liveramp", "habu", "infosum", "uid2")

    def match(self, provider: str, segment: Segment, match_rate: float, namespace: str) -> dict[str, Any]:
        size = segment.size
        return {
            "ref": f"{provider}:{namespace}:{segment.id}",
            "matched_size": math.floor(size * match_rate) if size is not None else None,
        }


class AudiencesModule(Module):
    name = "audiences"

    def __init__(
        self,
        storage: SqliteStorage,
        clean_room: CleanRoom | None = None,
        namespace: Callable[[], str] = lambda: "seller",
    ) -> None:
        self.storage = storage
        self.clean_room = clean_room or SandboxCleanRoom()
        self._namespace = namespace

    # --- the publisher's map ------------------------------------------------

    def mapping(self) -> dict[str, Activation]:
        rows = self.storage.list(MAP)
        return {r["segment_id"]: Activation.model_validate(r["activation"]) for r in rows}

    def set(self, segment_id: str, activation: Activation) -> Activation:
        self.storage.put(MAP, segment_id, {"segment_id": segment_id, "activation": activation.model_dump()})
        return activation

    def remove(self, segment_id: str) -> bool:
        return self.storage.delete(MAP, segment_id)

    # --- book: publisher audiences -------------------------------------------

    def on_book(self, booking: Booking, ctx: HookContext) -> Booking:
        lines: dict[str, LineItem] = ctx.extra.get("lines", {})
        mapping = self.mapping()
        out = []
        for bl in booking.lines:
            options = _options(lines.get(bl.line_item_id), "audiences")
            publisher = []
            for segment_id in bl.selections.get("audiences", []):
                act = mapping.get(segment_id) or _declared(options.get(segment_id))
                publisher.append(
                    {"source": "publisher", "segment_id": segment_id, **act.model_dump()}
                    if act
                    else {"source": "publisher", "segment_id": segment_id, "route": "unmapped", "ref": None}
                )
            buyer = [a for a in bl.activations if a.get("source") == "buyer"]
            out.append(bl.model_copy(update={"activations": publisher + buyer}))
        return booking.model_copy(update={"lines": out})

    # --- supply: buyer audiences through a clean room -------------------------

    def on_supply(self, draft: SupplyDraft, ctx: HookContext) -> SupplyDraft:
        for d in draft.lines:
            if d.segments is None and d.suppression_list is None:
                continue
            lid = d.line_item_id
            route = next(
                (r for r in d.booked.selections.get("activation_route", []) if r in BUYER_ROUTES), None
            )
            if route is None:
                bought = ", ".join(d.booked.selections.get("activation_route", [])) or "none"
                draft.problems.append(
                    f"{lid}: buyer audiences need clean_room or id_partner activation; "
                    f"this line was bought with {bought}"
                )
                continue
            providers = ", ".join(self.clean_room.providers)
            rate = float((d.line.ext.get("buyer_data") or {}).get("match_rate_expected") or 1.0)
            activations = [a for a in d.booked.activations if a.get("source") != "buyer"]
            matched: list[dict[str, Any]] = []
            for seg in d.segments or []:
                provider = (seg.model_extra or {}).get("provider")
                if provider not in self.clean_room.providers:
                    draft.problems.append(f"{lid}: segment {seg.id} needs a provider, one of {providers}")
                    continue
                result = self.clean_room.match(provider, seg, rate, self._namespace())
                matched.append(
                    {
                        "source": "buyer",
                        "segment_id": seg.id,
                        "route": route,
                        "provider": provider,
                        "kind": "include",
                        **result,
                    }
                )
            if d.suppression_list is not None:
                provider = d.suppression_list.get("provider") or d.suppression_list.get("source")
                if provider not in self.clean_room.providers:
                    draft.problems.append(f"{lid}: the suppression list needs a provider, one of {providers}")
                else:
                    seg = Segment(id=f"suppress-{lid}", size=d.suppression_list.get("size"))
                    result = self.clean_room.match(provider, seg, rate, self._namespace())
                    matched.append(
                        {
                            "source": "buyer",
                            "segment_id": seg.id,
                            "route": route,
                            "provider": provider,
                            "kind": "exclude",
                            **result,
                        }
                    )
            if d.segments is None:  # keep earlier buyer segments when only suppression changed
                matched = [
                    a
                    for a in d.booked.activations
                    if a.get("source") == "buyer" and a.get("kind") == "include"
                ] + matched
            if d.suppression_list is None:
                matched += [
                    a
                    for a in d.booked.activations
                    if a.get("source") == "buyer" and a.get("kind") == "exclude"
                ]
            d.booked = d.booked.model_copy(update={"activations": activations + matched})
            draft.notes.append(
                ("audience.activated", {"line_item_id": lid, "matched": [m["segment_id"] for m in matched]})
            )
        return draft


def _options(line: LineItem | None, field: str) -> dict[str, Any]:
    sel = line.selectable(field) if line is not None else None
    if sel is None:
        return {}
    return {str(o["id"]): o for o in sel.available if isinstance(o, dict) and o.get("id") is not None}


def _declared(option: Any) -> Activation | None:
    if isinstance(option, dict) and isinstance(option.get("activation"), dict):
        return Activation.model_validate(option["activation"])
    return None
