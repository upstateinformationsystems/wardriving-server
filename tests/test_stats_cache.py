# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Generation-keyed cache for /api/stats (perf review 2026-12-02, re-cut
2026-12-09 on the Option-B main).

/api/stats recomputes from a FULL observations scan (SELECT * + compute_stats)
— 0.8-1.2 s uncontended at ~31k prod rows for a 367-byte answer, and every
anonymous hit paid it (3.2-4.2 s under load, measured 2026-12-09). The
endpoint is now served through _json_cached with nodes-tight freshness params
(ttl <= 5 s, STALE ceiling 5 s, generation-keyed). These tests pin the
contract: MISS -> HIT serving with identical bodies, the cache layer changes
no content (compared against the WARD_CACHE_TTL_S=0 no-reuse escape hatch on
the same data), and a post-write poll lands the fresh counters bounded and
off the request path (SWR).
"""
import json
import time


def _app(tmp_path, monkeypatch, db_name="stats_cache.db", **extra_env):
    monkeypatch.setenv("WARD_DB", str(tmp_path / db_name))
    monkeypatch.setenv("WARD_SECRET", "test-secret-key")
    # rebuild interval 0: background rebuilds may start back-to-back so the
    # bounded-freshness assertions stay fast (same hatch the SWR tests use).
    monkeypatch.setenv("WARD_REBUILD_MIN_INTERVAL_S", "0")
    for k, v in extra_env.items():
        monkeypatch.setenv(k, v)
    from wardriving.app import create_app
    return create_app()


def _seed(cov, n=6, actor=0x11):
    for i in range(n):
        cov.add_observation({"ts": 1_000 + i, "src": "app", "actor_node": actor,
                             "listener_node": None, "lat": 43.0 + i * 0.001,
                             "lon": -78.9})


def test_stats_miss_then_hit_same_body(tmp_path, monkeypatch):
    a = _app(tmp_path, monkeypatch)
    try:
        _seed(a.extensions["wardriving"]["coverage"])
        c = a.test_client()
        r1 = c.get("/api/stats")
        assert r1.status_code == 200
        assert r1.headers["X-Cache"] == "MISS"
        r2 = c.get("/api/stats")
        assert r2.headers["X-Cache"] == "HIT"
        assert r1.get_data() == r2.get_data()
        # the served body is the sorted-compact json.dumps form
        assert r1.get_data() == json.dumps(
            json.loads(r1.get_data()), sort_keys=True,
            separators=(",", ":")).encode()
    finally:
        a.extensions["wardriving"]["db"].close()


def test_stats_cache_changes_no_content(tmp_path, monkeypatch):
    """Cached serving == the no-reuse handler (WARD_CACHE_TTL_S=0) on the
    same data: the cache layer must be content-transparent."""
    a_seed = _app(tmp_path, monkeypatch)
    _seed(a_seed.extensions["wardriving"]["coverage"])
    a_seed.extensions["wardriving"]["db"].close()
    a2 = _app(tmp_path, monkeypatch, db_name="stats_cache.db", WARD_CACHE_TTL_S="0")
    try:
        c = a2.test_client()
        r = c.get("/api/stats")
        assert r.headers["X-Cache"] == "MISS"      # reuse disabled -> inline
        uncached = json.loads(r.get_data())
        assert uncached["observations"] == 6       # seed persisted cross-app
    finally:
        a2.extensions["wardriving"]["db"].close()
    # the no-reuse env must NOT leak into the cached app (monkeypatch.setenv
    # persists for the whole test) — restore default TTL behavior for a3.
    monkeypatch.delenv("WARD_CACHE_TTL_S", raising=False)
    a3 = _app(tmp_path, monkeypatch, db_name="stats_cache.db")
    try:
        c = a3.test_client()
        r = c.get("/api/stats")
        assert r.headers["X-Cache"] == "MISS"      # first hit on this app
        cached = json.loads(r.get_data())
        r2 = c.get("/api/stats")
        assert r2.headers["X-Cache"] == "HIT"
        assert json.loads(r2.get_data()) == cached
    finally:
        a3.extensions["wardriving"]["db"].close()
    assert cached == uncached


def test_stats_post_write_refresh_within_swr_contract(tmp_path, monkeypatch):
    """After a write the previous body may be served NOW (STALE, request not
    blocked) but the fresh counters must land bounded, off the request path."""
    a = _app(tmp_path, monkeypatch)
    try:
        cov = a.extensions["wardriving"]["coverage"]
        _seed(cov, n=6)
        c = a.test_client()
        r1 = c.get("/api/stats")
        assert r1.headers["X-Cache"] == "MISS"
        before = json.loads(r1.get_data())["observations"]

        _seed(cov, n=4, actor=0x33)                # generation bumps

        t0 = time.monotonic()
        r2 = c.get("/api/stats")
        dt = time.monotonic() - t0
        # SWR: the old body returns immediately, not after an inline rebuild
        assert r2.headers["X-Cache"] == "STALE"
        assert r2.get_data() == r1.get_data()
        assert dt < 1.0, f"STALE path still blocked the request for {dt:.2f}s"

        # ...and the fresh body lands bounded, off the request path.
        deadline = time.monotonic() + 8.0
        fresh = None
        while time.monotonic() < deadline:
            r = c.get("/api/stats")
            if r.get_data() != r1.get_data():
                fresh = r
                break
            time.sleep(0.05)
        assert fresh is not None, "background rebuild never landed"
        assert fresh.headers["X-Cache"] in ("HIT", "MISS")
        after = json.loads(fresh.get_data())["observations"]
        assert after >= before + 4
    finally:
        a.extensions["wardriving"]["db"].close()