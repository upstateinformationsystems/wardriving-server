# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Coverage lifecycle tests under the DOT-ONLY model (Gregory 2026-12-07).

"Cells represent summarized dots. If it isn't a dot, it doesn't belong in a
cell." The served grid is summarized from ward_dots (the client dot archive);
observations are retained but never paint. A cell's status is its best dot
kind, and a hearing (server RF ear OR recon on the Wardriving channel) GRADES
the dot via the pkt_id join — green/teal/yellow — it never paints a cell of
its own.

The monotone-climb guarantee (cell = top recorded dot, user 2026-10-11) now
lives in the dot ladder: a cell shows the highest-rung dot kind it contains,
and grading only ever raises a dot (never demotes).
"""

import time

from wardriving.coverage import CoverageEngine
from wardriving.db import COV_BIDIR, COV_DISC, COV_DROP, COV_RX, DB

from conftest import (DOT_CYAN, DOT_GRAY, DOT_GREEN, DOT_PURPLE, DOT_RED,
                      DOT_TEAL, DOT_YELLOW)


def _seed_dot(db, lat, lon, kind, dot_id, client_id="c1", ts=None, pkt_id=None):
    from wardriving.dots import DotArchive
    DotArchive(db).upsert(client_id, [{
        "dot_id": dot_id, "kind": kind, "ts": ts or int(time.time() * 1000),
        "lat": lat, "lon": lon, **({"pkt_id": pkt_id} if pkt_id is not None else {}),
    }])


def test_monotone_ladder_holds_proven_cell(tmp_path):
    """A graded-green dot is NEVER demoted by a weaker grade (top dot wins).

    DOT-ONLY (2026-12-07): the cell ladder is a pure function of the dot kinds
    in the cell. A green dot keeps the cell green no matter what later grading
    attempts — grade_dot is monotone (confirmed-never-demoted).
    """
    db = DB(str(tmp_path / "t.db"))
    eng = CoverageEngine(db, hysteresis=3, retention_hours=1)
    from wardriving import dot_cells as dc
    # a gray dot, then grade it green via the pkt_id join
    _seed_dot(db, 43.0, -78.8, DOT_GRAY, "d1", pkt_id=42)
    assert eng.grid_replay()[0]["status"] == COV_DROP   # gray = floor
    assert dc.grade_dot(db, 42, DOT_GREEN,
                        on_change=eng._invalidate_replay_cache) is True
    assert eng.grid_replay()[0]["status"] == COV_BIDIR  # graded green
    # a weaker grade (teal) must NOT demote the green dot
    assert dc.grade_dot(db, 42, DOT_TEAL,
                        on_change=eng._invalidate_replay_cache) is False
    assert eng.grid_replay()[0]["status"] == COV_BIDIR, "never demote a green dot"


def test_cell_status_is_best_dot_kind(tmp_path):
    """The cell shows its top recorded dot (monotone climb, 2026-10-11)."""
    db = DB(str(tmp_path / "t.db"))
    eng = CoverageEngine(db)
    _seed_dot(db, 43.0, -78.8, DOT_GRAY, "g")
    _seed_dot(db, 43.0, -78.8, DOT_CYAN, "c")
    _seed_dot(db, 43.0, -78.8, DOT_GREEN, "gr")
    cells = eng.grid_replay()
    assert len(cells) == 1
    assert cells[0]["status"] == COV_BIDIR, "green is the top rung"


def test_heard_cell_stays_purple_through_timeout(app):
    """Purple (client heard traffic) beats red (poll-timeout): a dot graded
    purple keeps the cell PURPLE — the cell shows the top recorded dot, not the
    newest one (user 2026-10-11)."""
    c = app.test_client()
    h = {"X-API-Key": "test-secret-key"}
    lat, lon = 43.155, -78.900
    # the client's dot here is purple (heard third-party traffic)
    r = c.post("/api/dots", headers={**h, "X-Client-Id": "wardriver"},
               json={"dots": [{"dot_id": "p1", "kind": DOT_PURPLE,
                               "ts": 1796680000000, "lat": lat, "lon": lon}]})
    assert r.status_code == 200
    cells = c.get("/api/grid").get_json()
    cell = [x for x in cells if abs(x["sw_lat"] - 43.155) < 0.01]
    assert cell and cell[0]["status"] == COV_DISC
    # later a red (timeout) dot lands in the SAME cell -> must stay purple
    c.post("/api/dots", headers={**h, "X-Client-Id": "wardriver"},
           json={"dots": [{"dot_id": "r1", "kind": DOT_RED,
                           "ts": 1796680001000, "lat": lat, "lon": lon}]})
    cells = c.get("/api/grid").get_json()
    cell = [x for x in cells if abs(x["sw_lat"] - 43.155) < 0.01]
    assert cell[0]["status"] == COV_DISC, "a red dot must NOT demote a purple cell"


def test_prune_never_drops_cells(tmp_path):
    """User 2026-10-11: cells are NEVER dropped from the map. They fade via
    time-opacity (1.0 → 10% floor) and stay forever; prune is a no-op.

    DOT-ONLY: cells derive from dots, so each cell is seeded with a dot. Both
    cells must survive prune_stale.
    """
    db = DB(str(tmp_path / "t.db"))
    now = int(time.time() * 1000)
    eng = CoverageEngine(db, hysteresis=3, retention_hours=1)
    # an old gray dot + an old green dot in two different cells
    _seed_dot(db, 43.1, -78.7, DOT_GRAY, "old1", ts=now - 3 * 3600 * 1000)
    _seed_dot(db, 42.9, -78.6, DOT_GREEN, "old2", ts=now - 3 * 3600 * 1000)
    before = len(eng.grid_replay())
    assert before == 2
    removed = eng.prune_stale(now=now)
    assert removed == 0                       # nothing pruned (fade, don't drop)
    cells = eng.grid_replay()
    assert len(cells) == 2                    # both cells kept, even ancient ones


def test_region_auto_derived_and_scoped(app):
    """Dots auto-create a region; /api/regions lists it; grid scopes by it."""
    c = app.test_client()
    h = {"X-API-Key": "test-secret-key"}
    # three dots near Buffalo -> auto region grows
    for i, (lat, lon) in enumerate([(43.0, -78.8), (43.01, -78.81), (43.1, -78.9)]):
        assert c.post("/api/dots", headers={**h, "X-Client-Id": "wardriver"},
                      json={"dots": [{"dot_id": f"r{i}", "kind": DOT_GRAY,
                                      "ts": 1796680000000 + i, "lat": lat, "lon": lon}]}).status_code == 200

    regs = c.get("/api/regions").get_json()
    assert regs, "no region auto-created"
    reg = regs[0]
    assert reg["name"] == "Auto"
    # bbox grew to include all three points
    assert reg["min_lat"] <= 43.0 and reg["max_lat"] >= 43.1
    assert reg["min_lon"] <= -78.9 and reg["max_lon"] <= -78.8

    # grid scoped to the region returns those cells
    cells = c.get(f"/api/grid?region={reg['id']}").get_json()
    assert len(cells) == 3


def test_region_filter_excludes_other_region(app):
    """Cells in a second region are filtered out when scoping."""
    c = app.test_client()
    h = {"X-API-Key": "test-secret-key"}
    c.post("/api/dots", headers={**h, "X-Client-Id": "wardriver"},
           json={"dots": [{"dot_id": "x1", "kind": DOT_GRAY,
                           "ts": 1796680000000, "lat": 43.0, "lon": -78.8}]})
    regs = c.get("/api/regions").get_json()
    rid = regs[0]["id"]
    # all cells are in the one auto region; an impossible id returns none
    assert c.get(f"/api/grid?region={rid + 99}").get_json() == []


def test_sim_run_endpoint_auth_and_persists(app):
    c = app.test_client()
    h = {"X-API-Key": "test-secret-key"}
    before = c.get("/api/stats").get_json()["observations"]
    # no auth -> 401
    assert c.post("/api/sim/run", json={"drivers": 3, "seconds": 30}).status_code == 401
    # with auth -> runs and persists
    r = c.post("/api/sim/run", headers=h, json={"drivers": 3, "seconds": 30})
    assert r.status_code == 200
    data = r.get_json()
    assert data["ok"] is True
    assert data["observations"] > 0
    # SWR cache contract (t_54c99f51 pattern, extended to /api/stats in the
    # 2026-12-02 perf review, re-cut 2026-12-09): right after a write the
    # previous body may be served briefly — poll for the new count instead of
    # assuming an inline rebuild.
    deadline = time.time() + 15
    after = c.get("/api/stats").get_json()["observations"]
    while time.time() < deadline and after < before + data["observations"]:
        time.sleep(0.1)
        after = c.get("/api/stats").get_json()["observations"]
    assert after >= before + data["observations"]
