# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""GATES.single-classifier: grid_replay is the ONE cell-painting source of truth.

Covers:
- G4: region_id filtering on grid_replay (region views don't regress).
- The 100m->300m parity rule: a served 300m cell is never a LOWER ladder rung
  than the best 100m child inside it.
- grid_snapshot is no longer a render path (app builds always go via replay).

DOT-ONLY MODEL (Gregory 2026-12-07): cells are summarized from ward_dots, so
the seed places DOTS (not observations). The parity + region rules are unchanged
— they are properties of the dot-sourced grid.
"""
import contextlib
import os
import tempfile

from wardriving.coverage import COV_BIDIR, COV_RX, CoverageEngine
from wardriving.db import DB

from conftest import DOT_CYAN, DOT_GRAY, DOT_GREEN

# Ladder low->high (from cell-parity): DROP<DISC<RX<...<BIDIR. TX/DEAD legacy.
RANK = {0: 0, 2: 0, 3: 0, 6: 1, 5: 2, 8: 3, 7: 3, 1: 4}
BIDIR = COV_BIDIR
RX = COV_RX


def _engine(tmp: str) -> CoverageEngine:
    return CoverageEngine(DB(tmp))


def _dot(db, lat, lon, kind, dot_id, ts):
    from wardriving.dots import DotArchive
    DotArchive(db).upsert("c1", [{"dot_id": dot_id, "kind": kind, "ts": ts,
                                  "lat": lat, "lon": lon}])


def _seed(eng: CoverageEngine) -> None:
    """A green dot and a gray dot in two distinct 300m cells (~555 m apart).
    DOT-ONLY: dots are the only paintable artifact."""
    now = 1791678000000
    _dot(eng.db, 43.0, -78.0, DOT_GREEN, "g1", now)
    _dot(eng.db, 43.005, -78.0, DOT_GRAY, "g2", now)
    eng._invalidate_replay_cache()


def test_region_filters_replay():
    """grid_replay(region_id=...) returns only cells inside that region's bbox."""
    tmp = tempfile.mktemp(suffix=".db")
    eng = _engine(tmp)
    _seed(eng)
    db = eng.db
    # a dedicated named region so we can set its bbox exactly (widening an
    # auto-derived bbox with MIN/MAX can't shrink it)
    rid = db.create_region("ScopeTest")["id"]
    all_cells = eng.grid_replay(cell_size=300.0)
    assert len(all_cells) >= 2, "seed should produce at least two 300m cells"
    target = all_cells[0]
    with db.conn() as c:
        c.execute(
            "UPDATE regions SET min_lat=?, max_lat=?, min_lon=?, max_lon=? WHERE id=?",
            (target["sw_lat"], target["sw_lat"], target["sw_lon"], target["sw_lon"], rid),
        )
    scoped = eng.grid_replay(cell_size=300.0, region_id=rid)
    assert len(scoped) >= 1
    assert all(d["sw_lat"] == target["sw_lat"] and d["sw_lon"] == target["sw_lon"]
               for d in scoped)
    # at least one of the seed cells is outside this tight bbox
    assert len(scoped) < len(all_cells), "region scope should exclude other cells"
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp)


def test_region_id_none_is_unscoped():
    tmp = tempfile.mktemp(suffix=".db")
    eng = _engine(tmp)
    _seed(eng)
    assert len(eng.grid_replay(cell_size=300.0)) >= 1
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp)


def test_replay_300_never_lower_than_best_100_child():
    """The parity/trust rule: served 300m status rank >= best 100m child rank.

    Replay(A, 300) must be a top-rung summary of replay(100) cells inside it.
    """
    tmp = tempfile.mktemp(suffix=".db")
    eng = _engine(tmp)
    _seed(eng)
    c100 = eng.grid_replay(cell_size=100.0)
    c300 = eng.grid_replay(cell_size=300.0)
    parent = {(d["cell_x"], d["cell_y"]): RANK.get(int(d["status"]), 0) for d in c300}
    assert len(c100) >= 1 and len(c300) >= 1

    # The highest parent rung is set somewhere (a green dot seed is present).
    assert max(parent.values()) >= RANK[BIDIR]

    for d in c100:
        px, py = d["cell_x"] // 3, d["cell_y"] // 3
        assert (px, py) in parent, "100m cell has no 300m parent"
        kid = RANK.get(int(d["status"]), 0)
        assert parent[(px, py)] >= kid, \
            f"300m parent rank < best 100m child rank for ({px},{py})"
    with contextlib.suppress(FileNotFoundError):
        os.unlink(tmp)


def test_app_grid_build_uses_replay_not_snapshot():
    """The render path must not branch to grid_snapshot (dead on render)."""
    with open(os.path.join(os.path.dirname(__file__), "..", "wardriving", "app.py")) as fh:
        src = fh.read()
    assert "cells = coverage.grid_replay(" in src
    # no render-path branch to grid_snapshot remains
    assert "coverage.grid_snapshot(" not in src
    assert "coverage.grid_snapshot_at(" not in src