# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""RF integrity under the DOT-ONLY model (Gregory 2026-12-07).

"Cells represent summarized dots. If it isn't a dot, it doesn't belong in a
cell." The served grid is summarized from ward_dots, which carry NO RF measure —
RSSI/SNR are observation facts, not dot facts. So a served cell NEVER claims a
max_rssi / max_snr, no matter what the retained observations recorded. This is
the strongest form of the old RF-integrity rule (only src='rf' may set a cell's
best RSSI): under dots-only, NOTHING sets it, because the cell is a summary of
dots and a dot has no signal measurement.

The old rule's intent is preserved and strengthened: a client's synthetic
rssi can never fabricate a cell's signal strength, because the cell's signal
strength does not exist at all.
"""
from wardriving.coverage import latlon_to_cell
from wardriving.db import COV_RX

from conftest import DOT_CYAN, DOT_GRAY, DOT_PURPLE


def _cell(coverage, lat, lon, size=300):
    x, y = latlon_to_cell(lat, lon, size)
    for c in coverage.grid_replay():
        if c["cell_x"] == x and c["cell_y"] == y:
            return c
    return None


def _dot(db, lat, lon, kind, dot_id, ts=1_700_000_000_000):
    from wardriving.dots import DotArchive
    DotArchive(db).upsert("c1", [{"dot_id": dot_id, "kind": kind, "ts": ts,
                                  "lat": lat, "lon": lon}])


def test_dot_cell_never_claims_rssi(db, coverage):
    """A dot-sourced cell carries no max_rssi / max_snr — a dot has no RF
    measure, so the cell never fabricates signal strength."""
    _dot(db, 42.9, -78.8, DOT_CYAN, "a")
    row = _cell(coverage, 42.9, -78.8)
    assert row is not None
    assert row["status"] == COV_RX and row["acked"] is True   # cyan ack stands
    assert row["max_rssi"] is None and row["max_snr"] is None  # no RF on a dot


def test_observations_retained_but_never_paint_rssi(db, coverage):
    """The retained observations (including a genuine server-ear RF measure)
    never reach the served cell — the cell is a summary of dots only."""
    coverage.add_observation({"lat": 42.9, "lon": -78.8, "src": "app", "app_id": "a",
                              "actor_node": 0x164, "ts": 1_699_999_999_000})
    coverage.add_observation({"lat": 42.9, "lon": -78.8, "src": "rf",
                              "actor_node": 0x164, "listener_node": 0xF70,
                              "rssi": -50, "snr": 9, "ts": 1_700_000_000_000})
    # no dot synced -> no cell at all
    assert _cell(coverage, 42.9, -78.8) is None
    # sync a dot -> the cell appears, but still carries no RF measure
    _dot(db, 42.9, -78.8, DOT_GRAY, "g")
    coverage._invalidate_replay_cache()   # direct DotArchive write bypasses /api/dots
    row = _cell(coverage, 42.9, -78.8)
    assert row is not None
    assert row["max_rssi"] is None and row["max_snr"] is None


def test_client_heard_flag_never_sets_max_rssi(db, coverage):
    """A purple (heard) dot sets heard=True but never a signal measure."""
    _dot(db, 42.9, -78.8, DOT_PURPLE, "h")
    row = _cell(coverage, 42.9, -78.8)
    assert row["heard"] is True
    assert row["max_rssi"] is None and row["max_snr"] is None