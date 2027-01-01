"""SQLite storage: JSON documents per collection, an append-only event log and API keys.

One connection, guarded by a lock; every write runs inside `transaction()` with
BEGIN IMMEDIATE so two accepts racing for the same inventory serialise. Pass
":memory:" for tests.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
  collection TEXT NOT NULL,
  id         TEXT NOT NULL,
  body       TEXT NOT NULL,
  PRIMARY KEY (collection, id)
);
CREATE TABLE IF NOT EXISTS events (
  seq      INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT NOT NULL UNIQUE,
  subject  TEXT NOT NULL,
  kind     TEXT NOT NULL,
  actor    TEXT NOT NULL,
  data     TEXT NOT NULL,
  at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_subject ON events (subject, seq);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
  BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
  BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TABLE IF NOT EXISTS api_keys (
  key_hash   TEXT PRIMARY KEY,
  key_prefix TEXT NOT NULL,
  kind       TEXT NOT NULL,
  subject    TEXT NOT NULL,
  label      TEXT,
  created_at TEXT NOT NULL,
  revoked_at TEXT
);
"""


class SqliteStorage:
    def __init__(self, path: str = ":memory:") -> None:
        self.path = path
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._depth = 0
        if path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        with self._lock:
            outer = self._depth == 0
            if outer:
                self._db.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield
            except BaseException:
                self._depth -= 1
                if outer:
                    self._db.execute("ROLLBACK")
                raise
            self._depth -= 1
            if outer:
                self._db.execute("COMMIT")

    # --- documents ---------------------------------------------------------

    def get(self, collection: str, id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT body FROM documents WHERE collection = ? AND id = ?", (collection, id)
            ).fetchone()
        return json.loads(row["body"]) if row else None

    def put(self, collection: str, id: str, body: dict[str, Any]) -> None:
        with self.transaction():
            self._db.execute(
                "INSERT INTO documents (collection, id, body) VALUES (?, ?, ?) "
                "ON CONFLICT (collection, id) DO UPDATE SET body = excluded.body",
                (collection, id, json.dumps(body, default=_json_default)),
            )

    def insert(self, collection: str, id: str, body: dict[str, Any]) -> bool:
        """Insert unless the id exists. Returns False when it already did."""
        with self.transaction():
            cur = self._db.execute(
                "INSERT OR IGNORE INTO documents (collection, id, body) VALUES (?, ?, ?)",
                (collection, id, json.dumps(body, default=_json_default)),
            )
        return cur.rowcount == 1

    def delete(self, collection: str, id: str) -> bool:
        with self.transaction():
            cur = self._db.execute("DELETE FROM documents WHERE collection = ? AND id = ?", (collection, id))
        return cur.rowcount == 1

    def delete_below(self, collection: str, field: str, limit: float) -> int:
        """Delete the documents whose number `field` is below `limit`. Returns how many."""
        if not field.isidentifier():
            raise ValueError(f"bad filter field {field!r}")
        with self.transaction():
            cur = self._db.execute(
                f"DELETE FROM documents WHERE collection = ? AND json_extract(body, '$.{field}') < ?",
                (collection, limit),
            )
        return cur.rowcount

    def list(self, collection: str, **where: Any) -> list[dict[str, Any]]:
        sql = "SELECT body FROM documents WHERE collection = ?"
        args: list[Any] = [collection]
        for path, value in where.items():
            if not path.replace("__", "").replace("_", "").isalnum():
                raise ValueError(f"bad filter field {path!r}")
            sql += f" AND json_extract(body, '$.{path.replace('__', '.')}') = ?"
            args.append(value)
        sql += " ORDER BY rowid"
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [json.loads(r["body"]) for r in rows]

    # --- events ------------------------------------------------------------

    def append_event(self, event: dict[str, Any]) -> int:
        with self.transaction():
            cur = self._db.execute(
                "INSERT INTO events (event_id, subject, kind, actor, data, at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    event["event_id"],
                    event["subject"],
                    event["kind"],
                    event["actor"],
                    json.dumps(event.get("data", {}), default=_json_default),
                    _iso(event["at"]),
                ),
            )
        return int(cur.lastrowid or 0)

    def events(self, subject: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        sql = "SELECT * FROM events"
        args: list[Any] = []
        if subject:
            sql += " WHERE subject = ?"
            args.append(subject)
            sql += " ORDER BY seq ASC LIMIT ?"
        else:
            sql += " ORDER BY seq DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [{**dict(r), "data": json.loads(r["data"])} for r in rows]

    # --- api keys ----------------------------------------------------------

    def put_key(self, row: dict[str, Any]) -> None:
        with self.transaction():
            self._db.execute(
                "INSERT INTO api_keys (key_hash, key_prefix, kind, subject, label, created_at) "
                "VALUES (:key_hash, :key_prefix, :kind, :subject, :label, :created_at)",
                row,
            )

    def find_key(self, key_hash: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM api_keys WHERE key_hash = ? AND revoked_at IS NULL", (key_hash,)
            ).fetchone()
        return dict(row) if row else None

    def list_keys(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT key_prefix, kind, subject, label, created_at, revoked_at "
                "FROM api_keys ORDER BY created_at"
            ).fetchall()
        return [dict(r) for r in rows]

    def revoke_key(self, key_prefix: str, at: str) -> int:
        with self.transaction():
            cur = self._db.execute(
                "UPDATE api_keys SET revoked_at = ? WHERE key_prefix = ? AND revoked_at IS NULL",
                (at, key_prefix),
            )
        return cur.rowcount

    def count_keys(self, kind: str) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*) AS n FROM api_keys WHERE kind = ? AND revoked_at IS NULL", (kind,)
            ).fetchone()
        return int(row["n"])


def _iso(value: Any) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _json_default(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    raise TypeError(f"cannot serialise {type(value).__name__}")
