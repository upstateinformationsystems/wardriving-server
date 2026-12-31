# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Internet-pairing gate (Gregory 2026-12-01) under the DOT-ONLY model
(Gregory 2026-12-07).

The pairing gate: mesh survey traffic is RECORDED only when the client also
reported the same event over the internet. A simulated legacy `0|lat|lon` on
air — with no matching /api/report — must store its row but be stamped
survey_paired=0. v2 guid replies are internet-backed by construction (their
coords come only from the ward_guids registry).

DOT-ONLY ADDENDUM: observations never paint a cell at all — only synced dots
do. So the pairing stamp is the live, testable contract here; the "paints a
cell" assertions are adapted: a mesh row (paired or not) paints nothing on its
own, and a cell appears only when the client's dot syncs.
"""
import pytest


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    monkeypatch.setenv("WARD_DB", str(tmp_path / "pair.db"))
    monkeypatch.setenv("WARD_AUTH", "off")
    monkeypatch.setenv("WARD_REQUIRE_WARD_CHANNEL", "0")
    # Disable the /api/grid response cache: these tests assert the cell count
    # immediately after a write, and the stale-while-revalidate cache would
    # serve the pre-write body (X-Cache: STALE) while a background rebuild runs.
    monkeypatch.setenv("WARD_CACHE_TTL_S", "0")
    from wardriving.app import create_app
    return create_app()


def _ear(app):
    import wardriving.ingest as ig
    ing = ig.SerialIngest.__new__(ig.SerialIngest)
    ext = app.extensions["wardriving"]
    ing.sink = ext["sink"]
    ing.iface = None
    ing.guid_registry = ext.get("guid_registry")
    ing.rx_pkts = 0
    ing.last_rx_mono = 0.0
    return ing


def _reply(ing, node, lat, lon, pkt_id=1):
    ing._handle({"from": node, "id": pkt_id, "channel": 1,
                 "decoded": {"portnum": "TEXT_MESSAGE_APP",
                             "text": f"0|{lat}|{lon}"},
                 "rxRssi": -42.0, "rxSnr": 5.0})


def _counts(app):
    """Served cell count via the single source of truth (/api/grid) + the
    retained-observation pairing stamp."""
    import sqlite3
    cells = len(app.test_client().get("/api/grid").get_json())
    c = sqlite3.connect(app.extensions["wardriving"]["db"].path)
    rows = c.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
    paired = c.execute("SELECT survey_paired FROM observations WHERE src='rf'"
                       " ORDER BY id DESC LIMIT 1").fetchone()[0]
    return cells, rows, paired


def test_lone_simulated_reply_paints_nothing(app_env):
    ing = _ear(app_env)
    _reply(ing, 42, 42.7502, -78.8001)
    cells, rows, paired = _counts(app_env)
    assert rows == 1, "mesh row must still be STORED (pill/diagnosis)"
    assert paired == 0, "unpaired mesh row must be stamped survey_paired=0"
    assert cells == 0, "simulated air must never paint a cell"


def test_internet_first_then_mesh_pairs_but_paints_nothing(app_env):
    """DOT-ONLY: a paired mesh row is retained evidence, but it paints no cell
    on its own — only a synced dot does."""
    c0 = app_env.test_client()
    c0.post("/api/report", json={"app_id": "gate", "lat": 42.7502, "lon": -78.8001,
                                 "actor_node": 42})
    ing = _ear(app_env)
    _reply(ing, 42, 42.7502, -78.8001)
    cells, rows, paired = _counts(app_env)
    assert paired == 1, "mesh leg with a matching internet report must pair"
    assert cells == 0, "a paired mesh row is evidence, not a cell (dot-only)"


def test_mesh_first_then_internet_repairs_the_stamp(app_env):
    """DOT-ONLY: the internet leg REPAIRS the stored mesh row's pairing stamp;
    it does not paint a cell (no dot synced)."""
    ing = _ear(app_env)
    _reply(ing, 42, 42.7502, -78.8001)
    assert _counts(app_env)[0] == 0, "no paint before the internet leg"
    c0 = app_env.test_client()
    c0.post("/api/report", json={"app_id": "gate", "lat": 42.7502, "lon": -78.8001,
                                 "actor_node": 42})
    cells, rows, paired = _counts(app_env)
    assert paired == 1, "the internet leg must REPAIR the stored mesh row"
    assert cells == 0, "repair fixes the stamp; a dot still paints the cell"


def test_window_edge_outside_paints_nothing(app_env):
    c0 = app_env.test_client()
    c0.post("/api/report", json={"app_id": "gate", "lat": 42.7502, "lon": -78.8001,
                                 "actor_node": 42})
    # a mesh reply 25 minutes late: outside the pairing window
    import wardriving.ingest as ig
    ing = _ear(app_env)
    saved = ig.time.time
    ig.time.time = lambda: saved() + 25 * 60
    try:
        _reply(ing, 42, 42.7502, -78.8001, pkt_id=99)
    finally:
        ig.time.time = saved
    cells, rows, paired = _counts(app_env)
    assert paired == 0, "mesh far outside the window must stay unpaired"


def test_v2_guid_paired_by_construction(app_env):
    c0 = app_env.test_client()
    # internet registers guid -> coords (the ONLY source of the coordinates)
    c0.post("/api/dots", json={"dots": [
        {"dot_id": "d1", "guid": "11aa22bb33cc44dd", "lat": 42.7502, "lon": -78.8001,
         "kind": "coverage"}]}, headers={"X-Client-Id": "gate-client"})
    ing = _ear(app_env)
    ing._handle({"from": 42, "id": 7, "channel": 1,
                 "decoded": {"portnum": "TEXT_MESSAGE_APP",
                             "text": "2|11aa22bb33cc44dd"},
                 "rxRssi": -42.0, "rxSnr": 5.0})
    cells, rows, paired = _counts(app_env)
    assert paired == 1, "v2 guid reply is internet-backed by construction"


def test_gate_off_restores_legacy_stamp(tmp_path, monkeypatch):
    monkeypatch.setenv("WARD_DB", str(tmp_path / "off.db"))
    monkeypatch.setenv("WARD_AUTH", "off")
    monkeypatch.setenv("WARD_REQUIRE_WARD_CHANNEL", "0")
    monkeypatch.setenv("WARD_PAIR_WINDOW_S", "0")
    monkeypatch.setenv("WARD_CACHE_TTL_S", "0")
    from wardriving.app import create_app
    app = create_app()
    app.test_client().post("/api/report", json={"app_id": "gate", "lat": 42.7502,
                                                "lon": -78.8001, "actor_node": 42})
    ing = _ear(app)
    _reply(ing, 42, 42.7502, -78.8001)
    cells, rows, paired = _counts(app)
    assert paired == 1, "window 0 = legacy pair-on-air (revisit knob)"


def test_replay_is_dot_sourced_not_observation_sourced(app_env):
    """DOT-ONLY: grid_replay summarizes ward_dots. Mesh rows (paired or not)
    are retained observations and never appear in the replayed grid."""
    ing = _ear(app_env)
    _reply(ing, 42, 42.7502, -78.8001)          # unpaired -> record-only
    _reply(ing, 43, 42.7512, -78.8001, pkt_id=2)
    c0 = app_env.test_client()
    c0.post("/api/report", json={"app_id": "gate", "lat": 42.7512, "lon": -78.8001,
                                 "actor_node": 43})
    ext = app_env.extensions["wardriving"]
    replayed = ext["coverage"].grid_replay()
    # DOT-ONLY: no dot synced -> the replayed grid is empty regardless of the
    # mesh rows (they are retained observations, not paintable artifacts).
    assert replayed == [], "observations must not appear in the dot-sourced grid"