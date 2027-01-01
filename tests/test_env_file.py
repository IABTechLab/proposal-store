"""Settings from a .env file: read on start, never over a variable already in the environment."""

from __future__ import annotations

import os
import re
from dataclasses import fields
from pathlib import Path

import pytest

from proposal_store.cli import main
from proposal_store.config import Settings, load_env_file

STORE = Path(__file__).resolve().parents[1]


@pytest.fixture
def clean_env(monkeypatch):
    """Leave the environment as it was, whatever a test loads into it."""
    before = dict(os.environ)
    yield monkeypatch
    os.environ.clear()
    os.environ.update(before)


def test_values_are_read_like_node_reads_them(tmp_path, clean_env):
    env = tmp_path / ".env"
    env.write_text(
        "# a comment\n"
        "PS_PLAIN=hello\n"
        'PS_QUOTED="Harbor\'s OMS"\n'
        "PS_SINGLE='a # not a comment'\n"
        "PS_TRAILING=value # a comment\n"
        "PS_EMPTY=\n"
        "export PS_EXPORTED=yes\n"
        "PS_SPACED = spaced value\n"
        'PS_MULTI="line1\\nline2"\n'
        "not a setting\n"
    )
    added = load_env_file(env)
    assert added == {
        "PS_PLAIN": "hello",
        "PS_QUOTED": "Harbor's OMS",
        "PS_SINGLE": "a # not a comment",
        "PS_TRAILING": "value",
        "PS_EMPTY": "",
        "PS_EXPORTED": "yes",
        "PS_SPACED": "spaced value",
        "PS_MULTI": "line1\nline2",
    }
    assert os.environ["PS_QUOTED"] == "Harbor's OMS"


def test_the_environment_wins_and_a_missing_file_is_fine(tmp_path, clean_env):
    clean_env.setenv("PROPOSAL_STORE_AGENT", "")  # e.g. PROPOSAL_STORE_AGENT= ./run.sh
    env = tmp_path / ".env"
    env.write_text("PROPOSAL_STORE_AGENT=rules\nPROPOSAL_STORE_EXECUTION=opendirect\n")
    assert load_env_file(env) == {"PROPOSAL_STORE_EXECUTION": "opendirect"}
    settings = Settings.from_env()
    assert (settings.agent, settings.execution) == ("", "opendirect")
    assert load_env_file(tmp_path / "missing.env") == {}


def test_the_command_line_reads_it(tmp_path, clean_env):
    clean_env.delenv("PROPOSAL_STORE_EXECUTION_LABEL", raising=False)
    env = tmp_path / "store.env"
    env.write_text("PROPOSAL_STORE_EXECUTION_LABEL=Harbor's OMS\n")
    assert main(["--env-file", str(env), "schema", "--out", str(tmp_path / "schema")]) == 0
    assert Settings.from_env().execution_label == "Harbor's OMS"


def test_the_example_lists_every_setting():
    example = (STORE / ".env.example").read_text()
    named = set(re.findall(r"PROPOSAL_STORE_([A-Z_]+)=", example))
    assert named == {f.name.upper() for f in fields(Settings)}
    assert ".env" in (STORE / ".gitignore").read_text().split()  # it can hold secrets
