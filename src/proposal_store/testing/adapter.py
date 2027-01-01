"""Conformance test for a whole execution adapter, as a folder offers it: its `ADAPTER` entry.

    problems = await check_adapter(ADAPTER)
    assert not problems, problems

It builds the adapter's sandbox from empty settings, then runs the checks for what the system does:
an ad server or OMS books (`check_execution_adapter`), a CRM or SSP is given each order
(`check_record_adapter`), and an OMS must pass both. The repository's tests run it on every adapter
found, so a new folder is checked without writing a test for it.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date, timedelta

from ..adapters.base import BookLine, BookRequest, ExecutionAdapter, NotSupported
from ..adapters.deals import PROGRAMMATIC
from ..adapters.types import BuildContext, Connection, ExecutionType
from ..errors import AdapterError
from ..models import new_id, now
from ..storage import SqliteStorage
from .execution import check_execution_adapter
from .harness import describe

BOOKS, RECORDS = ("ad_server", "oms"), ("crm", "ssp", "file", "oms")
SECRETS = re.compile(r"secret|password|token|private|api_key|credential", re.I)


async def check_adapter(kind: ExecutionType) -> list[str]:
    problems = _described(kind)
    storage = SqliteStorage(":memory:")
    context = BuildContext(storage, now, "reg:conformance")
    conn = Connection(connection_id="conformance", name=kind.label or "Conformance", type=kind.key)
    if kind.live(conn) and kind.role != "file":
        problems.append("with nothing filled in it must run in its sandbox")
    try:
        adapter = kind.build(conn, context)
    except Exception as exc:  # noqa: BLE001
        return [*problems, f"build() raised {describe(exc)} with nothing filled in; it must give the sandbox"]
    if kind.role in BOOKS:
        problems += await check_execution_adapter(adapter)
    if kind.role in RECORDS:
        # built again halfway, as after a restart: the sandbox keeps its state in the store's storage
        problems += await check_record_adapter(
            adapter, rebuild=lambda: kind.build(conn, context), linear_tv=kind.role == "file"
        )
    return problems


def _described(kind: ExecutionType) -> list[str]:
    problems = []
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,39}", kind.key):
        problems.append("key must be lowercase letters, digits and _")
    if not kind.label.strip() or not kind.description.strip():
        problems.append("it needs a label and a one-sentence description")
    keys = [f.key for f in kind.fields]
    if len(set(keys)) != len(keys):
        problems.append("two of its settings have the same key")
    for f in kind.fields:
        if SECRETS.search(f.key) and not f.key.endswith("_url") and not f.secret:
            problems.append(f"setting {f.key} looks like a secret; mark it secret=True so it is never shown")
    return problems


async def check_record_adapter(
    adapter: ExecutionAdapter,
    rebuild: Callable[[], ExecutionAdapter] | None = None,
    linear_tv: bool = False,
) -> list[str]:
    """`record` and `close`: a system that is given each order rather than booking its lines."""
    problems: list[str] = []
    request = _request(linear_tv)
    try:
        first = await adapter.record(request)
        if rebuild:
            adapter = rebuild()  # after the first record, so it must read what was saved
        second = await adapter.record(request)
    except AdapterError as exc:
        return [f"record() failed on the sandbox: {exc.message}"]
    except Exception as exc:  # noqa: BLE001
        return [f"record() raised {describe(exc)}; failures must raise AdapterError"]
    if not first or not all(r.get("system") and r.get("id") and r.get("role") for r in first):
        problems.append("record() should return its references, each with a system, an id and a role")
    if second != first:
        problems.append("record() with the same idempotency_key made a second record")
    lost = _request(linear_tv)
    try:
        await adapter.close(request.idempotency_key, True)
        await adapter.record(lost)
        await adapter.close(lost.idempotency_key, False)
    except Exception as exc:  # noqa: BLE001
        problems.append(f"close() raised {describe(exc)} for an order it had recorded")
    return problems or await _check_changes(adapter, request)


async def _check_changes(adapter: ExecutionAdapter, request: BookRequest) -> list[str]:
    """`change` and `cancel` on an order it has: each may be repeated, or refused with NotSupported."""
    later = request.model_copy(update={"flight_end": request.flight_end + timedelta(days=7)})
    problems = []
    for name, call in (("change", adapter.change), ("cancel", adapter.cancel)):
        try:
            await call(later)
            await call(later)
        except NotSupported:
            continue
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{name}() raised {describe(exc)} for an order it had, or when repeated")
    return problems


def _request(linear_tv: bool = False) -> BookRequest:
    key, start = new_id("conformance"), date.today() + timedelta(days=7)
    return BookRequest(
        idempotency_key=key,
        correlation_id=f"conformance/{key}",
        proposal_id="prop_conformance",
        buyer_id="buyer_conformance",
        buyer_name="Conformance Buyer",
        buyer_seats=["conformance-seat"],
        advertiser="conformance-advertiser",
        flight_start=start,
        flight_end=start + timedelta(days=13),
        total=30.0,
        lines=[
            BookLine(
                line_item_id=f"li-{mechanism}",
                name="Conformance line",
                channel="display",
                deal_id=f"OP-{key}-{i}",
                mechanism=mechanism,
                cost_method="CPM",
                agreed_rate=10.0,
                currency="USD",
                units=1000,
                amount=10.0,
            )
            for i, mechanism in enumerate(PROGRAMMATIC)
        ]
        + [
            BookLine(
                line_item_id="li-linear",
                name="Conformance spot",
                channel="linear_tv",
                deal_id=f"OP-{key}-tv",
                mechanism="direct_io",
                cost_method="per_unit",
                agreed_rate=10.0,
                currency="USD",
                units=1,
                amount=10.0,
            )
        ]
        * linear_tv,
    )
