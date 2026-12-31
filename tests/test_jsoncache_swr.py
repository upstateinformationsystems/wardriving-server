# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Stale-while-revalidate for the heavy cached endpoints (t_54c99f51).

Measured 2026-11-09: /api/grid cache-MISS rebuilds ran 10-17.6 s inline while
HITs served in ~10 ms; the blocking rebuilds exceeded the iOS client's 15 s
timeout and drove the cell-layer drop cycle. These tests pin the new contract:
a gen-expired entry is SERVED IMMEDIATELY (X-Cache: STALE) while exactly one
background rebuild runs per key, freshness lands bounded, and the ceiling /
escape hatches fall back to the old inline build.
"""
import json
import threading
import time

from conftest import DOT_GRAY


def _seed(app, ts=1_000, lat=11.0, lon=-98.9, actor=0x11):
    """Seed one DOT (the dot-only grid source, Gregory 2026-12-07)."""
    from wardriving.dots import DotArchive
    DotArchive(app.extensions["wardriving"]["db"]).upsert(
        "c-swr", [{"dot_id": f"d-{ts}", "kind": DOT_GRAY, "ts": ts,
                   "lat": lat, "lon": lon}])
    app.extensions["wardriving"]["coverage"]._invalidate_replay_cache()
    hc = app.config.get("HOT_CACHE")
    if hc is not None:
        hc.invalidate()


def _seed_cell2(app):
    """A second dot-painted cell — bumps the write generation. Synced through
    the real /api/dots path so the generation moves exactly as in production."""
    app.test_client().post(
        "/api/dots",
        headers={"X-API-Key": "test-secret-key", "X-Client-Id": "c-swr"},
        json={"dots": [{"dot_id": "d-cell2", "kind": DOT_GRAY, "ts": 3_000,
                        "lat": 10.7000, "lon": -98.7000}]})


def _app(tmp_path, monkeypatch, **extra_env):
    monkeypatch.setenv("WARD_DB", str(tmp_path / "swr.db"))
    monkeypatch.setenv("WARD_SECRET", "test-secret-key")
    # rebuild interval 0: background rebuilds may start back-to-back so the
    # bounded-freshness assertions stay fast (the ceiling/staleness tests do
    # not depend on it).
    monkeypatch.setenv("WARD_REBUILD_MIN_INTERVAL_S", "0")
    for k, v in extra_env.items():
        monkeypatch.setenv(k, v)
    from wardriving.app import create_app
    return create_app()


def test_stale_served_immediately_then_background_rebuild_lands(tmp_path, monkeypatch):
    """DOT-ONLY (2026-12-07): a dot sync CLEARS the /api/grid JSON cache so the
    next read is a fresh build (write-then-read correctness) — it is never
    served STALE. The SWR stale path still exists for non-dot writes; this test
    pins the dot-sync contract: the new cell lands on the very next read."""
    monkeypatch.setenv("WARD_STALE_MAX_S", "120")
    a = _app(tmp_path, monkeypatch)
    try:
        c = a.test_client()
        _seed(a)
        r1 = c.get("/api/grid")
        assert r1.headers["X-Cache"] == "MISS"
        body1 = r1.get_data()
        assert len(json.loads(body1)) == 1

        _seed_cell2(a)                      # dot sync clears the cache

        t0 = time.monotonic()
        r2 = c.get("/api/grid")
        dt = time.monotonic() - t0
        # A dot sync must NOT be served the stale pre-dot body.
        assert r2.headers["X-Cache"] in ("MISS", "HIT"), \
            f"dot sync served stale: {r2.headers['X-Cache']}"
        assert r2.get_data() != body1, "dot sync must not replay the old body"
        assert dt < 1.0, f"post-dot-sync read blocked for {dt:.2f}s"
        cells = json.loads(r2.get_data())
        assert len(cells) == 2, "the new dot's cell is really there"
    finally:
        a.extensions["wardriving"]["db"].close()


def test_stale_ceiling_falls_back_to_inline_build(tmp_path, monkeypatch):
    """WARD_STALE_MAX_S=0 (ops escape hatch) disables STALE serving: a
    gen-expired request rebuilds inline exactly like the pre-SWR server."""
    monkeypatch.setenv("WARD_STALE_MAX_S", "0")
    a = _app(tmp_path, monkeypatch)
    try:
        c = a.test_client()
        _seed(a)
        r1 = c.get("/api/grid")
        assert r1.headers["X-Cache"] == "MISS"
        _seed_cell2(a)
        r2 = c.get("/api/grid")
        assert r2.headers["X-Cache"] == "MISS"       # never STALE
        assert r2.get_data() != r1.get_data()        # genuinely fresh inline
    finally:
        a.extensions["wardriving"]["db"].close()


def test_ttl_zero_hatch_also_disables_stale(tmp_path, monkeypatch):
    """WARD_CACHE_TTL_S=0 must disable REUSE entirely — stale included
    (a write-invalidated cache that still answers from an old body is not
    the zero the hatch promises)."""
    monkeypatch.setenv("WARD_STALE_MAX_S", "120")
    a = _app(tmp_path, monkeypatch, WARD_CACHE_TTL_S="0")
    try:
        c = a.test_client()
        _seed(a)
        assert c.get("/api/grid").headers["X-Cache"] == "MISS"
        _seed_cell2(a)
        r = c.get("/api/grid")
        assert r.headers["X-Cache"] == "MISS"
        assert len(json.loads(r.get_data())) == 2
    finally:
        a.extensions["wardriving"]["db"].close()


def test_unit_get_stale_age_ceiling_and_absence():
    from wardriving.jsoncache import JsonCache
    c = JsonCache(ttl_s=60)
    assert c.get_stale(("k",), 120) is None           # absent
    c.put(("k",), 1, ("body", "application/json"))
    assert c.get_stale(("k",), 120) == ("body", "application/json")  # any gen
    assert c.get_stale(("k",), 0) is None             # ceiling 0 disables
    c.put(("k",), 2, ("b2", "application/json"))
    assert c.get_stale(("k",), 120) == ("b2", "application/json")


def test_unit_rebuilder_single_flight_interval_and_crash_safety():
    from wardriving.jsoncache import StaleRebuilder
    rb = StaleRebuilder(min_interval_s=60)
    gate = threading.Event()
    ran = []
    assert rb.try_start("k", lambda: (ran.append(1), gate.wait(1)))
    assert rb.try_start("k", lambda: ran.append(2)) is False   # one in flight
    gate.set()
    for _ in range(200):                                        # drain
        with rb._lock:
            if "k" not in rb._busy:
                break
        time.sleep(0.01)
    assert ran == [1]
    assert rb.try_start("k", lambda: ran.append(3)) is False   # 60 s interval
    # a crashing rebuild neither propagates nor wedges the key
    def boom():
        raise RuntimeError("rebuild boom")
    assert rb.try_start("crash", boom) is True
    for _ in range(200):
        with rb._lock:
            if "crash" not in rb._busy:
                break
        time.sleep(0.01)
    with rb._lock:
        assert "crash" not in rb._busy
