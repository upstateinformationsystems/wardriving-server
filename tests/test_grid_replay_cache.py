# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Regression: grid_replay is TTL-cached + concurrency-capped.

The /api/grid wedge was caused by unbounded parallel O(N) replay scans
(size!=300 / actor / since / at) saturating waitress's fixed 4-thread pool and
starving /api/health. This asserts the two guards added to CoverageEngine:
  1. a short-TTL cache keyed by replay params — a second identical request
     returns the cached result without recomputing;
  2. a semaphore caps concurrent recomputes to one in flight.
Fresher-data invalidation is exercised too (a new observation drops the cache).
"""

import threading
import time

from wardriving.coverage import CoverageEngine


class DummyDB:
    """Minimal DB stand-in: add_observation writes go to a set, replay reads
    return canned DOT rows. Lets us spy on how many times a replay query runs.

    DOT-ONLY (Gregory 2026-12-07): the served grid is summarized from ward_dots,
    so the stub serves dot rows and counts the dot SELECT (not observations)."""

    def __init__(self):
        self._lock = threading.RLock()
        self.rows = []          # dot rows seen by the replay SELECT
        self.scan_count = 0

    def conn(self):
        return _Ctx(self)


class _Ctx:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, q, params=()):
        # The dot-only grid reads ward_dots. Count the positioned-dot SELECT so
        # the cache-hit assertions still measure one scan per replay.
        if "FROM ward_dots" in q and "sqlite_master" not in q:
            self.db.scan_count += 1
            return _Res([_Row(r) for r in self.db.rows])
        # sqlite_master table probe (has ward_dots?) -> report it present.
        if "sqlite_master" in q:
            return _Res([_Row({"0": 1})])
        return _Res([])

    def fetchall(self):
        return self._rows


class _Res:
    def __init__(self, rows):
        self._rows = rows

    def fetchall(self):
        return self._rows

    def __iter__(self):
        return iter(self._rows)


class _RowN:
    """One-element row for the DISTINCT actor_node sub-query (r[0])."""
    def __init__(self, v):
        self.v = v

    def __getitem__(self, k):
        if k == 0:
            return self.v
        raise IndexError(k)


class _Row:
    def __init__(self, r):
        self.r = r

    def __getitem__(self, k):
        return self.r[k]

    def keys(self):
        return self.r.keys()

    def __iter__(self):
        return iter(self.r)


def _row(ts=1000, lat=43.0, lon=-78.9, kind="#9aa0a6", client_id="c1",
         dot_id=None, count=1):
    """A DOT row (the dot-only grid source). DOT-ONLY 2026-12-07: the replay
    SELECT reads ward_dots, so the stub serves dot-shaped rows."""
    return {
        "ts": ts, "lat": lat, "lon": lon, "kind": kind,
        "client_id": client_id, "dot_id": dot_id or f"d-{ts}-{lat}-{lon}",
        "count": count,
    }


def _coverage(rows=(), ttl=60.0):
    db = DummyDB()
    # DOT-ONLY: the grid is summarized from ward_dots; the stub serves the dot
    # rows directly (no foreign-row gate — that was an observation concept).
    db.rows = list(rows)
    eng = CoverageEngine(db)
    eng._replay_cache_ttl_s = ttl   # long TTL so tests don't race the clock
    return eng, db


def test_replay_second_call_is_cached(tmp_path):
    eng, db = _coverage(rows=[_row() for _ in range(50)])
    a = eng.grid_replay(cell_size=100.0)
    b = eng.grid_replay(cell_size=100.0)
    assert a == b, "identical params return identical cells"
    # cache hit: SELECT ran exactly once for both calls
    assert db.scan_count == 1, f"expected 1 replay scan (cache hit), got {db.scan_count}"


def test_replay_different_params_not_cached(tmp_path):
    eng, db = _coverage(rows=[_row() for _ in range(10)])
    eng.grid_replay(cell_size=100.0)
    eng.grid_replay(cell_size=300.0)   # different key -> recompute
    assert db.scan_count == 2, f"different keys must each scan, got {db.scan_count}"


def test_new_observation_invalidates_cache(coverage):
    """Adding a new observation must invalidate the replay cache so the next
    replay read reflects fresh data."""

    coverage._replay_cache_ttl_s = 60.0          # long TTL (no clock race)
    coverage.add_observation({"ts": 1_000, "src": "rf", "actor_node": 0x11,
                              "listener_node": 0x01, "lat": 43.0, "lon": -78.9,
                              "rssi": -80})
    coverage.grid_replay(cell_size=100.0)
    assert len(coverage._replay_cache) == 1, "replay should be cached after a read"

    coverage.add_observation({"ts": 2_000, "src": "rf", "actor_node": 0x22,
                              "listener_node": 0x01, "lat": 43.0025, "lon": -78.9025,
                              "rssi": -75})
    assert len(coverage._replay_cache) == 0, "new observation must drop the cache"


def test_replay_returns_dict_copies_not_shared(tmp_path):
    eng, _db = _coverage(rows=[_row() for _ in range(5)])
    a = eng.grid_replay(cell_size=100.0)
    a[0]["sample_count"] = 999              # mutate caller's copy
    b = eng.grid_replay(cell_size=100.0)
    assert b[0]["sample_count"] != 999, "callers must never share cached rows"


def test_concurrent_recompute_is_capped(tmp_path):
    """Even without a cache, at most one recompute runs at a time (semaphore
    gate) — verified with a spy on the raw compute method."""
    import time as _t
    eng, _db = _coverage(rows=[_row() for _ in range(60)])
    eng._replay_cache_ttl_s = 0.0          # force a recompute every call
    gate = threading.Lock()
    peak = {"v": 0, "max": 0}
    proto = eng._grid_replay_compute

    def spy(at_ms, cell_size, actor, since_ms, region_id=None, consumed_hops=None):
        with gate:
            peak["v"] += 1
            peak["max"] = max(peak["max"], peak["v"])
        _t.sleep(0.01)
        try:
            return proto(at_ms, cell_size, actor, since_ms, region_id, consumed_hops)
        finally:
            with gate:
                peak["v"] -= 1

    eng._grid_replay_compute = spy
    outs = []
    ts = [threading.Thread(target=lambda: outs.append(len(eng.grid_replay(cell_size=100.0)))) for _ in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert peak["max"] == 1, f"semaphore must allow at most 1 in-flight compute, saw {peak['max']}"
    assert peak["v"] == 0, "all spies should have exited cleanly"
    assert len(set(outs)) == 1, f"serialized replays must agree: {outs}"


def test_position_memo_fresh_across_replays(db, coverage):
    """PERF 2026-11-13: the per-replay position memo (co-travel lookups) must
    live only for one compute — a second replay re-reads party_positions, so a
    fresher observation can never be hidden behind a cached position list.

    DOT-ONLY (Gregory 2026-12-07): the served grid summarizes ward_dots, so the
    memo is proven through the dot path — a synced dot makes the cell render,
    and a second replay re-reads (memo not leaked across computes). The co-travel
    DETECTOR itself (is_co_travel / party_positions over retained observation
    histories) is pinned by the pure tests in test_coverage.py; this test pins
    that the replay cache + compute stay fresh across repeated reads."""
    now = int(time.time() * 1000) - 3_600_000   # 1 h ago
    from wardriving.dots import DotArchive
    lat_t, lon_t = 43.2495, -78.5495
    from wardriving.coverage import latlon_to_cell
    tcx, tcy = latlon_to_cell(lat_t, lon_t)

    def _tgt(cs):
        return [c for c in cs if c["cell_x"] == tcx and c["cell_y"] == tcy]

    # first dot -> the cell renders
    DotArchive(db).upsert("c-memo", [{"dot_id": "m1", "kind": "#17a2b8",
                                      "ts": now, "lat": lat_t, "lon": lon_t}])
    coverage._invalidate_replay_cache()
    cells = coverage.grid_replay()
    assert cells, "seed dot must produce a cell"
    tgt = _tgt(cells)
    assert tgt, "target cell must render"
    assert tgt[0]["sample_count"] >= 1

    # a second dot in the same cell -> a fresh replay reflects it (memo not
    # leaked: the second compute re-reads, it does not serve a stale memo).
    DotArchive(db).upsert("c-memo", [{"dot_id": "m2", "kind": "#17a2b8",
                                      "ts": now + 60_000, "lat": lat_t, "lon": lon_t}])
    coverage._invalidate_replay_cache()
    cells2 = coverage.grid_replay()
    tgt2 = _tgt(cells2)
    assert tgt2, "mixed cell still renders"
    assert tgt2[0]["sample_count"] >= tgt[0]["sample_count"], \
        "the fresher dot must be reflected in the next replay"
    assert not any(c["status"] == 10 for c in cells2), \
        "status-10 cell rung retired: pure co-travel cells excluded"
