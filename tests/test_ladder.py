# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Configurable ladder-order tests (GATES.ladder-order.md).

WARD_LADDER=green_top (default) keeps GREEN on top; teal_top (bench) puts TEAL
on top so a cell can keep climbing without clearing data. ladder.order_name()
reads the env at call time, so monkeypatch.setenv is enough.

OPTION-B (2026-12-04): grid_cells is retired — the served grid is derived from
observations. The ladder-order promotion logic (ladder.best) is a pure function
of statuses, tested directly here; the old _upsert_cell table-mutation tests are
replaced by ladder.best assertions against the served ladder.
"""


def _engine(tmp_path, name):
    from wardriving.coverage import CoverageEngine
    from wardriving.db import DB
    return CoverageEngine(DB(str(tmp_path / f"{name}.db")))


# ── G06: default green_top — server-heard wins over a TEAL cell ──────────

def test_g07_green_top_wins(monkeypatch):
    monkeypatch.setenv("WARD_LADDER", "green_top")
    from wardriving import ladder as _ladder
    from wardriving.db import COV_BIDIR, COV_OBS_TEAL
    # green_top order: TEAL < GREEN, so best(TEAL, GREEN) = GREEN
    assert _ladder.best(COV_OBS_TEAL, COV_BIDIR) == COV_BIDIR   # green on top -> wins


# ── G06: bench teal_top — server-heard does NOT demote TEAL ──────────────

def test_g06_teal_top_holds(monkeypatch):
    monkeypatch.setenv("WARD_LADDER", "teal_top")
    from wardriving import ladder as _ladder
    from wardriving.db import COV_BIDIR, COV_OBS_TEAL
    # teal_top order: GREEN < TEAL, so best(GREEN, TEAL) = TEAL
    assert _ladder.best(COV_BIDIR, COV_OBS_TEAL) == COV_OBS_TEAL  # teal on top -> holds


# ── G08: the observer ladder climbs to the higher rung, never demotes ────
# New model (user 2026-10-24): add_observer_observation is pure classification
# (returns the tier; no grid_cells write). The cell's promote-only climb/hold
# is decided by _ladder.best over (served_status, observer_tier) in grid_replay.

def test_g08_climb_or_hold(tmp_path, monkeypatch):
    from wardriving import ladder as _ladder
    from wardriving.db import COV_BIDIR, COV_OBS_TEAL
    # a parked party present -> the observation classifies as TEAL
    monkeypatch.setattr("wardriving.coverage.CoverageEngine.is_node_stationary",
                        lambda *a, **k: True)
    eng = _engine(tmp_path, "green_top")
    tier = eng.add_observer_observation(
        {"lat": 43.0, "lon": -78.8, "ts": 2000, "listener_node": 555, "actor_node": 777})
    assert tier == COV_OBS_TEAL
    # promote-only climb/hold (cell summary via ladder best)
    monkeypatch.setenv("WARD_LADDER", "teal_top")
    assert _ladder.best(COV_BIDIR, COV_OBS_TEAL) == COV_OBS_TEAL      # teal climbs above green
    monkeypatch.setenv("WARD_LADDER", "green_top")
    assert _ladder.best(COV_BIDIR, COV_OBS_TEAL) == COV_BIDIR         # green holds (default)
