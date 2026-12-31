# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for first-mapped leaderboard + contributions (F5)."""


def _seed(coverage):
    # client 'alpha' maps a cell first; server RF maps another; beta maps one
    coverage.add_observation({"ts": 1_000, "src": "app", "app_id": "alpha",
                              "lat": 11.000, "lon": -98.900})
    coverage.add_observation({"ts": 2_000, "src": "app", "app_id": "alpha",
                              "lat": 11.0001, "lon": -98.9001})   # same cell again
    coverage.add_observation({"ts": 3_000, "src": "rf", "actor_node": 0x11,
                              "listener_node": 0x01, "rssi": -80,
                              "lat": 11.010, "lon": -98.910})
    coverage.add_observation({"ts": 4_000, "src": "app", "app_id": "beta",
                              "lat": 11.020, "lon": -98.920})


def test_leaderboard_first_mapped(client, app):
    cov = app.extensions["wardriving"]["coverage"]
    _seed(cov)
    j = client.get("/api/leaderboard").get_json()
    assert j["ok"] is True
    assert j["total_first_mapped"] == 3
    top = j["leaderboard"][0]
    assert top["name"] == "alpha" and top["first_mapped_cells"] == 1
    names = {r["name"] for r in j["leaderboard"]}
    assert {"alpha", "beta", "server"} <= names
    # repeat obs in the SAME cell don't add another first-mapped credit
    alpha = next(r for r in j["leaderboard"] if r["name"] == "alpha")
    assert alpha["observations"] == 2 and alpha["first_mapped_cells"] == 1


def test_contributions_dashboard(client, app):
    cov = app.extensions["wardriving"]["coverage"]
    _seed(cov)
    j = client.get("/api/contributions/beta").get_json()
    assert j["ok"] is True
    assert j["mine"]["first_mapped_cells"] == 1
    assert j["rank"] >= 1
    assert j["map_totals"]["mappers"] == 3


def test_contributions_unknown_client(client):
    j = client.get("/api/contributions/nobody").get_json()
    assert j["mine"]["observations"] == 0 and j["rank"] is None
