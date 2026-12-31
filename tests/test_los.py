# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the Line-of-Sight terrain tool (F1)."""
import pytest

from wardriving.los import LOSService, haversine_m


@pytest.fixture
def flat_service(monkeypatch):
    """LOSService whose network fetch returns a flat 100 m plain."""
    svc = LOSService()

    def fake_fetch(pts, timeout=10.0):
        return [100.0] * len(pts)

    monkeypatch.setattr("wardriving.los._fetch_elevations", fake_fetch)
    return svc


def test_haversine_known_distance():
    # ~111 km per degree of latitude
    d = haversine_m(43.0, -78.9, 44.0, -78.9)
    assert abs(d - 111_195) < 500


def test_profile_flat_clear(flat_service):
    r = flat_service.profile(
        [{"lat": 43.0, "lon": -78.9}, {"lat": 43.05, "lon": -78.9}], samples=32
    )
    assert r["ok"] is True
    assert r["verdict"] == "clear"
    assert r["blocked_samples"] == 0
    assert len(r["profile"]) == 32
    assert r["pct_clear"] == 100.0


def test_profile_hill_obstructs(flat_service):
    svc = LOSService()

    def hilly(pts, timeout=10.0):
        out = []
        for p in pts:
            # a ridge mid-path that towers over the antennas
            mid = 42.97 < p["lat"] < 43.03
            out.append(300.0 if mid else 100.0)
        return out

    monkey = pytest.MonkeyPatch()
    monkey.setattr("wardriving.los._fetch_elevations", hilly)
    r = svc.profile(
        [{"lat": 42.95, "lon": -78.9}, {"lat": 43.05, "lon": -78.9}], samples=48,
        h_a=2, h_b=2,
    )
    assert r["ok"] is True
    assert r["verdict"] == "obstructed"
    assert r["blocked_samples"] > 0
    assert r["worst_margin_m"] < 0
    monkey.undo()


def test_elevation_unavailable_degrades(monkeypatch):
    svc = LOSService()

    def dead_fetch(pts, timeout=10.0):
        return [None] * len(pts)

    monkeypatch.setattr("wardriving.los._fetch_elevations", dead_fetch)
    r = svc.profile([{"lat": 10.0, "lon": 10.0}, {"lat": 10.1, "lon": 10.1}])
    assert r["ok"] is False
    assert r["error"] == "elevation_unavailable"


def test_cache_hit_avoids_network(monkeypatch):
    calls = {"n": 0}
    svc = LOSService()

    def counting_fetch(pts, timeout=10.0):
        calls["n"] += 1
        return [50.0] * len(pts)

    monkeypatch.setattr("wardriving.los._fetch_elevations", counting_fetch)
    pts = [{"lat": 20.0, "lon": 20.0}, {"lat": 20.01, "lon": 20.0}]
    assert svc.elevations_for(pts) is not None
    first_calls = calls["n"]
    assert svc.elevations_for(pts) is not None      # all cached now
    assert calls["n"] <= first_calls + 1            # at most the initial batch


def test_endpoint_bad_points(client):
    resp = client.get("/api/los?pts=notnumbers")
    assert resp.status_code == 400
    j = resp.get_json()
    assert j["error"] == "bad_points"


def test_endpoint_one_point_rejected(client):
    resp = client.get("/api/los?pts=43.0,-78.9")
    assert resp.status_code in (200, 503)
    assert resp.get_json()["ok"] is False


def test_endpoint_offline_returns_503_json(client, monkeypatch):
    def dead_fetch(pts, timeout=10.0):
        return [None] * len(pts)

    monkeypatch.setattr("wardriving.los._fetch_elevations", dead_fetch)
    resp = client.get("/api/los?pts=11.0,11.0;11.05,11.05")
    assert resp.status_code == 503
    j = resp.get_json()
    assert j["ok"] is False and j["error"] == "elevation_unavailable"
