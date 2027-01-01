"""What an execution adapter says about itself, and the settings a seller saves for one.

An adapter is one folder here with a `connect.py` that defines `ADAPTER`, an `ExecutionType`. See
ADAPTERS.md for how to write one.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from ..models import Channel, now
from .base import ExecutionAdapter

_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


class Connection(BaseModel):
    connection_id: str
    name: str = Field(min_length=1, description='What people see, e.g. "Harbor GAM 360".')
    type: str = Field(description="An ExecutionType key, e.g. gam or opendirect.")
    channels: list[Channel] = Field(default_factory=list, description="The channels it books.")
    default: bool = Field(default=False, description="Books every channel no other connection claims.")
    every_order: bool = Field(
        default=False, description="Keeps a record of every order instead of booking lines, as a CRM does."
    )
    active: bool = True
    config: dict[str, str] = Field(default_factory=dict, description="The type's fields; secrets included.")
    created_at: datetime = Field(default_factory=now)
    updated_at: datetime = Field(default_factory=now)

    @field_validator("channels", mode="before")
    @classmethod
    def _channels(cls, v: Any) -> Any:
        """Connections saved before 1.0 say dooh, which is now a medium of ooh."""
        return list(dict.fromkeys("ooh" if c == "dooh" else c for c in v)) if isinstance(v, list) else v

    @field_validator("connection_id")
    @classmethod
    def _id(cls, v: str) -> str:
        if not _ID.match(v):
            raise ValueError("use lowercase letters, digits, - and _ (up to 48)")
        return v


@dataclass(frozen=True)
class ConnectionField:
    key: str
    label: str
    secret: bool = False
    live: bool = False  # filled in only to connect to the real system; empty = sandbox
    help: str = ""
    choices: tuple[tuple[str, str], ...] = ()  # (value, label); the first is what it is when not set


def seller_account(asi: str) -> ConnectionField:
    """The seller's account at an exchange, which the store checks against the public files."""
    return ConnectionField("seller_account", "Seller ID", help=f"As in your ads.txt line for {asi}.")


@dataclass(frozen=True)
class BuildContext:
    storage: Any
    clock: Callable[[], datetime]
    seller_id: str


@dataclass(frozen=True)
class ExecutionType:
    key: str
    label: str
    description: str
    build: Callable[[Connection, BuildContext], ExecutionAdapter]
    fields: list[ConnectionField] = field(default_factory=list)
    live_available: bool = False  # False: only the sandbox is built so far
    # An ad server books lines, a CRM records every order, and an OMS can do either. An SSP is sent the
    # programmatic lines as deals, once the order is approved and booked. A file is written then too, for
    # a person to download and send on.
    role: Literal["ad_server", "oms", "crm", "ssp", "file"] = "ad_server"
    gets: str = ""  # what an SSP or a file is given, for people: "Programmatic deals"
    check: Callable[[Connection], None] | None = None  # live settings that must go together
    asi: str = ""  # an exchange: its domain in ads.txt, where the seller's account is `seller_account`

    @property
    def follows(self) -> bool:
        """Whether it runs after every approval and every system that books."""
        return self.role in ("ssp", "file")

    def live(self, conn: Connection) -> bool:
        if self.role == "file":  # it writes the real file; there is no other system to stand in for
            return True
        return any(conn.config.get(f.key) for f in self.fields if f.live)

    def view(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "description": self.description,
            "role": self.role,
            "gets": self.gets or ("Programmatic deals" if self.role == "ssp" else "Every order"),
            "live_available": self.live_available,
            "fields": [f.__dict__ for f in self.fields if self.live_available or not f.live],
        }
