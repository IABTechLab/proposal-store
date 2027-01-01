"""What happens when a buyer accepts: the seller's steps, in the seller's order.

A step is an approval (a person says yes, always or from an amount up) or a system: one of the
connections in adapters/connections.py. A system either books the lines in its channels or, for a
CRM or an OMS that keeps the record, receives every order. `ExecutionGateway` walks the steps.

Each booking keeps its own copy (`Booking.steps`), so a change here applies to the next order and
never to one already under way. Until the seller saves a workflow, the steps are the ones the
settings imply: approval from `approval_threshold` up, then each connection.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from ..adapters.connections import Connections
from ..config import Settings
from ..errors import Invalid
from ..models import BookingStep, new_id

WORKFLOW = ("config", "workflow")


class Step(BaseModel):
    """One saved step. A system step with no connection is the `.env` system, for what no other books."""

    step_id: str = Field(default_factory=lambda: new_id("stp"))
    kind: Literal["approval", "system"]
    name: str = Field(default="", max_length=60, description="An approval's: who approves, e.g. Finance.")
    over: float | None = Field(
        default=None, ge=0, description="An approval's: from this total. None: always."
    )
    hours: int | None = Field(
        default=None, ge=1, le=720, description="An approval's: the order is turned down after this long."
    )
    connection_id: str | None = None

    @model_validator(mode="after")
    def _one_kind(self) -> Step:
        if self.kind == "approval":
            self.name = self.name.strip() or "Approval"
            if self.connection_id is not None:
                raise ValueError("an approval step has no connection")
        elif self.over is not None or self.hours is not None:
            raise ValueError("only an approval step has an amount or a time limit")
        return self


class Workflow:
    def __init__(self, storage: Any, connections: Connections, settings: Settings, fallback: Any) -> None:
        self.storage = storage
        self.connections = connections
        self.settings = settings
        self.fallback = fallback  # the .env system's label

    def _books(self, step: Step) -> bool:
        """Whether the step places lines, which cannot be taken back once an approval is refused."""
        if step.kind == "approval":
            return False
        return step.connection_id is None or not self.connections.get(step.connection_id).every_order

    def _sends(self, step: Step) -> bool:
        """Whether the step sends deals to an SSP or writes a file, after every system that books."""
        if not step.connection_id:
            return False
        return self.connections.type_of(self.connections.get(step.connection_id)).follows

    def _commits(self, step: Step) -> bool:
        return self._books(step) or self._sends(step)

    def steps(self) -> list[Step]:
        """The steps as they run now: saved ones whose system is still on, then any system not placed yet."""
        saved = self.storage.get(*WORKFLOW)
        if saved is not None:
            steps = [Step.model_validate(s) for s in saved["steps"]]
        elif self.settings.approval_threshold is not None:
            steps = [Step(step_id="approval", kind="approval", over=self.settings.approval_threshold)]
        else:
            steps = []
        active = self.connections.active()
        on = {c.connection_id for c in active}
        steps = [s for s in steps if s.kind == "approval" or s.connection_id in on]
        placed = {s.connection_id for s in steps}
        steps += [
            Step(step_id=c.connection_id, kind="system", connection_id=c.connection_id)
            for c in active
            if c.connection_id not in placed
        ]
        if not any(c.default for c in active):
            steps.append(Step(step_id="env", kind="system"))
        # a system that began as a record and now books moves below the approvals; what follows comes last
        last = max((i for i, s in enumerate(steps) if s.kind == "approval"), default=-1)
        head, tail = steps[: last + 1], steps[last + 1 :]
        ordered = [s for s in head if not self._commits(s)] + [s for s in head if self._commits(s)] + tail
        return sorted(ordered, key=self._sends)

    def save(self, steps: list[Step]) -> None:
        ids = [s.step_id for s in steps]
        systems = [s.connection_id for s in steps if s.kind == "system" and s.connection_id]
        if len(set(ids)) != len(ids) or len(set(systems)) != len(systems):
            raise Invalid("each step can appear once")
        booked = False
        for s in steps:
            if s.kind == "approval" and booked:
                raise Invalid("an approval comes before the system that books the order")
            booked = booked or self._commits(s)  # an unknown connection is refused here
        kept = [s for s in steps if s.kind == "approval" or s.connection_id]
        self.storage.put(*WORKFLOW, {"steps": [s.model_dump(mode="json") for s in kept]})

    def label(self, step: Step) -> str:
        if step.kind == "approval":
            return step.name
        return self.connections.get(step.connection_id).name if step.connection_id else self.fallback()

    def plan(self, total: float, must_approve: bool = False) -> list[BookingStep]:
        """The steps one order goes through. `must_approve`: its proposal asks for approval at any amount."""
        steps = self.steps()
        approvals = [s for s in steps if s.kind == "approval"]
        asked = {s.step_id for s in approvals if s.over is None or total >= s.over}
        if must_approve and not asked:
            if not approvals:
                approvals = [Step(step_id="approval", kind="approval")]
                steps = approvals + steps
            asked = {approvals[0].step_id}
        return [
            BookingStep(
                step_id=s.step_id,
                kind=s.kind,
                name=self.label(s),
                hours=s.hours,
                connection_id=s.connection_id,
                every_order=s.kind == "system" and not self._books(s),
            )
            for s in steps
            if s.kind == "system" or s.step_id in asked
        ]
