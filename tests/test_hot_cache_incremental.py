# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""HotCache incremental refresh + single-flight (HANG FIX 2, 2026-12-06).

The 01:30 throttle still let EVERY write-triggered poll run a FULL ~30k-row
rebuild, because write_detected bypassed min_refresh_interval — a churning ear
meant a permanent rebuild storm (218 rebuilds/30min in the prod journal,
/api/health at 5-24s, accept-queue saturation). These tests pin the
replacement contract:

  - refresh() appends incrementally (only rows newer than the high-water
    mark) — a full rebuild must NOT run on the write/poll path,
  - write-then-read stays synchronous and correct (a poll right after a write
    sees the write),
  - an admin wipe (rowids restart at 1) is detected and forces a full
    rebuild — no ghost cells from deleted rows,
  - single-flight: a request arriving while a rebuild is in flight returns
    immediately (serves the current mirror) instead of queueing on the lock,
  - poll endpoints get the cell count for free via peek_cell_count().

DOT-SOURCED (Gregory's rule, 2026-12-07): the mirror loads ward_dots (the
client dot archive), NOT observations — these tests seed ward_dots. The
mechanics under test (incremental append, single-flight, wipe detection,
peek count) are unchanged; only the source table moved.
"""
import sqlite3
import time

from wardriving.hot_cache import COV_BIDIR, COV_OBS_TEAL, HotCache, dot_rung


class _Gen:
    """Minimal DB handle: generation() stands in for the write signal."""
    def __init__(self):
        self.g = 0
    def bump(self):
        self.g += 1
    def generation(self):
        return self.g


def _make_db(path, rows=()):
    conn = sqlite3.connect(path)
    # ward_dots is the served-grid source (dot-only model). Minimal shape:
    # the columns the hot cache mirror reads.
    conn.execute("""CREATE TABLE ward_dots (
        id INTEGER PRIMARY KEY, client_id TEXT, dot_id TEXT, ts INTEGER,
        lat REAL, lon REAL, kind TEXT, count INTEGER, graded_ts INTEGER)""")
    conn.executemany(
        "INSERT INTO ward_dots (client_id, dot_id, ts, lat, lon, kind, count)"
        " VALUES (?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


def _insert(path, ts, actor=7, lat=43.0, lon=-78.9, kind="#9aa0a6"):
    conn = sqlite3.connect(path)
    cur = conn.execute(
        "INSERT INTO ward_dots (client_id, dot_id, ts, lat, lon, kind, count)"
        " VALUES (?, ?, ?, ?, ?, ?, 1)",
        (f"c{actor}", f"d{ts}", ts, lat, lon, kind))
    conn.commit()
    conn.close()
    return cur.lastrowid


def _cache(path, db=None):
    hc = HotCache(path, days=7, db=db or _Gen(),
                  min_refresh_interval_s=0.0)
    hc.refresh()
    return hc


def _seed(n=50):
    """n dots spread ~1.1km apart in latitude → n distinct 300m cells."""
    return [(f"c7", f"d{i}", 1000 + i, 43.0 + i * 0.01, -78.9,
             "#9aa0a6", 1) for i in range(n)]


def test_new_rows_append_incrementally_without_full_rebuild(tmp_path):
    db = str(tmp_path / "t.db")
    _make_db(db, _seed(50))
    hc = _cache(db)
    assert hc.last_count == 50

    full_calls = []
    orig_full = hc._refresh_full
    def spy_full():
        full_calls.append(1)
        return orig_full()
    hc._refresh_full = spy_full

    # Three writes, each followed immediately by a poll (write-then-read).
    # Distinct latitudes → distinct cells, so visibility is unambiguous.
    for i in range(3):
        _insert(db, 2000 + i, actor=100 + i, lat=44.0 + i * 0.01)
        hc.invalidate()
        hc.ensure_fresh()

    assert not full_calls, (
        "write-triggered refresh must take the incremental path — a full "
        "rebuild per poll is the 2026-12-06 hang")
    assert hc.last_count == 53
    cells = hc.query_cells()
    assert len(cells) == 53, "all 53 distinct cells must be served"


def test_wipe_is_detected_and_mirror_rebuilt(tmp_path):
    """Admin wipe deletes all rows and rowids restart at 1. The incremental
    path (id > hw) would find nothing and keep serving ghost cells — the
    MAX(id) regression check must force a full rebuild instead."""
    db = str(tmp_path / "t.db")
    _make_db(db, _seed(10))
    hc = _cache(db)
    assert hc.last_count == 10

    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM ward_dots")
    conn.execute(
        "INSERT INTO ward_dots (client_id, dot_id, ts, lat, lon, kind, count)"
        " VALUES ('c42', 'd9000', 9000, 45.0, -79.0, '#9aa0a6', 1)")
    conn.commit()
    conn.close()
    hc.invalidate()
    hc.ensure_fresh()

    assert hc.last_count == 1, "mirror must reflect the wiped+reseeded table"
    cells = hc.query_cells()
    assert len(cells) == 1 and cells[0]["sw_lat"] > 44.9


def test_single_flight_serves_stale_instead_of_queueing(tmp_path):
    """A request that arrives while a rebuild is in flight must return
    immediately (serve the current mirror), never block on the rebuild —
    thread pileup on the cache lock is what saturated the accept queue."""
    db = str(tmp_path / "t.db")
    _make_db(db, _seed(5))
    hc = _cache(db)
    _insert(db, 3000, actor=9)
    hc.invalidate()
    assert hc.needs_refresh() is True

    assert hc._flight.acquire(blocking=False), "gate should be free"
    t0 = time.monotonic()
    try:
        hc.ensure_fresh()          # gate held by 'another thread' → must not wait
    finally:
        elapsed = time.monotonic() - t0
        hc._flight.release()
    assert elapsed < 0.5, f"ensure_fresh queued behind the rebuild ({elapsed:.2f}s)"
    assert hc.last_count == 5, "mirror must be untouched while gate is held"

    hc.ensure_fresh()              # gate free → incremental runs
    assert hc.last_count == 6


def test_unfiltered_query_does_not_rebuild_when_clean(tmp_path):
    """Steady state: no writes since the last refresh → polls are pure in-memory
    queries (no MAX(id) probe storm, no rebuild)."""
    db = str(tmp_path / "t.db")
    _make_db(db, _seed(5))
    hc = _cache(db)
    calls = []
    orig_inc = hc._refresh_incremental
    def spy_inc():
        calls.append(1)
        return orig_inc()
    hc._refresh_incremental = spy_inc

    for _ in range(20):
        hc.query_cells()
    assert not calls, "clean mirror must not refresh on every poll"


def test_peek_cell_count_tracks_unfiltered_queries_only(tmp_path):
    db = str(tmp_path / "t.db")
    _make_db(db, _seed(3))
    hc = _cache(db)
    assert hc.peek_cell_count() is None, "nothing queried yet"
    cells = hc.query_cells()
    assert hc.peek_cell_count() == len(cells) == 3
    # A FILTERED query (per-caller shape) must not clobber the global count.
    # (actor is an observation-only concept; the dot mirror returns no cells
    # for it rather than serving a wrong filtered view.)
    assert len(hc.query_cells(actor=999)) == 0
    assert hc.peek_cell_count() == 3, "filtered query must not overwrite peek"


def test_incremental_union_branches_fetch_graded_and_new_rows_once(tmp_path):
    """2026-12-16 perf: the incremental fetch is two index-backed queries
    merged in Python (id > hw via rowid; graded_ts > ghw via
    idx_ward_dots_graded) instead of one OR that full-table-SCANned ward_dots
    on every pass. Same row set: a graded OLD row (id <= hw, graded_ts > ghw)
    is re-fetched by the graded query, a NEW pre-graded row (id > hw AND
    graded_ts > ghw — matches BOTH predicates) is deduped to exactly one
    fetch, and nothing else moves."""
    db = str(tmp_path / "t.db")
    _make_db(db, _seed(50))
    hc = _cache(db)
    assert hc.last_count == 50

    now = int(time.time() * 1000)
    conn = sqlite3.connect(db)
    # Grade an OLD dot in place (branch 2: id <= hw, graded_ts > ghw).
    conn.execute(
        "UPDATE ward_dots SET kind='#1e7e34', graded_ts=? WHERE dot_id='d0'",
        (now,))
    # A NEW dot that is already graded (matches both predicates pre-split).
    conn.execute(
        "INSERT INTO ward_dots (client_id, dot_id, ts, lat, lon, kind, count,"
        " graded_ts) VALUES ('c9', 'd-new', ?, 45.0, -78.9, '#1e7e34', 1, ?)",
        (now, now))
    conn.commit()
    conn.close()

    hc.invalidate()
    fetched = hc._refresh_incremental()
    assert fetched == 2, (
        "exactly the graded re-fetch + the new row — the dual-predicate row "
        f"must not be fetched twice (got {fetched})")

    # Mirror holds 51 DISTINCT dots (no duplicate from the overlap case).
    n_rows, n_distinct = hc._mem.execute(
        "SELECT count(*), count(DISTINCT dot_id) FROM dots").fetchone()
    assert n_rows == n_distinct == 51

    # Behavior: the graded dot's cell serves GREEN, the new cell exists.
    cells = hc.query_cells()
    assert len(cells) == 51
    assert sum(1 for c in cells if c["status"] == COV_BIDIR) == 2, (
        "both #1e7e34 dots must read as server-confirmed (green) cells")


def test_mirror_rung_column_tracks_kind_through_grading(tmp_path):
    """2026-12-16 perf: query_cells reads the mirror's materialized `rung`
    column instead of calling the dot_rung() Python UDF per row (~55-60 ms
    saved per served query at 20k dots). The column is a pure function of
    kind materialized at insert — this pins that invariant through the
    grading re-fetch path, which is what keeps served cells identical."""
    db = str(tmp_path / "t.db")
    _make_db(db, _seed(10))
    hc = _cache(db)

    now = int(time.time() * 1000)
    conn = sqlite3.connect(db)
    conn.execute(
        "UPDATE ward_dots SET kind='#0d9488', graded_ts=? WHERE dot_id='d3'",
        (now,))  # teal
    conn.execute(
        "INSERT INTO ward_dots (client_id, dot_id, ts, lat, lon, kind, count)"
        " VALUES ('c8', 'd-guid', ?, 44.5, -78.9, 'guid', 1)", (now,))
    conn.commit()
    conn.close()

    hc.invalidate()
    hc.ensure_fresh()

    rows = hc._mem.execute("SELECT kind, rung FROM dots").fetchall()
    assert len(rows) == 11, "10 seeds + 1 guid row; the graded d3 re-fetches in place"
    bad = [(k, r) for k, r in rows if r != dot_rung(k)]
    assert not bad, f"mirror rung column drifted from dot_rung(kind): {bad}"
    # The registry marker still never paints (rung -1 excluded from cells).
    cells = hc.query_cells()
    assert len(cells) == 10, "guid rows never spawn a cell; d3 grades in place"
    assert any(c["status"] == COV_OBS_TEAL for c in cells), (
        "graded teal dot must serve its cell teal")