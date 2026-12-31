# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""DB schema + dot-sourced grid tests.

DOT-ONLY MODEL (Gregory's rule, 2026-12-07): "Cells represent summarized
dots. If it isn't a dot, it doesn't belong in a cell." The served grid is
summarized from ward_dots (the client dot archive), NOT observations. Server
observations are retained in full (node pills, co-travel history, WS-sync-delay
reconciliation) but never paint. A hearing — the server's RF ear OR a recon
client on the Wardriving channel — GRADES the client's dot via the pkt_id join
(green/teal/yellow); it never creates a cell of its own.
"""

from wardriving.coverage import (
    COV_BIDIR,
    COV_DISC,
    COV_DROP,
    COV_RX,
    COV_TX,
    CoverageEngine,
    classify,
    latlon_to_cell,
)
from wardriving.db import COV_CO_TRAVEL, COV_OBS_TEAL, COV_OBS_YELLOW

from conftest import (DOT_CYAN, DOT_GRAY, DOT_GREEN, DOT_PURPLE, DOT_RED,
                      DOT_TEAL, DOT_YELLOW)


def test_db_schema_tables(db, coverage):
    with db.conn() as c:
        tables = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    # DOT-ONLY (2026-12-07): grid_cells is retired AND ward_dots is the served
    # grid's source — it must exist in the base schema. grid_cells must NOT be
    # recreated.
    assert {"nodes", "observations", "rides", "app_clients", "ward_dots"} <= tables
    assert "grid_cells" not in tables


def test_observation_alone_paints_no_cell(db, coverage):
    """The rule's core: a raw observation is NOT a dot. Client reports and
    server-ear hearings are retained but never create a cell on their own."""
    coverage.add_observation({"ts": 500, "src": "app", "lat": 11.07, "lon": -98.88,
                              "actor_node": 500})
    coverage.add_observation({"ts": 1000, "src": "rf", "lat": 11.07, "lon": -98.88,
                              "rssi": -40, "actor_node": 500, "listener_node": 1})
    with db.conn() as c:
        n = c.execute("SELECT count(*) n FROM observations").fetchone()["n"]
    assert n == 2, "observations are still retained"
    cells = coverage.grid_replay()
    assert cells == [], "an observation is not a dot — it must paint no cell"


def test_dot_paints_a_cell(db, coverage, seed_dot):
    """A synced client dot is the only artifact that yields a cell."""
    seed_dot(11.07, -98.88, kind=DOT_GRAY)
    cells = coverage.grid_replay()
    assert len(cells) == 1
    assert cells[0]["sample_count"] >= 1
    # gray/pending renders at the floor
    assert cells[0]["status"] == COV_DROP


def test_dot_cell_status_is_best_dot_kind(db, coverage, seed_dot):
    """The cell shows its top recorded dot (monotone climb, 2026-10-11)."""
    seed_dot(11.07, -98.88, kind=DOT_GRAY, dot_id="g")
    seed_dot(11.07, -98.88, kind=DOT_CYAN, dot_id="c")
    cells = coverage.grid_replay()
    assert len(cells) == 1
    assert cells[0]["status"] == COV_RX, "cyan/acked outranks gray/pending"


def test_partial_observation_no_crash(db, coverage):
    """Missing optional columns should not raise (observation retention path)."""
    coverage.add_observation({"src": "rf", "lat": 11.0, "lon": -98.0})  # no app_id/actor/rssi
    with db.conn() as c:
        n = c.execute("SELECT count(*) n FROM observations").fetchone()["n"]
    assert n == 1


def test_grid_cells_separate_cells(db, coverage, seed_dot):
    """Dots in far-apart locations key distinct cells."""
    seed_dot(11.0, -98.0, dot_id="a")
    seed_dot(45.0, -75.0, dot_id="b")   # far away
    assert len(coverage.grid_replay()) == 2


def test_classify():
    # final ladder (user 2026-10-11 + 2026-10-27): cell = top recorded dot,
    # and a server RF hearing IS the green dot — no same-cell ack required.
    assert classify(None, 0) == COV_DROP                     # nothing at all
    assert classify(-10, 1, has_rf=True) == COV_BIDIR        # RF heard → green
    assert classify(-95, 1, has_rf=True) == COV_BIDIR        # even weak usable RF = green
    assert classify(-10, 1, has_rf=True, acked=True) == COV_BIDIR  # RF (+ack) = green
    assert classify(None, 0, acked=True) == COV_RX          # client ack alone → cyan (ack dot)
    assert classify(None, 0, heard=True) == COV_DISC         # client heard → low
    assert classify(-10, 1) == COV_TX                        # web report, nothing proven
    assert classify(None, 0, acked=True, heard=True) == COV_RX   # ack outranks heard
    # unusable RF measures are telemetry, never green
    assert classify(-128, 1, has_rf=True) == COV_RX
    assert classify(0, 1, has_rf=True) == COV_RX


def test_latlon_to_cell_deterministic():
    assert latlon_to_cell(11.07, -98.88) == latlon_to_cell(11.07, -98.88)
    a = latlon_to_cell(11.07, -98.88)
    b = latlon_to_cell(11.0702, -98.8802)  # ~22m away -> same 300m cell
    assert a == b


# ── dot grading (Gregory's model, 2026-12-07) ───────────────────────────
# "Client makes a dot, server hears it, server tells client dot is now green."
# The hearing grades the dot via the pkt_id join; the dot's kind flips and the
# cell re-summarizes. A recon hearing grades teal/yellow by the ladder tier.

def test_grading_greens_a_dot_via_pkt_id(db, coverage, seed_dot, grade_dot):
    """Server ear hears the dot's packet -> the dot grades green in place."""
    seed_dot(11.05, -98.8, kind=DOT_GRAY, pkt_id=42)
    base = coverage.grid_replay()
    assert len(base) == 1 and base[0]["status"] == COV_DROP   # gray = floor
    assert grade_dot(42, DOT_GREEN) is True
    cells = coverage.grid_replay()
    assert len(cells) == 1
    assert cells[0]["status"] == COV_BIDIR, "the dot graded green"


def test_grading_never_demotes(db, coverage, seed_dot, grade_dot):
    """A green dot stays green under a weaker grade (confirmed-never-demoted)."""
    seed_dot(11.05, -98.8, kind=DOT_GREEN, pkt_id=1)
    assert grade_dot(1, DOT_TEAL) is False       # teal < green
    cells = coverage.grid_replay()
    assert cells[0]["status"] == COV_BIDIR


def test_grading_recon_teal(db, coverage, seed_dot, grade_dot):
    """A recon hearing resolves the fixed-spot/hop tier -> the dot grades teal."""
    seed_dot(11.25, -98.55, kind=DOT_PURPLE, pkt_id=77)
    base = coverage.grid_replay()
    assert base[0]["status"] == COV_DISC          # purple/heard
    assert grade_dot(77, DOT_TEAL) is True
    cells = coverage.grid_replay()
    assert cells[0]["status"] == COV_OBS_TEAL


def test_grading_recon_yellow(db, coverage, seed_dot, grade_dot):
    """A recon hearing resolves the moving-pair tier -> the dot grades yellow."""
    seed_dot(11.25, -98.55, kind=DOT_PURPLE, pkt_id=78)
    assert grade_dot(78, DOT_YELLOW) is True
    cells = coverage.grid_replay()
    assert cells[0]["status"] == COV_OBS_YELLOW


def test_grading_unmatched_pkt_id_is_noop(db, coverage, grade_dot):
    """Grading a pkt_id with no matching dot changes nothing, paints nothing."""
    assert grade_dot(999999, DOT_GREEN) is False
    assert coverage.grid_replay() == []


def test_recon_row_alone_paints_no_cell(db, coverage):
    """A retained recon/observer observation is evidence, never a cell — under
    the dot-only model it has no paint path at all (it grades a dot instead)."""
    from tests.test_coverage import _insert_obs
    _insert_obs(db, src="obs", observer_role="observer", actor_node=999,
                listener_node=111, lat=11.05, lon=-98.8, obs_lat=11.051,
                obs_lon=-98.8, pkt_id=21)
    cells = coverage.grid_replay()
    assert cells == [], f"recon-only observation must not render: {cells}"


def _insert_obs(db, **kw):
    """Insert a raw observation row (retention path — never paints)."""
    defaults = {"ts": 1000, "src": "app", "actor_node": 1, "listener_node": None,
                "lat": 11.07, "lon": -98.88, "rssi": None, "snr": None,
                "portnum": None, "observer_role": None, "pkt_id": None,
                "obs_lat": None, "obs_lon": None, "client_heard": 0,
                "client_acked": 0, "heard_from": None}
    defaults.update(kw)
    cols = ", ".join(defaults)
    ph = ", ".join("?" * len(defaults))
    with db.conn() as c:
        c.execute(f"INSERT INTO observations ({cols}) VALUES ({ph})", list(defaults.values()))


# ── co-travel detector (pure logic — reads retained observation histories) ─
# Co-travel scoring is a node-position-history computation over retained
# observations; it is NOT a paint path. Under the dot-only model the detector
# still runs (it feeds dot grading / co-travel dot promotion), so these tests
# are unchanged — they seed position histories via observations and assert on
# is_co_travel(), never on cells.

def _seed_co_travel_pair(db, base=None, n=6):
    """Insert position histories for two nodes A(999) & B(222) that MOVE
    TOGETHER: same timestamps, always within a few hundred metres, walking a
    line. Uses real wall-clock timestamps so the co-travel window
    (now - ts <= 2h) sees them as "now". Returns the ts used."""
    import time as _time
    base = base if base is not None else int(_time.time() * 1000)
    for i in range(n):
        t = base + i * 60_000
        latA = 11.25 + i * 0.001;  lonA = -98.55 + i * 0.001   # A ahead
        latB = 11.2495 + i * 0.001; lonB = -98.5495 + i * 0.001  # B ~55m behind
        _insert_obs(db, src="app", actor_node=999, listener_node=999,
                    lat=latA, lon=lonA, ts=t)
        _insert_obs(db, src="app", actor_node=222, listener_node=222,
                    lat=latB, lon=lonB, ts=t)
    return base + (n - 1) * 60_000


def test_co_travel_detector_moving_together():
    import tempfile
    from wardriving.db import DB
    db = DB(tempfile.mktemp(suffix=".db"))
    cov = CoverageEngine(db)
    _seed_co_travel_pair(db)   # A & B walk together
    now = int(__import__("time").time() * 1000) + 5 * 60_000
    assert cov.is_co_travel(999, 222, now_ms=now), "moving pair must be co-travel"
    assert not cov.is_co_travel(999, 999, now_ms=now), "self is never co-travel"


def test_co_travel_detector_opposite_directions():
    import tempfile, time
    from wardriving.db import DB
    db = DB(tempfile.mktemp(suffix=".db"))
    cov = CoverageEngine(db)
    base = int(time.time() * 1000)
    for i in range(6):
        t = base + i * 60_000
        _insert_obs(db, src="app", actor_node=999, listener_node=999,
                    lat=11.25 + i * 0.01, lon=-98.55, ts=t)   # A moves NE fast
        _insert_obs(db, src="app", actor_node=222, listener_node=222,
                    lat=11.25 + (5 - i) * 0.01, lon=-98.56, ts=t)  # B moves opposite
    assert not cov.is_co_travel(999, 222, now_ms=base + 5 * 60_000), \
        "nodes diverging are not co-travel"


def test_co_travel_pass_by_same_path_time_shifted_not_co_travel():
    """Same corridor, but shifted in time so no fix pair aligns: A runs the
    route a full 6 minutes after B, so every A fix is outside the 2-min tolerance
    of B's fixes — two drivers passing at different times, NOT traveling
    together. Under the old 5-min tolerance the nearest-neighbour snap wrongly
    flagged this as co-travel (regression 2026-10-25)."""
    import tempfile, time
    from wardriving.db import DB
    db = DB(tempfile.mktemp(suffix=".db"))
    cov = CoverageEngine(db)
    base = int(time.time() * 1000)
    for i in range(6):                            # B first, then A on the same path 6 min late
        _insert_obs(db, src="app", actor_node=222, listener_node=222,
                    lat=11.25 + i * 0.001, lon=-98.55 + i * 0.001, ts=base + i * 60_000)
        _insert_obs(db, src="app", actor_node=999, listener_node=999,
                    lat=11.25 + i * 0.001, lon=-98.55 + i * 0.001,
                    ts=base + (i + 6) * 60_000)
    assert not cov.is_co_travel(999, 222, now_ms=base + 12 * 60_000), \
        "time-shifted same-route pass-by must NOT be called co-travel"


def test_heard_from_survives_ingest_and_is_attributable(db, coverage):
    """A client_heard (purple/DISC) observation must record WHICH foreign node
    produced the traffic (heard_from). The purple dot is attributable to its
    source, so co-travel (a purple dot caused only by a traveling partner) is
    detectable from the data — not a nameless 'I heard something'. The
    observation is retained; under the dot-only model it never paints, but the
    attribution is what co-travel detection reads."""
    _insert_obs(db, src="app", actor_node=222, listener_node=222, client_heard=1,
                lat=11.25, lon=-98.55, heard_from=999)
    _insert_obs(db, src="rf", actor_node=999, listener_node=2000000001,
                lat=11.05, lon=-98.8, rssi=-60)
    # the underlying observation retains its source foreign node
    row = db._conn.execute(
        "SELECT actor_node, heard_from FROM observations WHERE client_heard=1").fetchone()
    assert row[0] == 222 and row[1] == 999, \
        f"heard_from must name the source (actor=222 B, heard_from=A=999): {tuple(row)}"