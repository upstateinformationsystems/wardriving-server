# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Scheduled traceroute sweep (F6).

A daemon loop that, every WARD_TRACE_SWEEP_MINS (default: off), walks the
known online nodes and runs a traceroute to each — respecting the Tracerouter's
firmware cooldown between sends. Results are recorded in trace_sweeps so path
data accumulates automatically instead of requiring a manual button tap.
"""
from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger("wardriving.sweep")

SWEEP_SCHEMA = """
CREATE TABLE IF NOT EXISTS trace_sweeps (
    id         INTEGER PRIMARY KEY,
    ts         INTEGER NOT NULL,          -- unix ms
    node_num   INTEGER NOT NULL,
    ok         INTEGER NOT NULL,
    hops       INTEGER,
    route_json TEXT,
    error      TEXT
);
"""

DEFAULT_SWEEP_MINS = 0     # 0 = disabled


class TraceSweeper(threading.Thread):
    def __init__(self, db, tracerouter, stop_event: threading.Event | None = None,
                 interval_mins: float = DEFAULT_SWEEP_MINS,
                 node_online_secs: int = 7200):
        super().__init__(daemon=True)
        self.db = db
        self.tracerouter = tracerouter
        self.stop = stop_event or threading.Event()
        self.interval_s = max(1.0, float(interval_mins) * 60.0)
        self.node_online_secs = node_online_secs
        self.last_summary: dict | None = None
        # sweep table lives alongside the core schema
        with db.conn() as c:
            c.executescript(SWEEP_SCHEMA)

    def online_nodes(self) -> list[int]:
        """Node nums seen within the online window."""
        cutoff_ms = int(time.time() * 1000) - self.node_online_secs * 1000
        with self.db.conn() as c:
            rows = c.execute(
                "SELECT DISTINCT node_num FROM nodes WHERE last_seen > ? AND last_lat IS NOT NULL",
                (cutoff_ms,),
            ).fetchall()
        return [r["node_num"] for r in rows]

    def record(self, node_num: int, result: dict) -> None:
        with self.db.conn() as c:
            c.execute(
                "INSERT INTO trace_sweeps (ts, node_num, ok, hops, route_json, error) "
                "VALUES (?,?,?,?,?,?)",
                (
                    int(time.time() * 1000),
                    int(node_num),
                    1 if result.get("ok") else 0,
                    result.get("hops"),
                    __import__("json").dumps(result.get("route") or []),
                    result.get("error"),
                ),
            )

    def sweep_once(self) -> dict:
        """One pass over online nodes. Skips politely when no radio is present."""
        targets = self.online_nodes()
        summary = {"targets": len(targets), "traced": 0, "ok": 0, "skipped": 0}
        for n in targets:
            if self.stop.is_set():
                break
            result = self.tracerouter.trace(n)
            if result.get("error") == "no_radio":
                summary["skipped"] += 1
                break                      # no radio this whole pass; don't hammer
            if result.get("error") == "cooldown":
                # wait out the firmware cooldown then retry once
                self.stop.wait(min(60.0, float(result.get("wait_s", 30)) + 1))
                if self.stop.is_set():
                    break
                result = self.tracerouter.trace(n)
            if result.get("error") in ("in_progress", "self", "busy"):
                continue
            self.record(n, result)
            summary["traced"] += 1
            if result.get("ok"):
                summary["ok"] += 1
        self.last_summary = {**summary, "ts": int(time.time() * 1000)}
        log.info("trace sweep: %s", self.last_summary)
        return self.last_summary

    def run(self):
        log.info("trace sweeper started (every %.0f min)", self.interval_s / 60)
        while not self.stop.is_set():
            self.stop.wait(self.interval_s)
            if self.stop.is_set():
                break
            try:
                self.sweep_once()
            except Exception:  # pragma: no cover
                log.exception("trace sweep failed")


def recent_sweeps(db, limit: int = 100) -> list[dict]:
    """Latest sweep results, newest first."""
    with db.conn() as c:
        c.executescript(SWEEP_SCHEMA)
        rows = c.execute(
            "SELECT ts, node_num, ok, hops, route_json, error "
            "FROM trace_sweeps ORDER BY ts DESC LIMIT ?", (limit,)
        ).fetchall()
    import json as _json
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["route"] = _json.loads(d.pop("route_json") or "[]")
        except Exception:
            d["route"] = []
        out.append(d)
    return out
