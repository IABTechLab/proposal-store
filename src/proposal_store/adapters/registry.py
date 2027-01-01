"""Finds the execution adapters: every folder here with a `connect.py`, and any installed package that
offers one under the `proposal_store.execution` entry point. Nothing is registered by hand."""

from __future__ import annotations

from importlib import import_module
from importlib.metadata import entry_points
from pathlib import Path

from .types import ExecutionType

GROUP = "proposal_store.execution"


def _add(found: dict[str, ExecutionType], adapter: object, where: str) -> None:
    if not isinstance(adapter, ExecutionType):
        raise TypeError(f"{where} is not an ExecutionType")
    if adapter.key in found:
        raise ValueError(f"{where}: there is already an adapter called {adapter.key!r}")
    found[adapter.key] = adapter


def discover() -> dict[str, ExecutionType]:
    """Every adapter by its key, in the order the console lists them."""
    found: dict[str, ExecutionType] = {}
    for file in sorted(Path(__file__).parent.glob("*/connect.py")):
        name = f"{__package__}.{file.parent.name}.connect"
        _add(found, getattr(import_module(name), "ADAPTER", None), f"{name}.ADAPTER")
    for entry in sorted(entry_points(group=GROUP), key=lambda e: e.name):
        _add(found, entry.load(), f"{GROUP} entry point {entry.name}")
    return dict(sorted(found.items(), key=lambda kv: kv[1].label.lower()))


EXECUTION_TYPES = discover()
