# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""GET /grid.geojson — live coverage grid as a GeoJSON FeatureCollection.

The served shape must match docs/geojson/make_cell_overlay.py, which is the
sample the official Meshtastic app imported on-device (docs/geojson/README.md).
"""
import json

from conftest import DOT_CYAN, DOT_GRAY


def _seed(app):
    """Two dots a few hundred metres apart -> 2 distinct 300 m cells.
    DOT-ONLY (Gregory 2026-12-07): the grid is summarized from ward_dots."""
    from wardriving.dots import DotArchive
    DotArchive(app.extensions["wardriving"]["db"]).upsert("c-gj", [
        {"dot_id": "d1", "kind": DOT_GRAY, "ts": 1_000,
         "lat": 43.0000, "lon": -78.9000},
        {"dot_id": "d2", "kind": DOT_CYAN, "ts": 2_000,
         "lat": 42.8864, "lon": -78.8784},
    ])
    app.extensions["wardriving"]["coverage"]._invalidate_replay_cache()
    hc = app.config.get("HOT_CACHE")
    if hc is not None:
        hc.invalidate()


def _color_for(status):
    from wardriving.coverage import FALLBACK_COLOR, STATUS_COLOR
    return STATUS_COLOR.get(status, FALLBACK_COLOR)


def test_cell_polygon_is_closed_ring_and_round_trips():
    """Reusable helper: SW,SE,NE,NW,SW closed ring; SW corner re-derives the key."""
    from wardriving.coverage import DEFAULT_CELL_SIZE_M, cell_polygon, latlon_to_cell
    ring = cell_polygon(1234, 5678)
    assert len(ring) == 5
    assert ring[0] == ring[-1]                      # closed
    sw, se, ne, nw = ring[:4]
    assert sw[0] < se[0] and sw[1] < ne[1]          # SW is the min corner
    assert se[0] == ne[0] and nw[0] == sw[0]        # verticals
    assert se[1] == sw[1] and ne[1] == nw[1]        # horizontals
    # the ring is built from the authoritative inverse projection
    cx, cy = latlon_to_cell(sw[1] + 1e-6, sw[0] + 1e-6, DEFAULT_CELL_SIZE_M)
    assert (cx, cy) == (1234, 5678)


def test_grid_geojson_content_type_and_shape(client, app):
    _seed(app)
    r = client.get("/grid.geojson")
    assert r.status_code == 200
    assert r.content_type == "application/geo+json"      # phone app type-sniffs
    fc = json.loads(r.get_data(as_text=True))
    assert fc["type"] == "FeatureCollection"
    assert fc["name"] == "wardriving-coverage"
    assert "legend" in fc["properties"]
    assert len(fc["features"]) >= 1

    f = fc["features"][0]
    assert f["type"] == "Feature"
    props = f["properties"]
    assert set(props) == {"cell_x", "cell_y", "cell_size", "status",
                          "status_name", "color", "n", "q"}
    assert props["cell_size"] == 300.0
    assert props["color"] == _color_for(props["status"])
    assert isinstance(props["n"], int) and isinstance(props["q"], int)

    ring = f["geometry"]["coordinates"][0]
    assert f["geometry"]["type"] == "Polygon"
    assert len(ring) == 5 and ring[0] == ring[-1]        # closed ring


def test_grid_geojson_geometry_matches_cell(client, app):
    """The polygon SW corner sits in the feature's own cell (no client drift)."""
    from wardriving.coverage import latlon_to_cell
    _seed(app)
    fc = client.get("/grid.geojson").get_json()
    for f in fc["features"]:
        lon, lat = f["geometry"]["coordinates"][0][0]
        assert latlon_to_cell(lat + 1e-6, lon + 1e-6) == (
            f["properties"]["cell_x"], f["properties"]["cell_y"])


def test_grid_geojson_size_and_status_filters(client, app):
    _seed(app)
    r300 = client.get("/grid.geojson?size=300").get_json()
    assert all(f["properties"]["cell_size"] == 300.0 for f in r300["features"])
    # status filter keeps only cells of that status (and matching palette)
    one = r300["features"][0]["properties"]["status"]
    only = client.get(f"/grid.geojson?size=300&status={one}").get_json()
    assert all(f["properties"]["status"] == one for f in only["features"])
    assert all(f["properties"]["color"] == _color_for(one) for f in only["features"])


def test_grid_geojson_bad_size_400(client):
    r = client.get("/grid.geojson?size=250")
    assert r.status_code == 400
    assert r.get_json()["error"] == "bad_size"


def test_grid_geojson_alpha_bakes_8digit_color(client, app):
    """?alpha<1 bakes opacity into `color` as #RRGGBBAA (app honours `color`)."""
    _seed(app)
    fc = client.get("/grid.geojson?alpha=0.5").get_json()
    assert fc["features"]                       # something to colour
    for f in fc["features"]:
        color = f["properties"]["color"]
        assert len(color) == 9                  # '#RRGGBBAA'
        assert color.startswith("#")
        assert color.endswith("80")             # round(0.5 * 255) == 0x80
        assert color[:7] == _color_for(f["properties"]["status"])


