"""The JSON Schemas in schema/ are generated from the models.

When a model changes, regenerate them, from this folder:
    uv run proposal-store schema --out schema
"""

from __future__ import annotations

from pathlib import Path

from proposal_store.cli import main

STORE = Path(__file__).resolve().parents[1]
SCHEMA = STORE / "schema"


def test_committed_schemas_match_the_models(tmp_path):
    assert main(["--env-file", str(tmp_path / "none.env"), "schema", "--out", str(tmp_path)]) == 0
    generated = {p.name: p.read_text() for p in sorted(tmp_path.glob("*.schema.json"))}
    assert generated
    committed = {p.name: p.read_text() for p in sorted(SCHEMA.glob("*.schema.json"))}
    assert sorted(committed) == sorted(generated), "schema files differ in name"
    stale = [name for name in generated if committed[name] != generated[name]]
    assert not stale, f"regenerate {', '.join(stale)} (see this file's docstring)"
