# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for region boundaries (F7)."""

KEY = {"X-API-Key": "test-secret-key"}
POLY = {"type": "Polygon", "coordinates": [[[-78.95, 42.98], [-78.85, 42.98],
                                            [-78.85, 43.02], [-78.95, 43.02],
                                            [-78.95, 42.98]]]}


def test_boundary_roundtrip(client, app):
    db = app.extensions["wardriving"]["db"]
    region = db.create_region("Test Region")
    rid = region["id"]
    # 401 without key
    assert client.put(f"/api/regions/{rid}/boundary", json=POLY).status_code == 401
    # set
    r = client.put(f"/api/regions/{rid}/boundary", json=POLY, headers=KEY)
    assert r.status_code == 200 and r.get_json()["ok"] is True
    # get (open read)
    g = client.get(f"/api/regions/{rid}/boundary")
    assert g.status_code == 200
    assert g.get_json()["type"] == "Polygon"
    # regions list flags it
    regions = client.get("/api/regions").get_json()
    mine = next(x for x in regions if x["id"] == rid)
    assert mine["has_boundary"] is True and "boundary_json" not in mine
    # delete
    d = client.delete(f"/api/regions/{rid}/boundary", headers=KEY)
    assert d.status_code == 200
    assert client.get(f"/api/regions/{rid}/boundary").status_code == 404


def test_bad_geojson_400(client, app):
    db = app.extensions["wardriving"]["db"]
    rid = db.create_region("Bad Geo")["id"]
    r = client.put(f"/api/regions/{rid}/boundary",
                   json={"foo": "bar"}, headers=KEY)
    assert r.status_code == 400 and r.get_json()["error"] == "bad_geojson"


def test_unknown_region_404(client):
    r = client.put("/api/regions/9999/boundary", json=POLY, headers=KEY)
    assert r.status_code == 404


def test_admin_radius_miles_us_units(client, app):
    """t_2fa51dc3: admin may set a region radius in MILES (US default);
    storage stays km, conversion at the edge (1 mi = 1.609344 km)."""
    db = app.extensions["wardriving"]["db"]
    rid = db.create_region("Miles Region", bbox={
        "min_lat": 42.8, "max_lat": 43.0, "min_lon": -79.0, "max_lon": -78.7})["id"]
    # set 37 mi -> stored ~59.55 km
    r = client.put(f"/api/admin/regions/{rid}",
                   json={"code": "MIL", "radius_miles": 37}, headers=KEY)
    assert r.status_code == 200 and r.get_json()["ok"] is True
    region = db.get_region(rid)
    assert region["radius_km"] is not None
    assert abs(region["radius_km"] - 37 * 1.609344) < 0.01, region["radius_km"]
    # a boundary GeoJSON was built (circle) from the miles radius
    assert region["boundary_json"] is not None
    # radius_km path still works (back-compat)
    r2 = client.put(f"/api/admin/regions/{rid}",
                    json={"radius_km": 60}, headers=KEY)
    assert r2.status_code == 200
    assert abs(db.get_region(rid)["radius_km"] - 60) < 0.01
    # radius_miles wins when both present (explicit unit choice)
    r3 = client.put(f"/api/admin/regions/{rid}",
                    json={"radius_km": 60, "radius_miles": 10}, headers=KEY)
    assert r3.status_code == 200
    assert abs(db.get_region(rid)["radius_km"] - 10 * 1.609344) < 0.01
