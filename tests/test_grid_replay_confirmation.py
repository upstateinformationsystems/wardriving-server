# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Regression: grid_replay() (the 100m / alt-grid path) must surface the
client-leg confirmation flags (heard/acked) — exactly like the stored
grid_snapshot() path — so the two grid sizes render the same colours for the
same underlying data.

DOT-ONLY MODEL (Gregory 2026-12-07): the served grid is summarized from
ward_dots, so the heard/acked flags derive from the DOT KINDS in the cell —
purple (#b388ff) = heard, cyan (#17a2b8) = acked — not from observation
columns. Observations are retained but never paint.
"""

from wardriving.coverage import CoverageEngine
from wardriving.db import COV_BIDIR, COV_DISC, COV_RX, DB

from conftest import DOT_CYAN, DOT_GRAY, DOT_GREEN, DOT_PURPLE


def _cell_for(eng, lat, lon, size):
    cells = eng.grid_replay(cell_size=size)
    for c in cells:
        if c["sw_lat"] <= lat < c["sw_lat"] + size and c["sw_lon"] <= lon < c["sw_lon"] + size:
            return c
    return None


def _dot(db, lat, lon, kind, dot_id, ts=1000):
    from wardriving.dots import DotArchive
    DotArchive(db).upsert("c1", [{"dot_id": dot_id, "kind": kind, "ts": ts,
                                  "lat": lat, "lon": lon}])


def test_replay_surfaces_heard_and_acked(tmp_path):
    """A purple (heard) + cyan (acked) dot in the cell must set heard/acked on
    the replayed cell, even though grid_replay performs no DB writes."""
    db = DB(str(tmp_path / "t.db"))
    eng = CoverageEngine(db)
    _dot(db, 43.0, -78.8, DOT_PURPLE, "h", ts=1000)
    _dot(db, 43.0, -78.8, DOT_CYAN, "a", ts=1500)

    cell = _cell_for(eng, 43.0, -78.8, 100.0)
    assert cell is not None
    assert cell["heard"] is True
    assert cell["acked"] is True


def test_replay_no_confirmation_defaults_false(tmp_path):
    """A cell whose only dot is gray (no client-leg confirmation) must default
    heard/acked to False, so an unconfirmed rung is not spuriously masked."""
    db = DB(str(tmp_path / "t.db"))
    eng = CoverageEngine(db)
    _dot(db, 43.0, -78.8, DOT_GRAY, "g", ts=1000)

    cell = _cell_for(eng, 43.0, -78.8, 100.0)
    assert cell is not None
    assert cell["status"] != COV_BIDIR   # gray is not the server-confirmed green
    assert cell["heard"] is False
    assert cell["acked"] is False


def test_replay_green_dot_is_bidir(tmp_path):
    """A green (server-confirmed) dot renders the cell BIDIR — the top rung."""
    db = DB(str(tmp_path / "t.db"))
    eng = CoverageEngine(db)
    _dot(db, 43.0, -78.8, DOT_GREEN, "gr", ts=1000)

    cell = _cell_for(eng, 43.0, -78.8, 100.0)
    assert cell is not None
    assert cell["status"] == COV_BIDIR   # green = the server-confirmed rung


def test_replay_heard_persists_across_alt_size(tmp_path):
    """The flags must survive replay at BOTH 100m and 300m (the two grid sizes)."""
    db = DB(str(tmp_path / "t.db"))
    eng = CoverageEngine(db)
    _dot(db, 43.0, -78.8, DOT_PURPLE, "h", ts=1000)

    for size in (100.0, 300.0):
        cell = _cell_for(eng, 43.0, -78.8, size)
        assert cell is not None
        assert cell["heard"] is True, f"size {size:g} dropped heard flag"