# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for scheduled traceroute sweep (F6)."""
import threading
import time

from wardriving.db import DB
from wardriving.sweep import TraceSweeper, recent_sweeps


class FakeTracerouter:
    def __init__(self, results=None, cooldown_once=False):
        self.results = results or {}
        self.cooldown_once = cooldown_once
        self.calls = []

    def trace(self, n):
        self.calls.append(n)
        if self.cooldown_once and len(self.calls) == 1:
            return {"ok": False, "error": "cooldown", "wait_s": 1}
        return self.results.get(n, {"ok": True, "hops": 2, "route": [1, 2]})


NODE = {"long_name": None, "short_name": None, "last_alt": None}


def test_online_nodes(db: DB):
    now = int(time.time() * 1000)
    db.upsert_node({**NODE, "node_num": 0x11, "last_lat": 43.0, "last_lon": -78.9,
                    "last_seen": now})
    db.upsert_node({**NODE, "node_num": 0x22, "last_lat": 43.1, "last_lon": -78.8,
                    "last_seen": now - 10 * 3600 * 1000})   # stale
    s = TraceSweeper(db, None, interval_mins=60, node_online_secs=7200)
    assert s.online_nodes() == [0x11]


def test_sweep_once_records_results(db: DB):
    now = int(time.time() * 1000)
    db.upsert_node({**NODE, "node_num": 0x33, "last_lat": 43.0, "last_lon": -78.9,
                    "last_seen": now})
    tr = FakeTracerouter()
    stop = threading.Event()
    s = TraceSweeper(db, tr, stop_event=stop, interval_mins=60)
    summary = s.sweep_once()
    stop.set()
    assert summary["targets"] == 1 and summary["traced"] == 1 and summary["ok"] == 1
    rows = recent_sweeps(db)
    assert len(rows) == 1
    assert rows[0]["node_num"] == 0x33 and rows[0]["ok"] == 1
    assert rows[0]["route"] == [1, 2]


def test_sweep_handles_cooldown_and_no_radio(db: DB):
    now = int(time.time() * 1000)
    db.upsert_node({**NODE, "node_num": 0x44, "last_lat": 43.0, "last_lon": -78.9,
                    "last_seen": now})
    tr = FakeTracerouter(results={0x44: {"ok": False, "error": "no_radio"}})
    s = TraceSweeper(db, tr, interval_mins=60)
    summary = s.sweep_once()
    assert summary["skipped"] == 1 and summary["traced"] == 0


def test_endpoint_empty(client):
    r = client.get("/api/sweeps")
    j = r.get_json()
    assert r.status_code == 200 and j["ok"] is True and j["sweeps"] == []


def test_start_trace_sweep_disabled_when_zero(tmp_path):
    """F6 wiring: no TraceSweeper when WARD_TRACE_SWEEP_MINS=0 (no NameError path)."""
    from wardriving.app import start_trace_sweep
    ext = {"sweep_mins": 0, "db": None, "tracerouter": None}
    assert start_trace_sweep(ext) is None
    assert "sweeper" not in ext


def test_start_trace_sweep_uses_ext_tracerouter(db):
    """F6 wiring: sweep starts and is driven by ext['tracerouter'] (regression for the
    bare-name NameError that hit at runtime once WARD_TRACE_SWEEP_MINS>0)."""
    from wardriving.app import start_trace_sweep
    tr = FakeTracerouter()
    stop = threading.Event()
    ext = {"sweep_mins": 60, "db": db, "tracerouter": tr}
    sweeper = start_trace_sweep(ext, stop)
    assert sweeper is not None and sweeper.tracerouter is tr
    stop.set()
    sweeper.stop.set()
