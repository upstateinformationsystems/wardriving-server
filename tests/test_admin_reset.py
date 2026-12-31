# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Admin reset: wipe the map (observations, which drive the served grid via
grid_replay) + the first-mapped leaderboard, admin-guarded, with a preclear
backup.

OPTION-B (2026-12-04): grid_cells is retired — the served grid is derived from
observations by the hot cache / grid_replay. clear_grid() is a no-op; the map
empties when observations are cleared. The admin endpoint still reports a
'grid_cells' count (0) for contract stability.
"""
import os
import time

ADMIN = {"X-API-Key": "test-secret-key"}


def _grid_empty(c, timeout=8.0):
    """SWR (t_54c99f51): a GET right after the reset write may serve the
    pre-reset STALE body while the background rebuild runs; bounded
    freshness is the contract — poll to empty."""
    end = time.time() + timeout
    body = c.get("/api/grid").get_json()
    while time.time() < end and body:
        time.sleep(0.05)
        body = c.get("/api/grid").get_json()
    return body


def _seed(app):
    """Insert dots + observations so a clear has something to remove.
    DOT-ONLY (Gregory 2026-12-07): the served grid derives from ward_dots, so
    seeding dots is what populates the map; observations feed the leaderboard."""
    from wardriving.dots import DotArchive
    DotArchive(app.extensions["wardriving"]["db"]).upsert("c1", [
        {"dot_id": "d1", "kind": "#9aa0a6", "ts": 1, "lat": 43.0, "lon": -78.0},
    ])
    app.extensions["wardriving"]["coverage"]._invalidate_replay_cache()
    hc = app.config.get("HOT_CACHE")
    if hc is not None:
        hc.invalidate()
    db = app.extensions["wardriving"]["db"]
    with db.conn() as c:
        c.execute(
            "INSERT INTO observations (ts, src, app_id, actor_node, lat, lon) "
            "VALUES (?,?,?,?,?,?)",
            (1, "app", "c1", 0x22, 43.0, -78.0),
        )
        c.execute(
            "INSERT INTO observations (ts, src, app_id, actor_node, lat, lon) "
            "VALUES (?,?,?,?,?,?)",
            (2, "rf", None, 0x33, 43.001, -78.001),
        )
    return db


def test_reset_requires_admin_key(app):
    c = app.test_client()
    r = c.post("/api/admin/reset", json={"grid": True, "observations": True})
    assert r.status_code == 401


def test_reset_clears_map_and_leaderboard_together(app):
    c = app.test_client()
    _seed(app)

    # precondition: the served grid is populated and the leaderboard is non-empty
    assert len(c.get("/api/grid").get_json()) >= 1
    lb = c.get("/api/leaderboard").get_json()
    assert lb["total_first_mapped"] >= 1 and len(lb["leaderboard"]) >= 1

    r = c.post("/api/admin/reset", headers=ADMIN, json={"grid": True, "observations": True})
    assert r.status_code == 200, r.get_json()
    d = r.get_json()
    assert d["ok"] is True
    # DOT-ONLY: clear_grid empties the map via the ward_dots wipe (the served
    # grid is summarized from dots); clear_grid's own grid_cells count is 0
    # (that table is retired).
    assert d["cleared"]["grid_cells"] == 0
    assert d["cleared"]["ward_dots"] >= 1
    assert d["cleared"]["observations"] == 2

    # map cells + leaderboard are both empty afterwards
    assert _grid_empty(c) == []
    lb2 = c.get("/api/leaderboard").get_json()
    assert lb2["total_first_mapped"] == 0
    assert lb2["leaderboard"] == []


def test_reset_writes_preclear_backup(app):
    c = app.test_client()
    _seed(app)
    d = c.post("/api/admin/reset", headers=ADMIN, json={}).get_json()
    backup = d["backup"]
    assert isinstance(backup, str) and backup.endswith(".bak")
    assert os.path.exists(backup)


def test_reset_scope_flag_keeps_observations(app):
    """{observations:false} still clears the heat — but the map is derived from
    observations (single-classifier), so clearing the map clears the observations
    that produce it; keeping observations would repopulate the map immediately."""
    c = app.test_client()
    _seed(app)
    d = c.post("/api/admin/reset", headers=ADMIN,
               json={"grid": True, "observations": False}).get_json()
    # because grid implies observations (single source of truth), both cleared
    assert d["cleared"]["grid_cells"] == 0
    assert d["cleared"]["observations"] == 2
    assert c.get("/api/grid").get_json() == []
    # observations cleared -> leaderboard emptied too
    assert c.get("/api/leaderboard").get_json()["total_first_mapped"] == 0