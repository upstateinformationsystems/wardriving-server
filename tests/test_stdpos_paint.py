# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Standard-position paint (t_5186af76): admin toggle + COV_STD paint, NO dot.

Contract under test:
  * toggle `standard_positions_paint` in /api/admin/config, admin-gated,
    default OFF; OFF -> standard positions paint nothing.
  * ON -> paint_ok=1 standard positions paint dot-less cells as status 11
    (STD, #9db4c0), for both src='ear' and src='recon'; provenance surfaces
    as stdpos_srcs on the cell.
  * paint_ok=0 (imprecise) rows never paint, even with the toggle ON.
  * a cell with both a dot and standard positions keeps its DOT status.
  * the paint path creates no ward_dots / client_dots rows.
  * ?since= delta: a std cell only re-enters the delta when a paint_ok row
    is >= since.
"""
import time

import pytest

from wardriving.db import COV_STD
from wardriving.hot_cache import HotCache

ADMIN = {"X-API-Key": "test-secret-key"}
NOW = int(time.time() * 1000)


def _hc(db):
    hc = HotCache(db.path, days=7, db=db, min_refresh_interval_s=0.0)
    hc.refresh()
    return hc


def _std(db, lat, lon, src="ear", paint_ok=True, ts=None):
    return db.add_standard_position(2000000002, lat, lon, src=src,
                                    ts=ts or NOW, paint_ok=paint_ok)


def _std_cells(hc, **kw):
    return [c for c in hc.query_cells(**kw) if c.get("status") == COV_STD]


def _replay_std(db, **kw):
    """grid_replay (observer/SQL path) cells with status COV_STD."""
    from wardriving.coverage import CoverageEngine
    return [c for c in CoverageEngine(db).grid_replay(**kw)
            if c.get("status") == COV_STD]


# ── toggle ────────────────────────────────────────────────────────────────

def test_toggle_default_off(client):
    r = client.get("/api/admin/config", headers=ADMIN)
    assert r.status_code == 200
    assert r.get_json()["config"]["standard_positions_paint"] is False


def test_toggle_admin_gated_and_validated(client):
    assert client.get("/api/admin/config").status_code == 401
    assert client.put("/api/admin/config", headers=ADMIN,
                      json={"standard_positions_paint": "yes"}).status_code == 400
    r = client.put("/api/admin/config", headers=ADMIN,
                   json={"standard_positions_paint": True})
    assert r.status_code == 200
    assert r.get_json()["config"]["standard_positions_paint"] is True
    r = client.get("/api/admin/config", headers=ADMIN)
    assert r.get_json()["config"]["standard_positions_paint"] is True


def test_off_zero_visual_change(db):
    """Toggle OFF (default): paint_ok rows produce no cells at all."""
    _std(db, 43.0, -78.9, src="ear", paint_ok=True)
    _std(db, 43.01, -78.9, src="recon", paint_ok=True)
    hc = _hc(db)
    assert _std_cells(hc) == []
    assert hc.query_cells() == []


# ── painting ──────────────────────────────────────────────────────────────

def test_paints_std_when_on(db):
    _std(db, 43.0, -78.9, src="ear", paint_ok=True)
    _std(db, 43.0, -78.9, src="recon", paint_ok=True)  # same cell, second src
    db.set_config("standard_positions_paint", 1)
    hc = _hc(db)
    cells = _std_cells(hc)
    assert len(cells) == 1
    c = cells[0]
    assert c["status"] == COV_STD == 11
    assert c["stdpos"] is True
    assert c["stdpos_srcs"] == ["ear", "recon"]  # provenance visible
    assert c["sample_count"] == 2 and c["stdpos_count"] == 2
    assert c["quality"] == 1 and c["last_proven_ts"] is None


def test_both_srcs_paint(db):
    _std(db, 43.0, -78.9, src="ear", paint_ok=True)
    _std(db, 43.01, -78.9, src="recon", paint_ok=True)  # distinct cell
    db.set_config("standard_positions_paint", 1)
    assert len(_std_cells(_hc(db))) == 2


def test_precision_floor_gates_painting(db):
    """paint_ok=0 rows stay recorded but never paint, even ON."""
    _std(db, 43.0, -78.9, src="ear", paint_ok=False)
    db.set_config("standard_positions_paint", 1)
    hc = _hc(db)
    assert _std_cells(hc) == []
    assert len(db.standard_positions()) == 1  # recorded, just not painted


def test_no_dot_created_by_paint_path(db):
    with db.conn() as c:
        before = c.execute("SELECT COUNT(*) FROM ward_dots").fetchone()[0]
    _std(db, 43.0, -78.9, src="ear", paint_ok=True)
    db.set_config("standard_positions_paint", 1)
    hc = _hc(db)
    assert _std_cells(hc)  # painted
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM ward_dots").fetchone()[0] == before
        assert c.execute("SELECT COUNT(*) FROM client_dots").fetchone()[0] == 0


def _has(db, table):
    with db.conn() as c:
        return c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,)).fetchone() is not None


def test_precedence_dot_beats_std(db, seed_dot):
    """Same cell: dot-derived status wins; the std row adds no status-11 cell."""
    seed_dot(43.0, -78.9, kind="#17a2b8")  # cyan RX dot
    _std(db, 43.0, -78.9, src="ear", paint_ok=True)
    db.set_config("standard_positions_paint", 1)
    hc = _hc(db)
    cells = hc.query_cells()
    assert len(cells) == 1
    assert cells[0]["status"] == 5  # COV_RX from the dot, not STD
    assert "stdpos" not in cells[0]


def test_since_delta_std_cell(db):
    old, new = NOW - 60_000, NOW
    _std(db, 43.0, -78.9, src="ear", paint_ok=True, ts=old)
    _std(db, 43.01, -78.9, src="recon", paint_ok=True, ts=new)
    db.set_config("standard_positions_paint", 1)
    hc = _hc(db)
    # since between old and new: only the new cell re-enters the delta.
    delta = _std_cells(hc, since_ms=old + 1)
    assert len(delta) == 1 and delta[0]["last_ts"] == new
    # Full view still shows both cells (delta never shrinks history).
    assert len(_std_cells(hc)) == 2


def test_http_grid_shows_std_cell_when_on(client, app):
    """End-to-end: toggle via admin API, then /api/grid carries status 11."""
    db = app.extensions["wardriving"]["db"]
    db.add_standard_position(2000000002, 43.0, -78.9, src="ear",
                             ts=NOW, paint_ok=True)
    assert client.put("/api/admin/config", headers=ADMIN,
                      json={"standard_positions_paint": True}).status_code == 200
    cells = client.get("/api/grid").get_json()
    assert any(c["status"] == 11 and c.get("stdpos") for c in cells), cells[:3]


# ── grid_replay path (observer mode, t_b9a0f108) ───────────────────────────
# The paint previously lived only in HotCache.query_cells; /api/grid in
# observer mode (dev AND prod) serves coverage.grid_replay(), which never
# painted STD. These tests exercise THAT path directly.

def test_replay_paints_std_when_on(db):
    _std(db, 43.0, -78.9, src="ear", paint_ok=True)
    _std(db, 43.0, -78.9, src="recon", paint_ok=True)  # same cell, second src
    db.set_config("standard_positions_paint", 1)
    cells = _replay_std(db)
    assert len(cells) == 1
    c = cells[0]
    assert c["status"] == COV_STD == 11
    assert c["stdpos"] is True
    assert c["stdpos_srcs"] == ["ear", "recon"]
    assert c["sample_count"] == 2 and c["stdpos_count"] == 2
    assert c["quality"] == 1 and c["last_proven_ts"] is None


def test_replay_off_zero_visual_change(db):
    _std(db, 43.0, -78.9, src="ear", paint_ok=True)
    _std(db, 43.01, -78.9, src="recon", paint_ok=True)
    # toggle default OFF
    assert _replay_std(db) == []


def test_replay_precision_floor_gates_painting(db):
    _std(db, 43.0, -78.9, src="ear", paint_ok=False)
    db.set_config("standard_positions_paint", 1)
    assert _replay_std(db) == []
    assert len(db.standard_positions()) == 1  # recorded, just not painted


def test_replay_precedence_dot_beats_std(db, seed_dot):
    """Same cell: dot-derived status wins on the grid_replay path too."""
    seed_dot(43.0, -78.9, kind="#17a2b8")  # cyan RX dot
    _std(db, 43.0, -78.9, src="ear", paint_ok=True)
    db.set_config("standard_positions_paint", 1)
    from wardriving.coverage import CoverageEngine
    cells = CoverageEngine(db).grid_replay()
    assert len(cells) == 1
    assert cells[0]["status"] == 5  # COV_RX from the dot, not STD
    assert "stdpos" not in cells[0]


def test_replay_since_delta_std_cell(db):
    old, new = NOW - 60_000, NOW
    _std(db, 43.0, -78.9, src="ear", paint_ok=True, ts=old)
    _std(db, 43.01, -78.9, src="recon", paint_ok=True, ts=new)
    db.set_config("standard_positions_paint", 1)
    delta = _replay_std(db, since_ms=old + 1)
    assert len(delta) == 1 and delta[0]["last_ts"] == new
    assert len(_replay_std(db)) == 2  # full view unchanged


def test_std_color_is_subtle_tint():
    from wardriving.coverage import STATUS_COLOR, STATUS_NAME
    assert STATUS_NAME[11] == "STD"
    assert STATUS_COLOR[11] == "#9db4c0"
    # Distinct from every existing tier colour.
    assert len({v for k, v in STATUS_COLOR.items()}) == len(STATUS_COLOR)