def test_grid_geojson_default_color_stays_6digit(client, app):
    """Default (and alpha=1.0) must not regress — plain 6-digit #RRGGBB."""
    _seed(app)
    for url in ("/grid.geojson", "/grid.geojson?alpha=1.0"):
        for f in client.get(url).get_json()["features"]:
            assert len(f["properties"]["color"]) == 7
            assert f["properties"]["color"] == _color_for(f["properties"]["status"])


def test_grid_geojson_alpha_out_of_range_clamps(client, app):
    """alpha clamps into [0,1]: >1 -> 6-digit, <0 -> '#RRGGBB00'."""
    _seed(app)
    hi = client.get("/grid.geojson?alpha=2.5").get_json()["features"]
    assert all(len(f["properties"]["color"]) == 7 for f in hi)
    lo = client.get("/grid.geojson?alpha=-1").get_json()["features"]
    assert lo
    assert all(f["properties"]["color"].endswith("00")
               and len(f["properties"]["color"]) == 9 for f in lo)


def test_grid_geojson_bad_alpha_400(client):
    r = client.get("/grid.geojson?alpha=abc")
    assert r.status_code == 400
    assert r.get_json()["error"] == "bad_alpha"


def test_grid_geojson_min_samples_filters(client, app):
    """?min_samples= keeps only cells at/above the sample floor (shared logic)."""
    _seed(app)
    baseline = client.get("/grid.geojson").get_json()["features"]
    ge1 = client.get("/grid.geojson?min_samples=1").get_json()["features"]
    assert len(ge1) == len(baseline)            # all seeded cells have n>=1
    none = client.get("/grid.geojson?min_samples=2").get_json()["features"]
    assert none == []                           # n==1 everywhere -> filtered out
    # same result as /api/grid's own min_samples handling (shared helper)
    assert client.get("/api/grid?min_samples=2").get_json() == []


def test_grid_geojson_alpha_and_min_samples_combined(client, app):
    """Baking + filtering compose: bad min_samples error, alpha still applied."""
    _seed(app)
    fc = client.get("/grid.geojson?alpha=0.5&min_samples=1").get_json()
    assert fc["features"]
    assert all(len(f["properties"]["color"]) == 9 for f in fc["features"])


def test_grid_geojson_fill_opacity_property(client, app):
    """?fill_opacity adds the simplestyle `fill-opacity` the Android app reads."""
    _seed(app)
    fc = client.get("/grid.geojson?fill_opacity=0.8").get_json()
    assert fc["features"]
    for f in fc["features"]:
        props = f["properties"]
        assert props["fill-opacity"] == 0.8
        assert len(props["color"]) == 7          # colour itself unchanged
        assert set(props) == {"cell_x", "cell_y", "cell_size", "status",
                              "status_name", "color", "n", "q", "fill-opacity"}


def test_grid_geojson_fill_opacity_absent_by_default(client, app):
    """Default output is unchanged — no fill-opacity key, so nothing regresses."""
    _seed(app)
    for f in client.get("/grid.geojson").get_json()["features"]:
        assert "fill-opacity" not in f["properties"]


def test_grid_geojson_fill_opacity_clamps(client, app):
    """fill_opacity clamps into [0,1]."""
    _seed(app)
    hi = client.get("/grid.geojson?fill_opacity=2.5").get_json()["features"]
    assert hi and all(f["properties"]["fill-opacity"] == 1.0 for f in hi)
    lo = client.get("/grid.geojson?fill_opacity=-1").get_json()["features"]
    assert lo and all(f["properties"]["fill-opacity"] == 0.0 for f in lo)


def test_grid_geojson_bad_fill_opacity_400(client):
    r = client.get("/grid.geojson?fill_opacity=abc")
    assert r.status_code == 400
    assert r.get_json()["error"] == "bad_fill_opacity"


def test_map_layer_serves_live_geojson(client, app):
    """/map/<name>.geojson is the public phone layer: live, named, no-store."""
    _seed(app)
    r = client.get("/map/grid.geojson")
    assert r.status_code == 200
    assert r.content_type == "application/geo+json"
    assert r.headers.get("Cache-Control") == "no-store"     # phone re-fetches
    fc = r.get_json()
    assert fc["type"] == "FeatureCollection"
    assert fc["name"] == "grid"                            # name = file stem
    assert fc["features"]
    # same shape/params as /grid.geojson (shared builder)
    assert set(fc["features"][0]["properties"]) == {
        "cell_x", "cell_y", "cell_size", "status", "status_name", "color", "n", "q"}


def test_map_layer_accepts_params(client, app):
    """'legible' variant + honest errors reuse the shared builder."""
    _seed(app)
    fc = client.get("/map/grid.geojson?fill_opacity=0.9").get_json()
    assert all(f["properties"]["fill-opacity"] == 0.9 for f in fc["features"])
    assert client.get("/map/grid.geojson?alpha=abc").status_code == 400
    assert client.get("/map/grid.geojson?size=250").status_code == 400


def test_map_layer_rejects_non_geojson(client):
    r = client.get("/map/grid.txt")
    assert r.status_code == 404
    assert r.get_json()["error"] == "not_geojson"
