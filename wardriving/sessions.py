# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Wardriving session slots (F10).

Regions can cap the number of concurrently ACTIVE wardrivers (the
session-slot concept) to avoid mesh congestion. A client starts a session
before reporting, heartbeats it implicitly via reports, and ends it when done.
Sessions older than SESSION_TTL_S are considered expired automatically.
"""
from __future__ import annotations

import time

SESSION_SCHEMA = """
CREATE TABLE IF NOT EXISTS ward_sessions (
    id          INTEGER PRIMARY KEY,
    client_id   TEXT NOT NULL UNIQUE,
    name        TEXT,
    started_ts  INTEGER NOT NULL,
    last_seen   INTEGER NOT NULL,
    ended_ts    INTEGER,
    ride_id     INTEGER
);
CREATE INDEX IF NOT EXISTS idx_sessions_last ON ward_sessions(last_seen);
"""

DEFAULT_SLOTS = 0            # 0 = unlimited
SESSION_TTL_MS = 30 * 60_000 # an idle session expires after 30 min


class SessionManager:
    def __init__(self, db, max_slots: int = DEFAULT_SLOTS,
                 ttl_ms: int = SESSION_TTL_MS):
        self.db = db
        self.max_slots = int(max_slots)
        self.ttl_ms = ttl_ms
        with db.conn() as c:
            c.executescript(SESSION_SCHEMA)

    def _expire_stale(self, c) -> None:
        cutoff = int(time.time() * 1000) - self.ttl_ms
        c.execute("UPDATE ward_sessions SET ended_ts=? WHERE ended_ts IS NULL AND last_seen < ?",
                  (int(time.time() * 1000), cutoff))

    def active_count(self) -> int:
        with self.db.conn() as c:
            self._expire_stale(c)
            return c.execute(
                "SELECT COUNT(*) n FROM ward_sessions WHERE ended_ts IS NULL"
            ).fetchone()["n"]

    def start(self, client_id: str, name: str | None = None,
              ride_id: int | None = None) -> dict:
        """Start (or resume) a session for this client. Enforces slot cap."""
        now = int(time.time() * 1000)
        with self.db.conn() as c:
            self._expire_stale(c)
            existing = c.execute(
                "SELECT id FROM ward_sessions WHERE client_id=? AND ended_ts IS NULL",
                (client_id,),
            ).fetchone()
            if existing:
                c.execute("UPDATE ward_sessions SET last_seen=?, name=COALESCE(?,name), "
                          "ride_id=COALESCE(?,ride_id) WHERE id=?",
                          (now, name, ride_id, existing["id"]))
                return {"ok": True, "resumed": True, "session_id": existing["id"],
                        "active": self.active_count()}
            if self.max_slots > 0:
                n = c.execute(
                    "SELECT COUNT(*) n FROM ward_sessions WHERE ended_ts IS NULL"
                ).fetchone()["n"]
                if n >= self.max_slots:
                    return {"ok": False, "error": "slots_full",
                            "message": f"all {self.max_slots} wardriving slots are in use — try later"}
            # A prior ENDED session for this client may still hold the UNIQUE
            # client_id row. Re-open it (UPDATE ended_ts=NULL) instead of
            # INSERTing a duplicate (which would violate UNIQUE → 500).
            ended = c.execute(
                "SELECT id FROM ward_sessions WHERE client_id=? AND ended_ts IS NOT NULL ORDER BY id DESC LIMIT 1",
                (client_id,),
            ).fetchone()
            if ended:
                c.execute(
                    "UPDATE ward_sessions SET ended_ts=NULL, started_ts=?, last_seen=?, "
                    "name=COALESCE(?,name), ride_id=COALESCE(?,ride_id) WHERE id=?",
                    (now, now, name, ride_id, ended["id"]))
                return {"ok": True, "resumed": False, "session_id": ended["id"],
                        "active": self.active_count()}
            cur = c.execute(
                "INSERT INTO ward_sessions (client_id, name, started_ts, last_seen, ride_id) "
                "VALUES (?,?,?,?,?)", (client_id, name, now, now, ride_id))
            return {"ok": True, "resumed": False, "session_id": cur.lastrowid,
                    "active": self.active_count()}

    def touch(self, client_id: str) -> None:
        """Reports call this so an active session stays fresh."""
        now = int(time.time() * 1000)
        with self.db.conn() as c:
            c.execute("UPDATE ward_sessions SET last_seen=? WHERE client_id=? AND ended_ts IS NULL",
                      (now, client_id))

    def end(self, client_id: str) -> bool:
        now = int(time.time() * 1000)
        with self.db.conn() as c:
            cur = c.execute(
                "UPDATE ward_sessions SET ended_ts=? WHERE client_id=? AND ended_ts IS NULL",
                (now, client_id))
            return cur.rowcount > 0

    def list_active(self) -> list[dict]:
        with self.db.conn() as c:
            self._expire_stale(c)
            rows = c.execute(
                "SELECT id, client_id, name, started_ts, last_seen FROM ward_sessions "
                "WHERE ended_ts IS NULL ORDER BY started_ts").fetchall()
        return [dict(r) for r in rows]
