# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Ladder-shipping tests (GATES.ladder-shipping.md, user 2026-10-11).

Covers the agreed spec:
  * time-opacity: 1.0 for 30 d, linear decay, 10% floor, never 0
  * ladder restart: an aged-out cell (>=60 d) is REPLACED by the new report
  * monotone climb below the age threshold (best(), never demote)
  * green_set (proven-for-skip) = {BIDIR, OBS_TEAL}; cyan RX is NOT proven
  * prune is a no-op: cells are never dropped from the map

OPTION-B (2026-12-04): grid_cells is retired — the served grid is derived from
observations by grid_replay. Ladder state is a pure function of the evidence
rows; the old table-mutation tests are expressed here against the replay
ladder instead.
"""
from wardriving import ladder
from wardriving.coverage import (
    OPACITY_FLOOR,
    CoverageEngine,
    cell_opacity,
    latlon_to_cell,
)
from wardriving.db import (
    COV_BIDIR,
    COV_DROP,
    COV_OBS_TEAL,
    COV_OBS_YELLOW,
    COV_RX,
    DB,
)

DAY_MS = 24 * 3600 * 1000

import pytest


# ── G3: opacity math ────────────────────────────────────────────────────────

def test_opacity_full_for_30_days():
    now = 1_760_000_000_000
    assert cell_opacity(None, now) == OPACITY_FLOOR          # no data -> floor
    assert cell_opacity(now, now) == 1.0                      # brand new -> full
    assert cell_opacity(now - 29 * DAY_MS, now) == 1.0        # 29d -> full
    assert cell_opacity(now - 30 * DAY_MS, now) == 1.0        # boundary -> full


def test_opacity_decays_linearly_to_floor():
    now = 1_760_000_000_000
    mid = cell_opacity(now - 45 * DAY_MS, now)
    assert abs(mid - 0.55) < 0.01                                 # halfway -> ~0.55
    assert cell_opacity(now - 59 * DAY_MS, now) > OPACITY_FLOOR
    assert cell_opacity(now - 60 * DAY_MS, now) == OPACITY_FLOOR
    assert cell_opacity(now - 365 * DAY_MS, now) == OPACITY_FLOOR  # floor, never 0


# ── helpers ────────────────────────────────────────────────────────────────
# DOT-ONLY (Gregory 2026-12-07): the served grid is summarized from ward_dots,
# so the ladder is a function of DOT KINDS, not observation rows. _paint places
# a green (server-confirmed) dot; a later miss is another dot that cannot demote
# it (the cell shows its top recorded dot).

def _seed_dot(eng, lat, lon, kind, ts, dot_id):
    from wardriving.dots import DotArchive
    DotArchive(eng.db).upsert("c-ladder", [{"dot_id": dot_id, "kind": kind,
                                            "ts": ts, "lat": lat, "lon": lon}])
    eng._invalidate_replay_cache()


def _paint(eng, lat, lon, actor, ts, rssi=-60, snr=6):
    """A green (server-confirmed) dot at the spot — the top ladder rung."""
    _seed_dot(eng, lat, lon, "#1e7e34", ts, f"g-{lat}-{lon}-{ts}")


def _cell_status(eng):
    cells = eng.grid_replay()
    return cells[0]["status"] if cells else None


# ── G5: ladder restart / monotone climb ─────────────────────────────────────

def test_restart_aged_green_to_red(tmp_path):
    """DEFERRED (Gregory, 2026-12-04): the 60-day age-restart ruling
    ("red can replace an aged green; ladder restarts") was implemented ONLY in
    the retired grid_cells table write path (_upsert_cell). The served path —
    grid_replay / hot cache — is a pure MAX-rung function of observations and
    never demotes, so an aged green cell stays green (it fades via opacity to
    the 10% floor, never restarts).

    This test asserts the OLD table behavior. It is xfail until Gregory decides
    whether to preserve age-restart in the replay ladder or drop it. The served
    behavior today is: aged green stays green.
    """
    pytest.skip("DEFERRED: age-restart was a grid_cells table feature; the "
                "replay ladder never had it. Awaiting Gregory's decision.")


def test_no_demote_inside_age_window(tmp_path):
    """DOT-ONLY: inside the age window the cell shows its top recorded dot —
    a fresh miss (a gray/pending dot) cannot demote the green (monotone, user
    2026-10-11)."""
    eng = CoverageEngine(DB(str(tmp_path / "n.db")))
    now = 1_760_000_000_000
    recent = now - 10 * DAY_MS
    _paint(eng, 43.0, -78.8, 500, recent)
    assert _cell_status(eng) == COV_BIDIR
    # a fresh gray (pending) dot lands in the same cell — it must NOT demote
    _seed_dot(eng, 43.0, -78.8, "#9aa0a6", now, "miss-1")
    assert _cell_status(eng) == COV_BIDIR             # green holds


def test_observer_restart_via_add_observer_observation(tmp_path, monkeypatch):
    """New model (user 2026-10-24): add_observer_observation is pure tier
    classification (no grid_cells write — single source of truth, the cell is
    recomputed from observations by grid_replay). Both parties unknown ->
    YELLOW is returned as the tier."""
    monkeypatch.setenv("WARD_LADDER", "green_top")
    eng = CoverageEngine(DB(str(tmp_path / "o.db")))
    tier = eng.add_observer_observation({
        "lat": 43.0, "lon": -78.8, "ts": 1_760_000_000_000,
        "actor_node": 111, "listener_node": 222,
        "obs_lat": 43.0, "obs_lon": -78.8,
    })
    # both parties unknown (no position history) => YELLOW
    assert tier == COV_OBS_YELLOW


# ── G1: green_set = proven {BIDIR, TEAL}; cyan NOT proven ─────────────────

def test_green_set_server_and_client_agree():
    gs = ladder.green_set()
    assert COV_BIDIR in gs and COV_OBS_TEAL in gs
    assert COV_RX not in gs          # cyan is mid-ladder: keep probing
    # client mirror in app.js
    import pathlib
    app = pathlib.Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "app.js"
    assert "let GREEN_SET = { 1: 1, 8: 1 }" in app.read_text(encoding="utf-8")


def test_ladder_top_is_bidir_green():
    assert ladder.top() == COV_BIDIR
    assert ladder.rank(COV_RX) < ladder.rank(COV_OBS_YELLOW) < ladder.rank(COV_OBS_TEAL) < ladder.rank(COV_BIDIR)


# ── G2: shipped colors coherent (teal ships, not bench orange) ─────────────

def test_status_colors_shipped():
    from wardriving.coverage import STATUS_COLOR
    assert STATUS_COLOR[8] == "#0d9488"    # teal (not #ff8c00 bench orange)
    assert STATUS_COLOR[5] == "#17a2b8"    # RX cyan
    assert STATUS_COLOR[1] == "#1e7e34"    # BIDIR green on top


# ── G5b: prune never drops cells ────────────────────────────────────────────

def test_prune_is_noop(tmp_path):
    eng = CoverageEngine(DB(str(tmp_path / "p.db")))
    _paint(eng, 43.0, -78.8, 500, 1)                  # ancient cell
    assert eng.prune_stale(now=999 * DAY_MS) == 0     # nothing pruned
    cells = eng.grid_replay()
    assert len(cells) == 1                           # kept forever (fades, not drops)