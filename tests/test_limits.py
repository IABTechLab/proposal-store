"""Request limits, naming the version to accept, and backups."""

from __future__ import annotations

import sqlite3

import httpx
import pytest
from conftest import make_store
from test_passport import COMMIT, env  # noqa: F401

from proposal_store.api import create_app
from proposal_store.cli import main
from proposal_store.core.limits import RateLimiter
from proposal_store.errors import RateLimited


def test_a_limit_ends_with_the_minute_and_is_kept_per_company():
    at = [0.0]
    limit = RateLimiter(2, lambda: at[0])
    limit.take("buyer:alpha")
    limit.take("buyer:alpha")
    at[0] = 45
    with pytest.raises(RateLimited) as no:
        limit.take("buyer:alpha")
    assert no.value.details["retry_after"] == 15
    limit.take("buyer:beta")
    at[0] = 60
    limit.take("buyer:alpha")
    for _ in range(1000):
        RateLimiter(0).take("buyer:alpha")
    with pytest.raises(ValueError):
        RateLimiter(-1)


async def test_buyers_are_limited_and_the_sellers_team_is_not(env):  # noqa: F811
    env.store.limiter = RateLimiter(2, lambda: 0.0)
    path = f"/op/v1/proposals/{env.volt}"
    assert [(await env.call("GET", path, env.proof())).status_code for _ in range(2)] == [200, 200]
    r = await env.call("GET", path, env.proof())  # a fresh passport shares the company's count
    assert r.status_code == 429 and r.headers["retry-after"] == "60" and r.json()["error"] == "rate_limited"
    key = env.store.identity.mint_key("operator", "t")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(env.store)), base_url="http://store"
    ) as web:
        for _ in range(5):
            r = await web.get("/admin/v1/buyers", headers={"authorization": f"Bearer {key}"})
            assert r.status_code == 200


async def test_accepting_names_the_version_that_was_read(env):  # noqa: F811
    path = f"/op/v1/proposals/{env.volt}/accept"
    r = await env.call("POST", path, env.proof(), {k: v for k, v in COMMIT.items() if k != "version"})
    assert r.status_code == 422 and r.json()["details"] == {"reason": "version_required", "version": 1}
    assert not env.store.book.bookings()
    assert (await env.call("POST", path, env.proof(), COMMIT)).status_code == 201


def test_a_backup_of_a_running_store_opens_as_a_store(tmp_path, clock, gam, deals, capsys):
    live, copy = tmp_path / "live.db", tmp_path / "copy.db"
    store = make_store(clock, gam, deals, db=str(live))
    store.identity.mint_key("operator", "before")
    args = ["--env-file", str(tmp_path / "none"), "backup", "--db", str(live)]
    assert main([*args, str(copy)]) == 0
    assert copy.stat().st_mode & 0o777 == 0o600
    store.identity.mint_key("operator", "after")
    assert make_store(clock, gam, deals, db=str(copy)).storage.count_keys("operator") == 1

    was = copy.read_bytes()
    assert main([*args, str(copy)]) == 1 and copy.read_bytes() == was, "never writes over a file"
    assert main([*args, str(tmp_path / "no" / "folder.db")]) == 1
    assert main(["--env-file", "none", "backup", "--db", str(tmp_path / "typo.db"), str(tmp_path / "x")]) == 1
    assert not (tmp_path / "typo.db").exists() and not (tmp_path / "x").exists()

    broken = tmp_path / "broken.db"
    broken.write_bytes(b"not a database" * 500)
    args[-1] = str(broken)
    assert main([*args, str(tmp_path / "y")]) == 1 and not (tmp_path / "y").exists()
    with pytest.raises(sqlite3.DatabaseError):
        sqlite3.connect(broken).execute("select * from sqlite_master")
