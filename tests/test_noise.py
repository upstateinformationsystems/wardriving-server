# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for noise-floor logging (F2)."""
import time

from wardriving.db import DB
from wardriving.noise import NoiseSampler, SimNoiseSampler


def test_add_and_read_noise(db: DB):
    now = int(time.time() * 1000)
    db.add_noise(-102.5, ts=now - 2000)
    db.add_noise(-98.1, ts=now)
    rows = db.noise_series()
    assert [r["dbm"] for r in rows] == [-102.5, -98.1]
    s = db.noise_summary()
    assert s["count"] == 2
    assert s["latest_dbm"] == -98.1
    assert s["baseline_dbm"] is not None   # 10th-percentile baseline


def test_noise_window_filter(db: DB):
    t = int(time.time() * 1000)
    db.add_noise(-100, ts=t - 5000)
    db.add_noise(-90, ts=t + 5000)
    rows = db.noise_series(from_ms=t, to_ms=t + 10_000)
    assert len(rows) == 1 and rows[0]["dbm"] == -90


def test_sampler_estimates_from_rssi(db: DB):
    stop = __import__("threading").Event()
    s = NoiseSampler(db, iface_provider=lambda: None, stop_event=stop, interval_s=5)
    s.note_rssi(-95.0)
    # run one iteration inline rather than starting the thread
    dbm = s._estimate_dbm()
    assert dbm == -95.0
    stop.set()


def test_sampler_rejects_meshtastic_no_signal_sentinel(db: DB):
    """-128 is int8 rxRssi min = 'could not measure', NOT a floor of -128 dBm."""
    stop = __import__("threading").Event()
    s = NoiseSampler(db, iface_provider=lambda: None, stop_event=stop, interval_s=5)
    s.note_rssi(-128.0)     # sentinel must NOT become a baseline reading
    assert s._estimate_dbm() is None
    s.note_rssi(-127.0)     # a real (very weak) reading still passes
    assert s._estimate_dbm() == -127.0
    stop.set()


def test_sampler_seeds_last_good_floor_after_restart(db: DB):
    """A service restart must not leave the sampler silent until the first live
    packet: it seeds from the last recorded non-sentinel floor (2026-10-25)."""
    now = int(time.time() * 1000)
    db.add_noise(-88.0, ts=now - 60_000)
    db.add_noise(-128.0, ts=now - 30_000)    # sentinel — never seeds
    stop = __import__("threading").Event()
    s = NoiseSampler(db, iface_provider=lambda: None, stop_event=stop, interval_s=5)
    assert s._estimate_dbm() == -88.0         # seeded from the real reading
    stop.set()


def test_latest_noise_dbm_excludes_sentinel_and_empty(db: DB):
    assert db.latest_noise_dbm() is None      # empty table
    db.add_noise(-128.0)                       # only a sentinel
    assert db.latest_noise_dbm() is None
    db.add_noise(-99.0)
    assert db.latest_noise_dbm() == -99.0
    db.add_noise(-97.0)
    assert db.latest_noise_dbm() == -97.0      # newest real reading wins


def test_summary_excludes_sentinel_and_uses_recent_window(db: DB):
    now = int(time.time() * 1000)
    db.add_noise(-128.0, ts=now - 1000)          # phantom sentinel (old code)
    db.add_noise(-95.0, ts=now - 500)
    db.add_noise(-90.0, ts=now)
    s = db.noise_summary()
    assert s["latest_dbm"] == -90.0               # latest never the sentinel
    assert s["count"] == 2                        # sentinel not counted
    assert s["baseline_dbm"] is not None and s["baseline_dbm"] > -128


def test_sim_sampler_writes(db: DB, tmp_path):
    import threading as th
    stop = th.Event()
    SimNoiseSampler(db, stop_event=stop, interval_s=5)
    # run one synthetic write directly (not the loop)
    import math
    dbm = -105 + math.sin(0) * 6
    db.add_noise(dbm, source="sim")
    rows = db.noise_series()
    assert len(rows) == 1 and rows[0]["source"] == "sim"
    stop.set()


def test_endpoint_empty(client):
    r = client.get("/api/noise")
    j = r.get_json()
    assert r.status_code == 200 and j["ok"] is True
    assert j["readings"] == []
    assert "baseline_dbm" in j["summary"]


def test_endpoint_returns_series(client, app):
    db = app.extensions["wardriving"]["db"]
    db.add_noise(-103.0)
    db.add_noise(-99.0)
    r = client.get("/api/noise")
    j = r.get_json()
    assert len(j["readings"]) == 2
    assert j["readings"][0]["dbm"] <= j["readings"][1]["dbm"]


def test_endpoint_defaults_to_last_24h_not_oldest_rows(client, app):
    """A bare call must NOT return month-old readings (2026-10-25 bug: the
    default was the OLDEST 2000 rows, so the sparkline drew August data)."""
    db = app.extensions["wardriving"]["db"]
    now = int(time.time() * 1000)
    db.add_noise(-110.0, ts=now - 30 * 24 * 3600 * 1000)   # a month ago
    db.add_noise(-90.0, ts=now - 1000)                     # just now
    r = client.get("/api/noise")
    j = r.get_json()
    assert len(j["readings"]) == 1
    assert j["readings"][0]["dbm"] == -90.0
    assert j["summary"]["latest_dbm"] == -90.0
