# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for /api/topology — repeater coverage + neighbor lines (round-4 F11)."""


def _seed(app):
    db = app.extensions["wardriving"]["db"]
    cov = app.extensions["wardriving"]["coverage"]
    # Three nodes with positions, Buffalo-ish around lat 43 / lon -78.9.
    for n in [
        {"node_num": 0x11, "long_name": "Alpha Node", "short_name": "ALP",
         "last_lat": 43.05, "last_lon": -78.90, "last_alt": None, "last_seen": 1_000},
        {"node_num": 0x22, "long_name": "Beta Node", "short_name": "BET",
         "last_lat": 43.02, "last_lon": -78.88, "last_alt": None, "last_seen": 2_000},
        {"node_num": 0x33, "long_name": "Gamma Repeater", "short_name": "GAM",
         "last_lat": 43.10, "last_lon": -78.95, "last_alt": None, "last_seen": 3_000},
    ]:
        db.upsert_node(n)

    # Heard links: Beta heard Alpha (x2), Gamma heard Alpha (x1).
    # Gamma's transmissions (actor=0x33) heard across 2 cells (repeater coverage).
    cov.add_observation({"ts": 1_100, "src": "rf", "actor_node": 0x11,
                         "listener_node": 0x22, "lat": 43.02, "lon": -78.88,
                         "rssi": -70})
    cov.add_observation({"ts": 1_200, "src": "rf", "actor_node": 0x11,
                         "listener_node": 0x22, "lat": 43.02, "lon": -78.88,
                         "rssi": -66})
    cov.add_observation({"ts": 1_300, "src": "rf", "actor_node": 0x11,
                         "listener_node": 0x33, "lat": 43.10, "lon": -78.95,
                         "rssi": -80})
    # Gamma as actor (repeater) — transmissions heard in two separate cells.
    cov.add_observation({"ts": 2_000, "src": "rf", "actor_node": 0x33,
                         "listener_node": 0x11, "lat": 43.05, "lon": -78.90,
                         "rssi": -60})
    cov.add_observation({"ts": 2_100, "src": "rf", "actor_node": 0x33,
                         "listener_node": 0x22, "lat": 43.02, "lon": -78.88,
                         "rssi": -58})


def test_topology_nodes_and_links(client, app):
    _seed(app)
    r = client.get("/api/topology")
    assert r.status_code == 200
    d = r.get_json()
    assert d["ok"] is True
    # 3 nodes with positions
    assert len(d["nodes"]) == 3
    # directed heard links: (listener=0x22 heard actor=0x11) count 2,
    #                        (listener=0x33 heard actor=0x11) count 1
    links = {(l["from"], l["to"]): l for l in d["links"]}
    assert (0x22, 0x11) in links and links[(0x22, 0x11)]["count"] == 2
    assert (0x33, 0x11) in links and links[(0x33, 0x11)]["count"] == 1
    assert links[(0x22, 0x11)]["best_rssi"] == -66    # strongest
    assert "coverage_cells" not in d                   # no node selected


def test_topology_coverage_for_node(client, app):
    _seed(app)
    r = client.get("/api/topology?node=0x33")
    assert r.status_code == 200
    d = r.get_json()
    assert d["node"] == 0x33
    cells = { (c["cell_x"], c["cell_y"]): c for c in d["coverage_cells"] }
    assert len(cells) >= 2                             # heard across 2 cells
    # Gamma's own transmission was heard at 2 distinct 300m cells.
    assert all(c["cell_size"] == 300.0 for c in d["coverage_cells"])


def test_topology_ignores_self_links(client, app):
    _seed(app)
    # a self-hear (listener == actor) must not appear as a link
    db = app.extensions["wardriving"]["db"]
    cov = app.extensions["wardriving"]["coverage"]
    db.upsert_node({"node_num": 0x44, "long_name": None, "short_name": "SLF",
                    "last_lat": 43.0, "last_lon": -78.9, "last_alt": None,
                    "last_seen": 5_000})
    cov.add_observation({"ts": 5_100, "src": "rf", "actor_node": 0x44,
                         "listener_node": 0x44, "lat": 43.0, "lon": -78.9,
                         "rssi": -50})
    d = client.get("/api/topology").get_json()
    assert all(l["from"] != l["to"] for l in d["links"])
