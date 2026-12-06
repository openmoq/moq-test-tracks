# Copyright (c) OpenMOQ contributors.
# This source code is licensed under the Apache 2.0 license found in the
# LICENSE file in the root directory of this source tree.

# SQLite store for revoked token ids, the audit log and quiet windows. Tokens
# verify without it; losing it loses revocations and history, not access.

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from contextlib import closing
from pathlib import Path

QUIET_KEEP_S = 7 * 86400
QUIET_KINDS = ("shared", "quiet_host")
# Added to an existing quiet table at startup.
QUIET_ADDED = {"kind": "TEXT NOT NULL DEFAULT 'shared'", "allow": "TEXT NOT NULL DEFAULT '[]'"}

SCHEMA = """
DROP TABLE IF EXISTS keys;
CREATE TABLE IF NOT EXISTS revoked (
    id TEXT PRIMARY KEY,
    time REAL NOT NULL,
    reason TEXT
);
CREATE TABLE IF NOT EXISTS audit (
    time REAL NOT NULL,
    key_id TEXT,
    ip TEXT,
    action TEXT NOT NULL,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS quiet (
    id TEXT PRIMARY KEY,
    starts REAL NOT NULL,
    ends REAL,
    reason TEXT NOT NULL,
    owner TEXT NOT NULL,
    created REAL NOT NULL,
    kind TEXT NOT NULL DEFAULT 'shared',
    allow TEXT NOT NULL DEFAULT '[]'
);
"""


class Db:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, closing(self._connect()) as c, c:
            c.executescript(SCHEMA)
            have = {row["name"] for row in c.execute("PRAGMA table_info(quiet)")}
            for name, definition in QUIET_ADDED.items():
                if name not in have:
                    c.execute(f"ALTER TABLE quiet ADD COLUMN {name} {definition}")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn

    def execute(self, sql: str, params: tuple = ()) -> int:
        with self._lock, closing(self._connect()) as c, c:
            return c.execute(sql, params).rowcount

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with closing(self._connect()) as c:
            return c.execute(sql, params).fetchall()

    def audit(self, action: str, key_id: str | None, ip: str | None, detail: str = "") -> None:
        self.execute(
            "INSERT INTO audit (time, key_id, ip, action, detail) VALUES (?, ?, ?, ?, ?)",
            (time.time(), key_id, ip, action, detail),
        )

    def add_quiet(
        self,
        starts: float,
        ends: float | None,
        reason: str,
        owner: str,
        kind: str = "shared",
        allow: tuple[str, ...] = (),
    ) -> str:
        """Records a window, and drops windows that ended over QUIET_KEEP_S ago."""
        quiet_id = "q_" + secrets.token_hex(6)
        self.execute("DELETE FROM quiet WHERE ends < ?", (time.time() - QUIET_KEEP_S,))
        self.execute(
            "INSERT INTO quiet (id, starts, ends, reason, owner, created, kind, allow)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (quiet_id, starts, ends, reason, owner, time.time(), kind, json.dumps(list(allow))),
        )
        return quiet_id

    def quiet(self, since: float, until: float) -> list[sqlite3.Row]:
        """Quiet windows that overlap [since, until), earliest first."""
        return self.query(
            "SELECT * FROM quiet WHERE starts < ? AND (ends IS NULL OR ends > ?) ORDER BY starts",
            (until, since),
        )

    def quiet_host_at(self, t: float) -> list[sqlite3.Row]:
        """Quiet-host windows active at t, earliest first."""
        return self.query(
            "SELECT * FROM quiet WHERE kind = 'quiet_host' AND starts <= ?"
            " AND (ends IS NULL OR ends > ?) ORDER BY starts",
            (t, t),
        )
