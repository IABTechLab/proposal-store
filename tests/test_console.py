"""The console: native ES modules served by the store."""

from __future__ import annotations

import re
from pathlib import Path

import httpx
import pytest
from conftest import make_store

from proposal_store.api import create_app
from proposal_store.models import LineItem

CONSOLE = Path(__file__).resolve().parents[1] / "src" / "proposal_store" / "api" / "console"


@pytest.fixture
def client(clock, gam, deals):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(make_store(clock, gam, deals))),
        base_url="http://store.test",
    )


async def test_the_page_loads_its_modules_and_styles(client):
    page = await client.get("/")
    assert page.status_code == 200
    assert '<script type="module" src="console/assets/js/app.js">' in page.text
    for path in (
        "/console/assets/js/app.js",
        "/console/assets/js/views/reports.js",
        "/console/assets/styles/tokens.css",
    ):
        r = await client.get(path)
        assert r.status_code == 200 and r.headers["cache-control"] == "no-cache", path
    assert "javascript" in (await client.get("/console/assets/js/app.js")).headers["content-type"]
    assert (await client.get("/console/assets/js/../../app.py")).status_code == 404


def test_every_module_import_points_at_a_file_that_exports_it():
    js = CONSOLE / "assets" / "js"
    exported = {
        f.resolve(): set(
            re.findall(r"^export (?:async function|function|const|let)\s+([\w$]+)", f.read_text(), re.M)
        )
        for f in js.rglob("*.js")
    }
    for f in js.rglob("*.js"):
        for names, path in re.findall(r'^import \{ ([^}]*) \} from "([^"]+)";', f.read_text(), re.M):
            target = (f.parent / path).resolve()
            assert target in exported, f"{f.name}: {path} does not exist"
            for name in (n.strip() for n in names.split(",")):
                assert name in exported[target], f"{f.name}: {path} does not export {name}"


def test_the_line_item_page_accounts_for_every_field_a_line_can_hold():
    """Each one is a spec field the page lists (spec.js), a channel's profile, or the store's own."""
    js = CONSOLE / "assets" / "js"
    spec = (js / "spec.js").read_text()
    lines = spec[spec.index("export const LINE_ITEM") : spec.index("export const SHARED")]
    listed = {n.removesuffix("[]") for n in re.findall(r'^    \{name: "([^"]+)"', lines, re.M)}
    profiles = set(re.findall(r"^  (\w+): \{section", spec[spec.index("export const PROFILES") :], re.M))
    own = re.search(r"STORE_LINE = \[(.*)\]", (js / "views" / "line.js").read_text())
    assert own and set(LineItem.model_fields) - {"remaining_units"} <= listed | profiles | set(
        re.findall(r'"(\w+)"', own[1])
    )
