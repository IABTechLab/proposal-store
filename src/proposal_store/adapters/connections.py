"""Ad server connections: each execution system the publisher books in, set up once in the store.

A connection names one system (its type: Google Ad Manager, an OpenDirect OMS, ...), the
channels it books, and that system's settings. The store keeps connections in its database,
so the console adds and edits them without a restart or a code change. `ExecutionRouter`
(adapters/router.py) sends each booked line to the connection for its channel.

Adding a vendor means adding one folder beside this file (ADAPTERS.md). A connection with no
credentials runs in that type's sandbox.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime
from typing import Any

from ..errors import AdapterError, Conflict, Invalid, NotFound
from .base import ExecutionAdapter
from .registry import EXECUTION_TYPES
from .types import BuildContext, Connection, ConnectionField, ExecutionType

__all__ = ["EXECUTION_TYPES", "BuildContext", "Connection", "ConnectionField", "Connections", "ExecutionType"]

CONNECTIONS = "execution_connections"
SECRET_MASK = "••••••"


class Connections:
    """The store's ad server connections, kept in its database."""

    def __init__(
        self,
        storage: Any,
        clock: Callable[[], datetime],
        seller_id: Callable[[], str],
        types: dict[str, ExecutionType] | None = None,
    ) -> None:
        self.storage = storage
        self.clock = clock
        self.seller_id = seller_id
        self.types = types if types is not None else EXECUTION_TYPES
        self._adapters: dict[str, tuple[str, ExecutionAdapter]] = {}

    # --- reading -----------------------------------------------------------

    def list(self) -> list[Connection]:
        found = [Connection.model_validate(b) for b in self.storage.list(CONNECTIONS)]
        return sorted(found, key=lambda c: (not c.default, c.created_at, c.connection_id))

    def active(self) -> list[Connection]:
        return [c for c in self.list() if c.active]

    def booking(self) -> list[Connection]:
        """The active ones that book lines, not the ones that only keep a record of each order."""
        return [c for c in self.active() if not c.every_order]

    def get(self, connection_id: str) -> Connection:
        body = self.storage.get(CONNECTIONS, connection_id)
        if body is None:
            raise NotFound(f"no ad server connection {connection_id}")
        return Connection.model_validate(body)

    def type_of(self, conn: Connection) -> ExecutionType:
        kind = self.types.get(conn.type)
        if kind is None:
            raise Invalid(f"unknown ad server type {conn.type!r}", available=sorted(self.types))
        return kind

    def adapter(self, conn: Connection) -> ExecutionAdapter:
        """The connection's adapter, built again only when its type, channels or settings change."""
        version = json.dumps([conn.type, conn.channels, conn.config], sort_keys=True)
        cached = self._adapters.get(conn.connection_id)
        if cached and cached[0] == version:
            return cached[1]
        adapter = self.type_of(conn).build(conn, BuildContext(self.storage, self.clock, self.seller_id()))
        self._adapters[conn.connection_id] = (version, adapter)
        return adapter

    def view(self, conn: Connection) -> dict[str, Any]:
        """A connection as the console sees it: secrets are never sent back, only whether one is set."""
        kind = self.types.get(conn.type)
        secret = {f.key for f in kind.fields if f.secret} if kind else set()
        body = conn.model_dump(mode="json")
        body["config"] = {k: (SECRET_MASK if k in secret and v else v) for k, v in conn.config.items()}
        body["type_label"] = kind.label if kind else conn.type
        body["mode"] = "live" if kind and kind.live(conn) else "sandbox"
        return body

    def types_view(self) -> list[dict[str, Any]]:
        return [t.view() for t in self.types.values()]

    # --- routing -------------------------------------------------------------

    def for_line(self, channel: str, pinned: str | None = None) -> Connection | None:
        """The connection a new line books in: the one its template pins, else the active one that
        claims its channel, else the active default. None: no connection takes it (use .env's)."""
        if pinned:
            conn = self.get(pinned)
            if not conn.active:
                raise Invalid(f"ad server connection {conn.name} is turned off")
            if not conn.every_order:
                return conn
        active = self.booking()
        return next((c for c in active if channel in c.channels), None) or next(
            (c for c in active if c.default), None
        )

    # --- writing -------------------------------------------------------------

    def save(self, conn: Connection) -> Connection:
        kind = self.type_of(conn)
        known = {f.key: f for f in kind.fields}
        for f in kind.fields:
            if f.choices and conn.config.get(f.key, "") not in {value for value, _ in f.choices}:
                raise Invalid(f"{f.label}: choose one of its options")
        unknown = set(conn.config) - set(known)
        if unknown:
            raise Invalid(f"{kind.label} has no setting {', '.join(sorted(unknown))}", fields=sorted(known))
        every = kind.role == "crm" or kind.follows or conn.every_order
        if every and kind.role == "ad_server":
            raise Invalid(f"{kind.label} books lines; it cannot only keep a record of orders")
        if every:
            conn = conn.model_copy(update={"every_order": True, "channels": [], "default": False})
        before = self.storage.get(CONNECTIONS, conn.connection_id)
        config = {k: v.strip() for k, v in conn.config.items()}
        if before:  # a masked or blank secret keeps the saved one
            for key, f in known.items():
                if f.secret and config.get(key, "") in ("", SECRET_MASK) and before["config"].get(key):
                    config[key] = before["config"][key]
        config = {k: v for k, v in config.items() if v}
        conn = conn.model_copy(update={"config": config})
        if kind.live(conn) and not kind.live_available:
            raise Invalid(
                f"the live {kind.label} connection is not built yet; leave its credentials empty to use "
                "the sandbox"
            )
        if kind.check:
            try:
                kind.check(conn)
            except AdapterError as exc:
                raise Invalid(exc.message) from None
        if conn.active:
            for other in self.active():
                if other.connection_id == conn.connection_id:
                    continue
                shared = sorted(set(other.channels) & set(conn.channels))
                if shared:
                    raise Conflict(
                        f"{other.name} already books {', '.join(shared)}; take it off there first",
                        connection_id=other.connection_id,
                        channels=shared,
                    )
        at = self.clock()
        conn = conn.model_copy(
            update={
                "created_at": datetime.fromisoformat(before["created_at"]) if before else at,
                "updated_at": at,
            }
        )
        with self.storage.transaction():
            if conn.default:
                for other in self.list():
                    if other.default and other.connection_id != conn.connection_id:
                        self.storage.put(
                            CONNECTIONS,
                            other.connection_id,
                            other.model_copy(update={"default": False}).model_dump(mode="json"),
                        )
            self.storage.put(CONNECTIONS, conn.connection_id, conn.model_dump(mode="json"))
        return conn

    def delete(self, connection_id: str, in_use: bool) -> None:
        conn = self.get(connection_id)
        if in_use:
            raise Conflict(
                f"bookings were placed through {conn.name}; turn it off instead, so their delivery and "
                "creative still reach it"
            )
        self.storage.delete(CONNECTIONS, connection_id)
        self._adapters.pop(connection_id, None)
