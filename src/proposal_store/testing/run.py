"""`proposal-store conformance`: run the kit on the store's own pieces, or on yours.

    proposal-store conformance                                  # every launch adapter, module and agent
    proposal-store conformance execution --target my_adapter.connect:ADAPTER
    proposal-store conformance demand --target my_ssp:SspAdapter --config '{"base_url": "..."}'
    proposal-store conformance module --target my_pkg.modules:BrandSafety
    proposal-store conformance agent --target my_pkg.agent:make_agent

A target is `module.path:attribute`, imported from the current directory or the environment. The
attribute may be an instance, a class or a factory. A module class or factory that takes an
argument gets the store's storage.
"""

from __future__ import annotations

import importlib
import inspect
import json
import os
import sys
from typing import Any

KINDS = ("execution", "demand", "module", "agent")


def load(target: str) -> Any:
    path, _, attr = target.partition(":")
    if not path or not attr:
        raise ValueError(f"target must look like module.path:attribute, not {target!r}")
    if os.getcwd() not in sys.path:
        sys.path.insert(0, os.getcwd())
    obj: Any = importlib.import_module(path)
    for part in attr.split("."):
        obj = getattr(obj, part)
    return obj


def build(obj: Any) -> Any:
    """An instance from an instance, a class or a zero-argument factory."""
    if inspect.isclass(obj) or (callable(obj) and inspect.isfunction(obj)):
        return obj()
    return obj


def _connections() -> list[tuple[str, Any, dict[str, Any]]]:
    """Every adapter found, in its sandbox, and the router over two of them."""
    from ..adapters import (
        EXECUTION_TYPES,
        Connection,
        Connections,
        ExecutionRouter,
        GamAdapter,
        SandboxGamTransport,
    )
    from ..models import now
    from ..storage import SqliteStorage

    storage = SqliteStorage(":memory:")
    out: list[tuple[str, Any, dict[str, Any]]] = [
        (f"{key} (sandbox)", t, {}) for key, t in EXECUTION_TYPES.items()
    ]
    connections = Connections(storage, now, lambda: "reg:check")
    connections.save(Connection(connection_id="display", name="GAM", type="gam", channels=["display"]))
    connections.save(Connection(connection_id="rest", name="OMS", type="opendirect", default=True))
    out.append(
        (
            "router over gam + opendirect (sandbox)",
            ExecutionRouter(connections, GamAdapter(SandboxGamTransport())),
            {},
        )
    )
    return out


def builtins(kind: str) -> list[tuple[str, Any, dict[str, Any]]]:
    from ..adapters import DealsApiAdapter
    from ..modules import AudiencesModule, CreativesModule, RuleAgent

    if kind == "execution":
        return _connections()
    return {
        "demand": [
            ("deals_api (sandbox)", DealsApiAdapter(), {"unreachable": {"base_url": "http://127.0.0.1:9"}})
        ],
        "module": [
            ("audiences", AudiencesModule, {}),
            ("creatives", CreativesModule, {}),
        ],
        "agent": [("rules", RuleAgent(), {})],
    }[kind]


async def check(kind: str, candidate: Any, **options: Any) -> list[str]:
    from ..adapters import ExecutionType
    from . import check_adapter, check_agent, check_demand_adapter, check_execution_adapter, check_module

    if isinstance(candidate, ExecutionType):
        return await check_adapter(candidate)
    if kind == "execution":
        return await check_execution_adapter(candidate)
    if kind == "demand":
        return await check_demand_adapter(candidate, **options)
    if kind == "module":
        return await check_module(candidate)
    return await check_agent(candidate)


async def run(
    kind: str = "all",
    target: str | None = None,
    config: str | None = None,
    samples: str | None = None,
    unreachable: str | None = None,
) -> int:
    if target and kind == "all":
        print("Name the kind to check with --target: execution, demand, module or agent.", file=sys.stderr)
        return 2
    runs: list[tuple[str, str, Any, dict[str, Any]]] = []
    if target:
        obj = load(target)
        candidate = obj if kind == "module" else build(obj)
        options: dict[str, Any] = {}
        if kind == "demand":
            options = {
                "config": json.loads(config) if config else None,
                "samples": load(samples) if samples else None,
                "unreachable": json.loads(unreachable) if unreachable else None,
            }
        runs.append((kind, target, candidate, options))
    else:
        for k in KINDS if kind == "all" else (kind,):
            runs += [(k, label, c, o) for label, c, o in builtins(k)]

    failed = 0
    for k, label, candidate, options in runs:
        problems = await check(k, candidate, **options)
        print(f"{k:<10} {label:<28} {'passed' if not problems else 'FAILED'}")
        for p in problems:
            print(f"           - {p}")
        failed += bool(problems)
    print(f"\nconformance: {len(runs) - failed} of {len(runs)} passed")
    return 1 if failed else 0
