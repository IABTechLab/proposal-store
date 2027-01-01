"""Proposal lifecycle: every stage is derived from the event log.

`TRANSITIONS` is the whole state machine. The Proposal Book applies each event
through `advance`, and `replay` rebuilds a stage from events alone, which is
how audits check that the stored stage was never edited by hand.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from ..errors import Conflict
from ..models import Proposal, Stage

S = Stage

# event kind -> (stages it may follow, stage it leads to)
TRANSITIONS: dict[str, tuple[frozenset[Stage | None], Stage | None]] = {
    "proposal.issued": (frozenset({None}), S.OPEN),
    "proposal.countered": (frozenset({S.OPEN}), S.NEGOTIATING),
    "proposal.revised": (frozenset({S.OPEN, S.NEGOTIATING}), S.OPEN),
    "proposal.updated": (frozenset({S.OPEN}), S.OPEN),
    "proposal.accepted": (frozenset({S.OPEN, S.FAILED}), S.APPROVAL),
    "booking.pending_approval": (frozenset({S.APPROVAL}), S.APPROVAL),
    "booking.approved": (frozenset({S.APPROVAL}), S.APPROVAL),
    "booking.booked": (frozenset({S.APPROVAL}), S.BOOKED),
    "booking.failed": (frozenset({S.APPROVAL}), S.FAILED),
    "booking.retried": (frozenset({S.FAILED}), S.APPROVAL),
    "booking.rejected": (frozenset({S.APPROVAL, S.FAILED}), S.WITHDRAWN),
    "proposal.declined": (frozenset({S.OPEN, S.NEGOTIATING}), S.DECLINED),
    "proposal.withdrawn": (frozenset({S.OPEN, S.NEGOTIATING, S.FAILED}), S.WITHDRAWN),
    "booking.cancelled": (frozenset({S.BOOKED, S.LIVE}), S.CANCELLED),
    "delivery.reported": (frozenset({S.BOOKED, S.LIVE}), S.LIVE),
}

# Events on a proposal that record something without moving it.
NEUTRAL = frozenset(
    {
        "agent.failed",
        "proposal.promoted",
        "deal.win_loss",
        "options.written",
        *(
            "passport.accepted",
            "passport.changed",
            "passport.not_approved",
            "passport.access",
            "passport.registering",
            "hold.extended",
        ),
        *("order.recorded", "order.record_failed"),
        *("order.change_requested", "order.changed", "order.change_declined", "order.change_failed"),
        "order.change_made_by_hand",
        *("order.unfinished", "order.finished"),
        *("order.problem_reported", "order.problem_seen", "order.problem_resolved"),
        *("route.published", "route.failed", "route.withdrawn", "deal.synced", "deal.sync_failed"),
        *("hold.requested", "hold.granted", "hold.released", "hold.converted", "line.withdrawn"),
        *("asset.submitted", "asset.approved", "asset.rejected", "asset.trafficked", "asset.traffic_failed"),
        *(
            "audience.supplied",
            "audience.activated",
            "targeting.recomputed",
            "targeting.updated",
            "targeting.failed",
        ),
    }
)


def advance(stage: Stage | None, kind: str) -> Stage | None:
    if kind in NEUTRAL:
        return stage
    if kind not in TRANSITIONS:
        raise ValueError(f"unknown event kind {kind!r}")
    allowed, target = TRANSITIONS[kind]
    if stage not in allowed:
        current = stage.value if stage else "new"
        raise Conflict(f"cannot apply {kind} to a proposal that is {current}", stage=current)
    return target


def can(stage: Stage, kind: str) -> bool:
    return kind in NEUTRAL or stage in TRANSITIONS.get(kind, (frozenset(), None))[0]


def replay(kinds: Iterable[str]) -> Stage | None:
    stage: Stage | None = None
    for kind in kinds:
        stage = advance(stage, kind)
    return stage


def effective_stage(proposal: Proposal, at: datetime) -> Stage:
    """The stage as of `at`: an unaccepted proposal past its offer window has expired."""
    if proposal.stage in (S.OPEN, S.NEGOTIATING) and at > proposal.valid_until:
        return S.EXPIRED
    return proposal.stage
