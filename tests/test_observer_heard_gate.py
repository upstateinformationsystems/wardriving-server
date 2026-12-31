# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""KNOWN-WARDRIVER gate for hear-as-observer (GATES.recon-gate.md, 2026-11-21)
under the DOT-ONLY model (Gregory 2026-12-07).

Root cause this pins: a wardriver decoding ANY foreign packet (dominated by
the boot/connect-burst POSITION_APP broadcasts) used to file an observer
confirmation and promote cells to the RECON tiers (TEAL 8 / YELLOW 9). Only a
node that has opted into wardriving (lifetime src='app' report) may now
contribute observer evidence.

DOT-ONLY ADDENDUM: observations never paint a cell at all — only synced dots
do. So the stranger-hear gate is now doubly guaranteed: a stranger hear writes
no observer row (ingress gate, still tested below) AND even a legitimate
observer row paints nothing, because the served grid summarizes ward_dots. The
observer-row assertions (G1 ingress, G3 telemetry, G4 relay) remain the live
gate; the cell-painting assertions are adapted to the dot-only grid.
"""

import sqlite3

import pytest

from conftest import DOT_GRAY


@pytest.fixture
def gated_app(tmp_path, monkeypatch):
    """App with observer mode ON (the gate lives INSIDE the observer path)."""
    from wardriving.app import create_app
    monkeypatch.setenv("WARD_DB", str(tmp_path / "gate.db"))
    monkeypatch.setenv("WARD_SECRET", "test-secret-key")
    monkeypatch.setenv("WARD_OBSERVER", "on")
    monkeypatch.delenv("WARD_AUTH", raising=False)
    a = create_app()
    yield a
    a.extensions["wardriving"]["db"].close()


def _report(client, obs, key="test-secret-key"):
    return client.post("/api/report", json=obs, headers={"X-API-Key": key})


def _dot(app, lat, lon, kind=DOT_GRAY, dot_id=None, ts=1_000):
    from wardriving.dots import DotArchive
    DotArchive(app.extensions["wardriving"]["db"]).upsert(
        "c-gate", [{"dot_id": dot_id or f"d-{lat}-{lon}", "kind": kind,
                    "ts": ts, "lat": lat, "lon": lon}])
    app.extensions["wardriving"]["coverage"]._invalidate_replay_cache()
    hc = app.config.get("HOT_CACHE")
    if hc is not None:
        hc.invalidate()
    # The real /api/dots endpoint also clears the SWR JSON cache so the next
    # /api/grid read is a fresh build (write-then-read correctness). This helper
    # writes via DotArchive directly, so it must clear it too.
    jc = app.extensions.get("wardriving", {}).get("json_cache")
    if jc is not None:
        jc.clear()


def _obs_rows(client_app):
    dbp = client_app.extensions["wardriving"]["db"].path
    con = sqlite3.connect(str(dbp))
    try:
        return list(con.execute(
            "SELECT src, observer_role, actor_node, listener_node, portnum"
            " FROM observations WHERE src='obs' OR observer_role IS NOT NULL"
            " AND observer_role != '' ORDER BY ts"))
    finally:
        con.close()


def _cell_at(grid, lat, lon, tol=0.01):
    return [c for c in grid if abs(c["sw_lat"] - lat) < tol
            and abs(c["sw_lon"] - lon) < tol]


# ── G1 ingress ────────────────────────────────────────────────────────────

def test_ingress_stranger_hear_writes_no_observer_row(gated_app):
    """Hearing a node that has NEVER posted src='app' (a boot-burst stranger:
    the Caz/FlyinRyan solar-station case) must write no observer row — this is
    the exact reported defect. DOT-ONLY: it also paints no cell (no dot)."""
    cl = gated_app.test_client()
    # wardriver 5001 reports; then decodes stranger 5002's POSITION_APP.
    _report(cl, {"lat": 43.15, "lon": -78.90, "actor_node": 5001, "src": "app"})
    r = _report(cl, {"lat": 43.15, "lon": -78.90, "actor_node": 5001,
                     "client_heard": 1, "heard_from": 5002,
                     "heard_lat": 43.16, "heard_lon": -78.91,
                     "pkt_id": 777001})
    assert r.status_code == 200 and r.get_json()["ok"] is True
    rows = _obs_rows(gated_app)
    assert not [x for x in rows if x[0] == "obs"], \
        f"stranger hear must not write an observer row: {rows}"
    grid = cl.get("/api/grid", headers={"X-API-Key": "test-secret-key"}).get_json()
    # DOT-ONLY: no dot synced -> no cells at all, stranger or otherwise.
    assert grid == [], f"stranger hear must paint no cell: {grid}"


def test_ingress_known_wardriver_hear_still_writes_observer_row(gated_app):
    """A hear of a node that HAS joined wardriving still earns observer
    evidence (keeps the 2026-10-25 feature working). DOT-ONLY: the observer row
    is retained, but it paints no cell on its own — a dot must sync."""
    cl = gated_app.test_client()
    _report(cl, {"lat": 43.17, "lon": -78.92, "actor_node": 5004, "src": "app"})
    _report(cl, {"lat": 43.18, "lon": -78.93, "actor_node": 5003, "src": "app"})
    r = _report(cl, {"lat": 43.17, "lon": -78.92, "actor_node": 5003,
                     "client_heard": 1, "heard_from": 5004,
                     "heard_lat": 43.17, "heard_lon": -78.92,
                     "pkt_id": 777002})
    assert r.status_code == 200
    obs = [x for x in _obs_rows(gated_app) if x[0] == "obs"]
    assert obs and obs[0][1] == "observer" and obs[0][2] == 5004
    # DOT-ONLY: the observer row is evidence, not a cell. Sync a dot and the
    # cell appears (graded by the dot's kind, not by the observer row).
    grid = cl.get("/api/grid", headers={"X-API-Key": "test-secret-key"}).get_json()
    assert grid == [], "an observer row must not paint a cell on its own"
    _dot(gated_app, 43.17, -78.92)
    grid = cl.get("/api/grid", headers={"X-API-Key": "test-secret-key"}).get_json()
    assert len(grid) == 1, "the synced dot paints exactly one cell"


def test_ingress_stranger_joins_mid_session_flips_gate(gated_app):
    """Negative results must NOT be sticky: a node first heard as a stranger
    (no observer row), then posts its own report, then heard again — the
    second hear DOES write the observer row."""
    cl = gated_app.test_client()
    _report(cl, {"lat": 43.20, "lon": -78.95, "actor_node": 5006, "src": "app"})
    heard = {"lat": 43.20, "lon": -78.95, "actor_node": 5006,
             "client_heard": 1, "heard_from": 5007,
             "heard_lat": 43.21, "heard_lon": -78.96, "pkt_id": 777003}
    _report(cl, heard)
    assert not [x for x in _obs_rows(gated_app) if x[0] == "obs"]
    _report(cl, {"lat": 43.21, "lon": -78.96, "actor_node": 5007, "src": "app"})
    # new pkt_id per hear: the flood guard rate-limits repeats per node+pkt
    _report(cl, {**heard, "pkt_id": 777004})
    obs = [x for x in _obs_rows(gated_app) if x[0] == "obs"]
    assert obs and obs[-1][2] == 5007, \
        f"joining wardriver must flip the gate on the next hear: {obs}"


# ── G2 replay self-heal ───────────────────────────────────────────────────

def _insert_raw(app, ts, src, actor, listener, lat, lon, olat, olon,
                portnum, role, pkt):
    dbp = app.extensions["wardriving"]["db"].path
    con = sqlite3.connect(str(dbp))
    con.execute(
        "INSERT INTO observations (ts, src, actor_node, listener_node, lat,"
        " lon, obs_lat, obs_lon, hops, portnum, rssi, snr, observer_role,"
        " pkt_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (ts, src, actor, listener, lat, lon, olat, olon, None, portnum,
         None, None, role, pkt))
    con.commit()
    con.close()


def test_replay_historical_stranger_hear_rows_cannot_promote(gated_app):
    """Rows ALREADY in the DB from before the fix (observer POSITION_APP
    hears of strangers) must not paint recon on replay. DOT-ONLY: observations
    never paint at all, so a planted stranger-hear row paints nothing whether
    or not the gate would have caught it."""
    cl = gated_app.test_client()
    cov = gated_app.extensions["wardriving"]["coverage"]
    # plant a PRE-FIX stranger-hear observer row.
    _insert_raw(gated_app, 4_000, "obs", 6002, 6001, 43.26, -78.98,
                43.25, -78.99, "POSITION_APP", "observer", 888001)
    cov._invalidate_replay_cache()
    grid = cl.get("/api/grid", headers={"X-API-Key": "test-secret-key"}).get_json()
    # DOT-ONLY: no dot -> no cell, stranger-hear row paints nothing.
    assert grid == [], f"historical stranger-hear row must not paint: {grid}"


def test_replay_observer_row_for_wardriver_actor_still_retained(gated_app):
    """Same planted-row mechanic but the OBSERVED node is a known wardriver:
    the row is retained as evidence. DOT-ONLY: it still paints no cell on its
    own — a dot must sync for a cell to appear."""
    cl = gated_app.test_client()
    _report(cl, {"lat": 43.28, "lon": -78.94, "actor_node": 6003, "src": "app"})
    _report(cl, {"lat": 43.29, "lon": -78.93, "actor_node": 6004, "src": "app"})
    cov = gated_app.extensions["wardriving"]["coverage"]
    _insert_raw(gated_app, 5_000, "obs", 6004, 6003, 43.28, -78.94,
                43.28, -78.94, "POSITION_APP", "observer", 888002)
    cov._invalidate_replay_cache()
    grid = cl.get("/api/grid", headers={"X-API-Key": "test-secret-key"}).get_json()
    # DOT-ONLY: the observer row is retained evidence, not a painted cell.
    assert grid == [], "an observer row must not paint a cell on its own"
    obs = [x for x in _obs_rows(gated_app) if x[0] == "obs"]
    assert obs, "the wardriver-observed row is retained as evidence"


# ── G3 telemetry untouched ────────────────────────────────────────────────

def test_telemetry_companion_row_still_written_for_stranger(gated_app):
    """The co-travel companion row (src='telemetry') must survive the gate —
    co-travel scoring needs foreign position history even for strangers."""
    cl = gated_app.test_client()
    _report(cl, {"lat": 43.31, "lon": -78.97, "actor_node": 6005, "src": "app"})
    _report(cl, {"lat": 43.31, "lon": -78.97, "actor_node": 6005,
                 "client_heard": 1, "heard_from": 6006,
                 "heard_lat": 43.32, "heard_lon": -78.98,
                 "pkt_id": 777005})
    dbp = gated_app.extensions["wardriving"]["db"].path
    con = sqlite3.connect(str(dbp))
    tel = list(con.execute(
        "SELECT actor_node, lat, lon FROM observations WHERE src='telemetry'"))
    con.close()
    assert tel and tel[0][0] == 6006, \
        f"telemetry companion row missing for stranger hear: {tel}"
    # telemetry is never painted: no cell at the companion position
    grid = cl.get("/api/grid", headers={"X-API-Key": "test-secret-key"}).get_json()
    assert not _cell_at(grid, 43.32, -78.98)


# ── G4 survey-relay recon rows not gated ─────────────────────────────────

def test_relay_survey_payload_recon_row_retained_not_painted(gated_app):
    """Explicit recon RELAY rows (survey payload in portnum, role 'recon') are
    retained as evidence even when the observed actor id is not in
    client_actors — the gate targets POSITION_APP hears ONLY. DOT-ONLY: the
    row is retained but paints no cell on its own."""
    cl = gated_app.test_client()
    cov = gated_app.extensions["wardriving"]["coverage"]
    # relay of a survey report by unknown actor 6008 (survey-contract payload)
    _insert_raw(gated_app, 6_000, "obs", 6008, 6007, 43.35, -78.90,
                43.35, -78.90, "0|lat|lon", "recon", 888003)
    cov._invalidate_replay_cache()
    grid = cl.get("/api/grid", headers={"X-API-Key": "test-secret-key"}).get_json()
    # DOT-ONLY: retained evidence, not a painted cell.
    assert grid == [], "a recon relay row must not paint a cell on its own"
    obs = [x for x in _obs_rows(gated_app) if x[0] == "obs"]
    assert obs, "the survey-relay recon row is retained as evidence"


# ── G5 cell_detail parity ────────────────────────────────────────────────

def test_cell_detail_ignores_stranger_hear_rows(gated_app):
    """The popup winner must mirror the map: a planted stranger-hear row may
    not surface a recon-tier winner in cell_detail. DOT-ONLY: cell_detail is
    gated on a dot — no dot, no detail at all."""
    cl = gated_app.test_client()
    _report(cl, {"lat": 43.38, "lon": -78.85, "actor_node": 6009, "src": "app"})
    cov = gated_app.extensions["wardriving"]["coverage"]
    _insert_raw(gated_app, 7_000, "obs", 6010, 6009, 43.39, -78.84,
                43.38, -78.85, "POSITION_APP", "observer", 888004)
    cov._invalidate_replay_cache()
    from wardriving.coverage import latlon_to_cell
    cx, cy = latlon_to_cell(43.38, -78.85, cov.cell_size)
    detail = cov.cell_detail(cx, cy)
    # DOT-ONLY: no dot in the cell -> no detail (the popup mirrors the map).
    assert detail is None, \
        f"cell_detail must be None without a dot: {detail}"