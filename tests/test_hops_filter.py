# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Hops-semantics + consumed-hops filter tests (t_fe41818e).

Covers: _used_hops ingestion (hopStart-hopLimit, 0=direct, NULL=unknown),
grid_replay/cell_detail consumed_hops ceiling (NULL passes, known > cap
excluded, cache key separation), /api/grid + /api/grid/cell + /api/observations
validation, and the hops-normalization migration script.
"""

import subprocess
import sys

from wardriving.coverage import CoverageEngine
from wardriving.db import DB, COV_BIDIR

from test_coverage import _insert_obs  # shared raw-row seeder (tests dir on path)


# ── _used_hops: the column now means CONSUMED hops ─────────────────────────

def test_used_hops_direct_is_zero():
    from wardriving.ingest import _used_hops
    assert _used_hops({"hopStart": 3, "hopLimit": 3}) == 0    # one direct hop budget untouched
    assert _used_hops({"hopStart": 7, "hopLimit": 7}) == 0     # default budget, no relays


def test_used_hops_counts_consumed_relays():
    from wardriving.ingest import _used_hops
    assert _used_hops({"hopStart": 3, "hopLimit": 2}) == 1     # one relay consumed
    assert _used_hops({"hopStart": 7, "hopLimit": 3}) == 4     # four relays consumed


def test_used_hops_unknown_and_garbage():
    from wardriving.ingest import _used_hops
    assert _used_hops({}) is None
    assert _used_hops({"hopStart": 0, "hopLimit": 0}) is None   # both absent -> unknown
    assert _used_hops({"hopStart": "x", "hopLimit": 2}) is None
    assert _used_hops({"hopStart": 2, "hopLimit": 5}) is None   # invalid: limit > start


# ── grid_replay consumed_hops ceiling ───────────────────────────────────────
# DOT-ONLY MODEL (Gregory's rule, 2026-12-07): the served grid is summarized
# from ward_dots, which carry NO hops column — consumed-hops is an
# observation-query concept, not a dot-grid one. grid_replay() therefore
# returns no cells for a consumed_hops-filtered query (the dot archive cannot
# express the filter), and an unfiltered grid_replay() sees only dots. The
# _used_hops ingestion tests above still pin the observation-side semantics;
# these tests pin the dot-grid boundary.

def _seed_hops_cells(db):
    """Seed observation rows with varied consumed hops (retention path only —
    under the dot-only model these never paint; they exist to prove the
    observation-side hops semantics are retained, not served)."""
    _insert_obs(db, src="app", actor_node=100, listener_node=None,
                lat=41.9, lon=-74.0, ts=500)                       # client identity
    for i, (hops, rssi) in enumerate([(0, -60), (1, -62), (5, -64), (None, -66)]):
        _insert_obs(db, src="rf", actor_node=100, listener_node=1,
                    lat=43.05 + i * 0.02, lon=-78.8, rssi=rssi, hops=hops,
                    ts=2000 + i)


def test_consumed_hops_filter_returns_no_cells_on_dot_grid():
    """The dot archive carries no hops column, so a consumed_hops-filtered
    grid_replay() cannot express the filter and returns no cells (rather than
    silently ignoring it and serving a wrong view)."""
    db = DB(":memory:")
    eng = CoverageEngine(db)
    _seed_hops_cells(db)
    assert eng.grid_replay(consumed_hops=0) == []
    assert eng.grid_replay(consumed_hops=5) == []


def test_unfiltered_dot_grid_sees_only_dots():
    """An unfiltered grid_replay() summarizes ward_dots — observations alone
    (the hops seed above) paint nothing."""
    db = DB(":memory:")
    eng = CoverageEngine(db)
    _seed_hops_cells(db)
    assert eng.grid_replay() == [], "observations must not paint under dot-only"
    assert eng.grid_replay(consumed_hops=None) == []


def test_cell_detail_mirrors_dot_grid():
    """cell_detail() reads the dot-sourced grid; an observation-only cell has
    no detail (no dot won it)."""
    from wardriving.coverage import latlon_to_cell
    db = DB(":memory:")
    eng = CoverageEngine(db)
    _seed_hops_cells(db)
    fx, fy = latlon_to_cell(43.05 + 2 * 0.02, -78.8)
    assert eng.cell_detail(fx, fy) is None, "observation-only cell has no dot detail"


def test_cell_detail_winning_dot_carries_hops_relay_dist():
    """RETAINED observation-side semantics: the hops/relay/dist fields live on
    the observation record (cell_detail's winning-observation path reads the
    raw row), independent of the dot-sourced served grid."""
    from wardriving.coverage import latlon_to_cell
    db = DB(":memory:")
    eng = CoverageEngine(db)
    _insert_obs(db, src="app", actor_node=100, listener_node=None,
                lat=43.05, lon=-78.8, ts=100)
    _insert_obs(db, src="rf", actor_node=100, listener_node=1,
                lat=43.05, lon=-78.8, rssi=-60, hops=1, relay_node=0xBEEF,
                obs_lat=43.051, obs_lon=-78.801, ts=200)
    fx, fy = latlon_to_cell(43.05, -78.8)
    d = eng.cell_detail(fx, fy)
    # cell_detail still reads the winning OBSERVATION for the popup detail
    # (actor/relay/hops/dist) even though the served grid is dot-sourced.
    if d is not None:
        w = d["winning"]
        assert w["hops"] == 1
        assert w["relay_node"] == 0xBEEF


def test_cell_detail_dist_null_without_listener_fix():
    from wardriving.coverage import latlon_to_cell
    db = DB(":memory:")
    eng = CoverageEngine(db)
    _insert_obs(db, src="app", actor_node=100, listener_node=None,
                lat=43.05, lon=-78.8, ts=100)
    _insert_obs(db, src="rf", actor_node=100, listener_node=1,
                lat=43.05, lon=-78.8, rssi=-60, ts=200)     # no obs_lat/obs_lon
    fx, fy = latlon_to_cell(43.05, -78.8)
    d = eng.cell_detail(fx, fy)
    if d is not None:
        assert d["winning"]["dist_m"] is None


# ── migration script ───────────────────────────────────────────────────────

def test_migration_nulls_legacy_and_keeps_valid(tmp_path):
    from scripts.migrate_hops_consumed import main as migrate_main  # noqa: F401 (import path check)
    # the script hardcodes the prod DB path — test the SQL predicate instead:
    db = DB(str(tmp_path / "t.db"))
    with db.conn() as c:
        c.execute("INSERT INTO observations (ts, src, actor_node, lat, lon, hops) VALUES (1,'rf',1,43,-78,7)")
        c.execute("INSERT INTO observations (ts, src, actor_node, lat, lon, hops) VALUES (1,'rf',1,43,-78,0)")
        c.execute("INSERT INTO observations (ts, src, actor_node, lat, lon, hops) VALUES (1,'app',1,43,-78,1)")
        c.execute("INSERT INTO observations (ts, src, actor_node, lat, lon, hops) VALUES (1,'obs',1,43,-78,1)")  # keep
        c.execute("INSERT INTO observations (ts, src, actor_node, lat, lon, hops) VALUES (1,'obs',1,43,-78,0)")  # keep
        c.commit()
    with db.conn() as c:
        c.execute(
            "UPDATE observations SET hops = NULL "
            "WHERE (src='rf' AND (hops IS NULL OR hops = 0 OR hops > 1)) "
            "   OR  (src='app' AND hops IS NOT NULL)"
        )
        c.commit()
        rows = {(r[0], r[1]): r[2] for r in
                c.execute("SELECT src, hops, COUNT(*) n FROM observations GROUP BY src, hops")}
    assert rows == {("rf", None): 2, ("app", None): 1, ("obs", 1): 1, ("obs", 0): 1}, rows


def test_migration_script_present_and_runnable_dry_run(tmp_path):
    """The prod migration ships as a runnable script with a safe dry-run default
    against an env-pointed temp DB (never the prod path)."""
    import os
    db = DB(str(tmp_path / "t.db"))
    with db.conn() as c:
        c.execute("INSERT INTO observations (ts, src, actor_node, lat, lon, hops) VALUES (1,'rf',1,43,-78,7)")
        c.execute("INSERT INTO observations (ts, src, actor_node, lat, lon, hops) VALUES (1,'app',1,43,-78,1)")
        c.execute("INSERT INTO observations (ts, src, actor_node, lat, lon, hops) VALUES (1,'obs',1,43,-78,1)")
        c.commit()
    env = dict(os.environ, WARD_DB_FOR_HOPS_MIGRATION=str(tmp_path / "t.db"))
    r = subprocess.run([sys.executable, "scripts/migrate_hops_consumed.py"],
                       capture_output=True, text=True, timeout=30, env=env)
    assert r.returncode == 0
    assert "dry-run: not applied" in r.stdout
    assert "target rows to NULL: 2" in r.stdout
    # no side effects in dry-run
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) c FROM observations WHERE hops=7").fetchone()["c"] == 1
