"""Book each line in the ad server its channel already books in.

`ExecutionRouter` is an execution adapter over the store's ad server connections
(adapters/connections.py). A booking's lines are split by connection, and each system books
only its own lines. Later calls for that booking (creative, targeting, delivery) go back to the
connection that booked each line.

With no connection set up, everything goes to the fallback adapter: the one `.env` chooses
(`PROPOSAL_STORE_EXECUTION`) or the one code passes to `ProposalStore.create`.

Each connection books under its own idempotency key (`<key>:<connection_id>`), so its system sees a
retry as the same order. If a later system fails after an earlier one booked, the booking fails
and retrying it books only what is missing.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from datetime import date
from typing import Any

from ..errors import AdapterError, StoreError
from ..models import Booking
from .base import (
    BookedRef,
    BookRequest,
    DailyDelivery,
    DealCheck,
    DeliveryStatus,
    ExecutionAdapter,
    InventoryUnit,
    NoOrder,
    NotSupported,
    NotYet,
)
from .connections import Connection, Connections


class ExecutionRouter(ExecutionAdapter):
    name = "router"

    def __init__(self, connections: Connections, fallback: ExecutionAdapter) -> None:
        self.connections = connections
        self.fallback = fallback

    @property
    def label(self) -> str:
        active = self.connections.booking()
        return " + ".join(c.name for c in active) if active else self.fallback.label

    def configured(self) -> bool:
        return bool(self.connections.booking())

    def _adapter(self, connection_id: str | None) -> ExecutionAdapter:
        if connection_id is None:
            return self.fallback
        return self.connections.adapter(self.connections.get(connection_id))

    @staticmethod
    def _key(key: str, connection_id: str | None) -> str:
        return key if connection_id is None else f"{key}:{connection_id}"

    def _for(self, booking: Booking, connection_id: str | None, line_ids: set[str]) -> Booking:
        """The booking as one connection booked it: its own key and only its lines."""
        return booking.model_copy(
            update={
                "idempotency_key": self._key(booking.idempotency_key, connection_id),
                "lines": [bl for bl in booking.lines if bl.line_item_id in line_ids],
            }
        )

    def _booked_groups(self, booking: Booking) -> dict[str | None, set[str]]:
        groups: dict[str | None, set[str]] = defaultdict(set)
        for bl in booking.lines:
            groups[bl.connection_id].add(bl.line_item_id)
        return groups

    # --- inventory ---------------------------------------------------------------

    async def source(self) -> list[InventoryUnit]:
        """Each system's inventory for the channels it books, tagged with its connection."""
        if not self.configured():
            return await self.fallback.source()
        units: list[InventoryUnit] = []
        sources: list[tuple[Connection | None, ExecutionAdapter]] = [
            (c, self.connections.adapter(c)) for c in self.connections.booking()
        ]
        sources.append((None, self.fallback))
        for conn, adapter in sources:
            for u in await adapter.source():
                routed = self.connections.for_line(u.channel)
                if (routed.connection_id if routed else None) != (conn.connection_id if conn else None):
                    continue
                tag = {"connection_id": conn.connection_id, "connection": conn.name} if conn else {}
                units.append(u.model_copy(update={"attributes": {**u.attributes, **tag}}))
        return units

    # --- booking -----------------------------------------------------------------

    def _split(self, request: BookRequest) -> dict[str | None, BookRequest]:
        groups: dict[str | None, list[Any]] = defaultdict(list)
        for line in request.lines:
            conn = self.connections.for_line(line.channel, line.connection_id)
            groups[conn.connection_id if conn else None].append(line)
        return {
            cid: request.model_copy(
                update={"idempotency_key": self._key(request.idempotency_key, cid), "lines": lines}
            )
            for cid, lines in groups.items()
        }

    async def _place(
        self,
        request: BookRequest,
        call: Callable[[ExecutionAdapter, BookRequest], Awaitable[list[BookedRef]]],
        parts: dict[str | None, BookRequest] | None = None,
        done: Iterable[str] = (),
    ) -> list[BookedRef]:
        refs: list[BookedRef] = []
        placed: list[str] = list(done)
        for cid, sub in (self._split(request) if parts is None else parts).items():
            adapter = self._adapter(cid)
            name = self.connections.get(cid).name if cid else adapter.label
            try:
                got = await call(adapter, sub)
            except NotSupported:
                if placed:
                    raise AdapterError(f"{name} cannot do this; {', '.join(placed)} already did") from None
                raise
            except Exception as exc:
                message = exc.message if isinstance(exc, StoreError) else str(exc) or type(exc).__name__
                if placed:
                    done = ", ".join(placed)
                    message += f" (already placed in {done}; a retry books only what is missing)"
                raise AdapterError(f"{name}: {message}") from exc
            placed.append(name)
            for r in got:
                refs.append(r.model_copy(update={"connection_id": cid, "booked_in": name if cid else None}))
        return refs

    def parts(self, request: BookRequest) -> dict[str | None, tuple[str, list[Any]]]:
        """Which system books each line: connection id -> its name and its lines."""
        return {
            cid: (self.connections.get(cid).name if cid else self.fallback.label, sub.lines)
            for cid, sub in self._split(request).items()
        }

    async def check_in(
        self, request: BookRequest, connection_id: str | None, record: bool = False
    ) -> list[str]:
        """Why this connection would refuse the lines it books, or with `record` the order it is given."""
        adapter = self._adapter(connection_id)
        if record:
            lines = [line for line in request.lines if adapter.takes(line)]
        else:
            part = self._split(request).get(connection_id)
            lines = part.lines if part else []
        name = self.connections.get(connection_id).name if connection_id else adapter.label
        if not lines:
            return []
        key = self._key(request.idempotency_key, connection_id)
        sub = request.model_copy(update={"idempotency_key": key, "lines": lines})
        try:
            return [f"{name}: {p}" for p in await adapter.check(sub, record)]
        except Exception as exc:  # noqa: BLE001 - a system that cannot be asked cannot be booked either
            return [f"{name}: {exc.message if isinstance(exc, StoreError) else exc or type(exc).__name__}"]

    async def book(self, request: BookRequest) -> list[BookedRef]:
        return await self._place(request, lambda adapter, sub: adapter.book(sub))

    async def book_in(
        self, request: BookRequest, connection_id: str | None, done: Iterable[str] = ()
    ) -> list[BookedRef]:
        """Book only the lines that go to this connection. `done`: systems that already took theirs."""
        parts = {cid: sub for cid, sub in self._split(request).items() if cid == connection_id}
        return await self._place(request, lambda adapter, sub: adapter.book(sub), parts, done)

    async def record_in(self, request: BookRequest, connection_id: str) -> list[dict[str, str]]:
        """Give this connection a record of the whole order."""
        key = self._key(request.idempotency_key, connection_id)
        return await self._named(
            connection_id,
            lambda adapter: adapter.record(request.model_copy(update={"idempotency_key": key})),
        )

    async def close_in(self, idempotency_key: str, connection_id: str, booked: bool) -> None:
        """Tell this connection how an order it recorded ended."""
        key = self._key(idempotency_key, connection_id)
        await self._named(connection_id, lambda adapter: adapter.close(key, booked))

    async def amend_in(self, request: BookRequest, connection_id: str | None, cancel: bool = False) -> None:
        """Make one system's order match `request`, or cancel it there. `request` holds the lines that
        system has. Raises NotSupported when it takes no changes from the store."""
        key = self._key(request.idempotency_key, connection_id)
        sub = request.model_copy(update={"idempotency_key": key})
        if connection_id is None:
            await (self.fallback.cancel(sub) if cancel else self.fallback.change(sub))
            return
        await self._named(
            connection_id, lambda adapter: adapter.cancel(sub) if cancel else adapter.change(sub)
        )

    async def finish_in(self, idempotency_key: str, connection_id: str | None) -> None:
        """Do what this connection was not ready for when it booked or changed the order."""
        key = self._key(idempotency_key, connection_id)
        if connection_id is None:
            return await self.fallback.finish(key)
        await self._named(connection_id, lambda adapter: adapter.finish(key))

    async def check_deals_in(self, request: BookRequest, connection_id: str | None) -> list[DealCheck]:
        key = self._key(request.idempotency_key, connection_id)
        sub = request.model_copy(update={"idempotency_key": key})
        if connection_id is None:
            return await self.fallback.check_deals(sub)
        return await self._named(connection_id, lambda adapter: adapter.check_deals(sub))

    async def _named(self, connection_id: str, call: Callable[[ExecutionAdapter], Awaitable[Any]]) -> Any:
        conn = self.connections.get(connection_id)
        try:
            return await call(self.connections.adapter(conn))
        except NotSupported:
            raise
        except Exception as exc:
            message = exc.message if isinstance(exc, StoreError) else str(exc) or type(exc).__name__
            kind = next((k for k in (NoOrder, NotYet) if isinstance(exc, k)), AdapterError)
            raise kind(f"{conn.name}: {message}") from exc

    async def hold(self, request: BookRequest, until: date) -> list[BookedRef]:
        return await self._place(request, lambda adapter, sub: adapter.hold(sub, until))

    # --- after booking -----------------------------------------------------------

    def _parts(
        self, booking: Booking, line_ids: set[str] | None = None
    ) -> list[tuple[ExecutionAdapter, Booking, set[str]]]:
        """Per connection that booked these lines (all of them by default): its adapter, the booking as
        it sees it, and the line ids."""
        out = []
        for cid, ids in self._booked_groups(booking).items():
            ids = ids if line_ids is None else ids & line_ids
            if ids:
                out.append((self._adapter(cid), self._for(booking, cid, ids), ids))
        return out

    async def traffic(self, booking: Booking, creatives: list[dict[str, Any]]) -> dict[str, str]:
        refs: dict[str, str] = {}
        for adapter, part, ids in self._parts(booking, {c["line_item_id"] for c in creatives}):
            try:
                refs.update(await adapter.traffic(part, [c for c in creatives if c["line_item_id"] in ids]))
            except NotSupported:  # that system takes no creative from the store (e.g. a deal-ID buy)
                continue
        return refs

    async def update_targeting(self, booking: Booking, targeting: dict[str, dict[str, Any]]) -> None:
        for adapter, part, ids in self._parts(booking, set(targeting)):
            try:
                await adapter.update_targeting(part, {k: v for k, v in targeting.items() if k in ids})
            except NotSupported:
                continue

    async def report(self, bookings: list[Booking], start: date, end: date) -> dict[str, list[DailyDelivery]]:
        rows, errors, _ = await self.report_each(bookings, start, end)
        if errors and not rows:
            raise AdapterError("; ".join(errors))
        return rows

    async def report_each(
        self, bookings: list[Booking], start: date, end: date
    ) -> tuple[dict[str, list[DailyDelivery]], list[str], dict[str, set[str]]]:
        """Each system's report for the lines it booked, one report per system: the rows per
        booking, the errors, and which lines each booking's report covers. A system without a report
        is left out; one that fails is named in the errors and the others still report."""
        by_system: dict[str | None, list[Booking]] = defaultdict(list)
        for b in bookings:
            for cid, ids in self._booked_groups(b).items():
                by_system[cid].append(self._for(b, cid, ids))
        out: dict[str, list[DailyDelivery]] = {}
        errors: list[str] = []
        covered: dict[str, set[str]] = defaultdict(set)
        for cid, parts in by_system.items():
            adapter = self._adapter(cid)
            try:
                got = await adapter.report(parts, start, end)
            except NotSupported:
                continue
            except Exception as exc:
                name = self.connections.get(cid).name if cid else adapter.label
                errors.append(f"{name}: {exc.message if isinstance(exc, StoreError) else exc}")
                continue
            for part in parts:
                covered[part.booking_id] |= {bl.line_item_id for bl in part.lines}
                out.setdefault(part.booking_id, [])
            for booking_id, rows in got.items():
                out.setdefault(booking_id, []).extend(rows)
        return out, errors, dict(covered)

    async def status(self, booking: Booking) -> list[DeliveryStatus]:
        return [s for adapter, part, _ in self._parts(booking) for s in await adapter.status(part)]
