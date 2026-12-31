# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Terrain-aware coverage projection (kanban t_23c75ab0, Site-Planner-lite).

Three layers, mirroring the feature (house pattern, cf. tests/test_linkbudget.py):
  1. Pure math in wardriving/projection.py — destination-point pins are
     CLOSED-FORM expected values computed IN-TEST (1 deg = pi*R/180 m), the
     wall cases hand-compute the first-Fresnel clearance from lambda =
     c/(f*1e6) and pin the CONTIGUOUS-reach rule (a blocked sample ends the
     radial even when terrain would open up past it) and the Feature C
     semantics (margin reported SEPARATELY from the terrain verdict: a
     terrain-clear radial can still be budget-short; "marginal" counts as
     reachable). The verdict thresholds are REUSED from linkbudget.py, not
     re-decided — pinned by function identity.
  2. The /api/projection endpoint with the elevation fetcher monkeypatched
     (house pattern, cf. tests/test_linkbudget.py::flat_fetch) — NEVER the
     Open-Elevation network (verified unreachable from this box, 2026-12-25):
     shape/predicted flag, bad_site 400s, 503 degrade mirroring /api/los,
     budget flow-through, and ADDITIVE-only back-compat (/api/los + /api/grid
     unchanged with the same mocked fetcher).
  3. The client layer (app.js / index.html) — projRingToFeature & projInfoText
     extracted into node (house pattern; both PURE — they read no module-level
     vars — so no harness preamble is needed) pinned against the same
     hand-computed values as layer 1, plus wiring greps for the dashed
     cyan layer UNDER the dots, the persisted toggle, the PREDICTED labelling,
     the legend entry, and the version bump.
"""
import json
import math
import pathlib
import re
import shutil
import subprocess

import pytest

from wardriving import linkbudget, projection
from wardriving.los import haversine_m

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLIENT = ROOT / "wardriving" / "static" / "client"
APP_JS = (CLIENT / "app.js").read_text(encoding="utf-8")
HTML = (CLIENT / "index.html").read_text(encoding="utf-8")
VERSION_JS = (CLIENT / "version.js").read_text(encoding="utf-8")
NODE = shutil.which("node")

R = 6371000.0  # same convention as los._EARTH_R / projection._EARTH_R
DEG_M = math.pi * R / 180.0  # metres per degree of latitude, closed form
LAM = 299792458.0 / (915.0 * 1e6)  # wavelength at the default 915 MHz


def _expected_fspl(d_km, f_mhz):
    """Closed-form FSPL computed IN-TEST (the pin is the formula, not a copy)."""
    return 20.0 * math.log10(d_km) + 20.0 * math.log10(f_mhz) + 32.45


def _default_margin(d_m):
    """Margin at d_m with the module's documented default budget (20/+3/-0.5/
    +3/-0.5 dBm, sens -118, 915 MHz) — closed form in-test."""
    fspl = _expected_fspl(d_m / 1000.0, 915.0)
    rx = 20.0 + 3.0 - 0.5 + 3.0 - 0.5 - fspl
    return rx - (-118.0)


def _flat(pts):
    """House mock pattern (cf. tests/test_linkbudget.py::flat_fetch): flat
    100 m plain. NEVER touches Open-Elevation."""
    return [100.0] * len(pts)


def _wall_at_1000m(pts, wall_above_los):
    """100 m plain with a wall band centred on the 1000 m due-north sample
    (lat 43 + 1000/DEG_M, +-1 m). Wall ground = 102 (the LOS line for 2 m
    antennas on 100 m ground) + wall_above_los."""
    wall_lat = 43.0 + 1000.0 / DEG_M
    out = []
    for p in pts:
        if abs(p["lat"] - wall_lat) <= 1.0 / DEG_M:
            out.append(102.0 + wall_above_los)
        else:
            out.append(100.0)
    return out


# ------------------------------------------------------- 1 · pure math

def test_destination_point_closed_form_pins():
    # 1 degree NORTH from (43, -78): exactly +1 degree of latitude.
    la, lo = projection.destination_point(43.0, -78.0, 0.0, DEG_M)
    assert abs(la - 44.0) < 1e-9 and abs(lo - (-78.0)) < 1e-9
    # 1 degree EAST along the equator: exactly +1 degree of longitude.
    la, lo = projection.destination_point(0.0, 0.0, 90.0, DEG_M)
    assert abs(la) < 1e-9 and abs(lo - 1.0) < 1e-9
    # Zero distance is the identity at any bearing.
    assert projection.destination_point(43.0, -78.0, 271.0, 0.0) == (43.0, -78.0)
    # Round-trip through the house haversine: every bearing/distance lands
    # where it started (1 cm tolerance over <= 25 km).
    for brg in (0.0, 37.0, 90.0, 180.0, 271.0):
        for d in (1.0, 999.0, 25000.0):
            la2, lo2 = projection.destination_point(43.0, -78.0, brg, d)
            assert abs(haversine_m(43.0, -78.0, la2, lo2) - d) < 0.01


def test_radial_bearings_even_spacing():
    assert projection.radial_bearings(4) == [0.0, 90.0, 180.0, 270.0]
    b = projection.radial_bearings(36)
    assert len(b) == 36 and b[0] == 0.0 and b[-1] == 350.0
    assert all(abs(b[i + 1] - b[i] - 10.0) < 1e-12 for i in range(35))


def test_reuses_linkbudget_functions_not_copies():
    # REUSE, don't reinvent (task constraint): the projection module must use
    # the exact Feature C functions — identity, not shadow copies.
    assert projection.verdict_from_clearance is linkbudget.verdict_from_clearance
    assert projection.clearance_fraction is linkbudget.clearance_fraction
    assert projection.first_fresnel_radius_m is linkbudget.first_fresnel_radius_m
    assert projection.fspl_db is linkbudget.fspl_db
    assert projection.rx_power_dbm is linkbudget.rx_power_dbm
    assert projection.margin_db is linkbudget.margin_db
    assert projection.wavelength_m is linkbudget.wavelength_m


def test_flat_terrain_full_reach_hand_pinned():
    out = projection.project_envelope({"lat": 43.0, "lon": -78.0}, _flat,
                                      radials=8, samples_per_radial=6,
                                      max_range_m=3000.0)
    assert out["ok"] is True and out["predicted"] is True
    assert out["site"] == {"lat": 43.0, "lon": -78.0}
    for r in out["radials"]:
        assert r["reachable"] is True
        assert r["reach_m"] == pytest.approx(3000.0)
        assert r["stop_reason"] == "range_end" and r["stop_verdict"] is None
        assert r["reach_clearance"] == pytest.approx(1.0)  # capped, plain below
        # margin at the reach point, hand-computed closed form (Feature C
        # formula) rounded the way the response rounds it
        assert abs(r["reach_margin_db"] - _default_margin(3000.0)) < 0.051
    # ring closed GeoJSON: first vertex == last, radials+1 points
    ring = out["ring"]
    assert len(ring) == 9 and ring[0] == ring[-1]
    s = out["stats"]
    assert s["max_reach_m"] == 3000.0 and s["mean_reach_m"] == 3000.0
    assert s["reachable_radials"] == 8 and s["total_radials"] == 8
    assert s["elevation_samples"] == 8 * 6 + 1  # shared site point counted once


def test_marginal_clearance_counts_as_reachable():
    # Wall at 1000 m whose top sits exactly half a first-Fresnel radius above
    # the LOS line -> clearance 0.5 -> "marginal" -> STILL reachable (the
    # Feature C verdict thresholds, reused not re-decided).
    r1 = math.sqrt(LAM * 1000.0 * 1000.0 / 2000.0)  # chord 102 -> 102, wall mid
    out = projection.project_envelope(
        {"lat": 43.0, "lon": -78.0},
        lambda pts: _wall_at_1000m(pts, 0.5 * r1),
        radials=4, samples_per_radial=10, max_range_m=2000.0)
    north = out["radials"][0]  # bearing 0
    assert north["bearing_deg"] == 0.0
    assert north["reachable"] is True
    assert north["reach_m"] == pytest.approx(2000.0)  # past the wall
    assert north["stop_reason"] == "range_end"
    assert abs(north["reach_clearance"] - 0.5) < 1e-3
    # the shadowed radials are unaffected
    for r in out["radials"][1:]:
        assert r["reach_m"] == pytest.approx(2000.0)


def test_obstructed_wall_stops_radial_contiguously():
    # Wall 10 m above the LOS line at 1000 m. The chord to 1200 m is blocked
    # (r1 = 7.39 m < 10 m obstruction), but the chord to 5000 m would NOT be
    # (r1 = 16.19 m -> clearance 0.38, marginal). The CONTIGUOUS-reach rule
    # ends the north radial at the wall even though terrain opens up past it.
    r1_1200 = math.sqrt(LAM * 1000.0 * 200.0 / 1200.0)
    r1_5000 = math.sqrt(LAM * 1000.0 * 4000.0 / 5000.0)
    assert 10.0 / r1_1200 > 1.0          # 1200 m chord: obstructed
    assert 0.0 <= 1.0 - 10.0 / r1_5000 < 0.6  # 5000 m chord: would be marginal
    out = projection.project_envelope(
        {"lat": 43.0, "lon": -78.0},
        lambda pts: _wall_at_1000m(pts, 10.0),
        radials=4, samples_per_radial=25, max_range_m=5000.0)
    north = out["radials"][0]
    assert north["reachable"] is True       # the wall candidate itself (stand ON it)
    assert north["reach_m"] == pytest.approx(1000.0)
    assert north["stop_reason"] == "terrain"
    assert north["stop_verdict"] == "obstructed"
    for r in out["radials"][1:]:
        assert r["reach_m"] == pytest.approx(5000.0)  # unshadowed radials unaffected


def test_budget_short_reported_separately_from_terrain():
    # Feature C semantics carried into the projection: terrain CLEAR but
    # margin < 0 -> stop_reason "budget". With sens -60 dBm on flat ground
    # and a 400 m step: sample 1 margin +1.3 dB (reachable), sample 2 -4.7 dB
    # (stop) — both hand-computed closed form in-test.
    m1 = (25.0 - _expected_fspl(0.4, 915.0)) - (-60.0)
    m2 = (25.0 - _expected_fspl(0.8, 915.0)) - (-60.0)
    assert m1 > 0.0 and m2 < 0.0
    out = projection.project_envelope(
        {"lat": 43.0, "lon": -78.0}, _flat, radials=4, samples_per_radial=5,
        max_range_m=2000.0, budget={"rx_sens": -60.0})
    for r in out["radials"]:
        assert r["reach_m"] == pytest.approx(400.0)
        assert r["stop_reason"] == "budget"
        assert r["stop_verdict"] == "clear"  # terrain fine, radio short
        assert abs(r["reach_margin_db"] - m1) < 0.051


def test_budget_short_everywhere_yields_empty_ring():
    # sens -40 dBm: even the FIRST sample is short -> nothing predicted ->
    # ring [] (client draws no polygon), mean reach 0 over ALL radials.
    out = projection.project_envelope(
        {"lat": 43.0, "lon": -78.0}, _flat, radials=4, samples_per_radial=5,
        max_range_m=2000.0, budget={"rx_sens": -40.0})
    assert out["ring"] == []
    assert out["stats"]["reachable_radials"] == 0
    assert out["stats"]["mean_reach_m"] == 0.0
    for r in out["radials"]:
        assert r["reachable"] is False and r["reach_m"] == 0.0
        assert r["stop_reason"] == "budget" and r["stop_verdict"] == "clear"


def test_elevation_unavailable_degrades_like_los():
    out = projection.project_envelope({"lat": 43.0, "lon": -78.0},
                                      lambda pts: None)
    assert out["ok"] is False
    assert out["error"] == "elevation_unavailable"


def test_partial_none_elevations_fall_back():
    # los.elevations_for can return per-point None (partial API failure):
    # the projection must fall back (site -> first known, samples -> min of
    # the chord ends) instead of crashing or dropping the radial.
    def partially_none(pts):
        elevs = _flat(pts)
        for i in (1, 5, 9):
            if i < len(elevs):
                elevs[i] = None
        return elevs
    out = projection.project_envelope({"lat": 43.0, "lon": -78.0},
                                      partially_none, radials=4,
                                      samples_per_radial=6, max_range_m=2000.0)
    assert out["ok"] is True
    for r in out["radials"]:
        assert r["reachable"] is True and r["reach_m"] == pytest.approx(2000.0)


def test_param_clamping_and_nan_guards():
    out = projection.project_envelope({"lat": 43.0, "lon": -78.0}, _flat,
                                      radials=999, samples_per_radial=1,
                                      max_range_m=1e9)
    p = out["params"]
    assert p["radials"] == 72 and p["samples_per_radial"] == 4
    assert p["max_range_m"] == 50000.0
    assert out["stats"]["elevation_samples"] == 72 * 4 + 1  # bounded sample budget
    # NaN (an empty client form field serializes as "NaN") must fall back to
    # the documented default, never clamp to a range edge.
    out2 = projection.project_envelope({"lat": 43.0, "lon": -78.0}, _flat,
                                       radials=4, samples_per_radial=4,
                                       max_range_m=1000.0,
                                       budget={"tx_dbm": float("nan"),
                                               "rx_sens": float("nan")})
    assert out2["params"]["tx_dbm"] == 20.0
    assert out2["params"]["rx_sens"] == -118.0


# ------------------------------------------------------- 2 · /api/projection

@pytest.fixture
def flat_fetch(monkeypatch):
    """House pattern (cf. tests/test_linkbudget.py::flat_fetch): NEVER touch
    Open-Elevation (verified unreachable from this box, 2026-12-25)."""
    monkeypatch.setattr("wardriving.los._fetch_elevations",
                        lambda pts, timeout=10.0: [100.0] * len(pts))


def test_endpoint_projection_shape(client, flat_fetch):
    r = client.get("/api/projection?lat=43.0&lon=-78.9&radials=8"
                   "&samples_per_radial=6&max_range_m=3000")
    assert r.status_code == 200
    j = r.get_json()
    assert j["ok"] is True and j["predicted"] is True
    assert j["site"] == {"lat": 43.0, "lon": -78.9}
    assert j["params"]["radials"] == 8
    assert len(j["radials"]) == 8
    ring = j["ring"]
    assert len(ring) == 9 and ring[0] == ring[-1]
    for k in ("max_reach_m", "mean_reach_m", "reachable_radials",
              "total_radials", "elevation_samples"):
        assert k in j["stats"], k
    assert j["stats"]["elevation_samples"] == 8 * 6 + 1
    for rd in j["radials"]:
        for k in ("bearing_deg", "reach_m", "reachable", "reach_margin_db",
                  "reach_clearance", "stop_verdict", "stop_reason"):
            assert k in rd, k


def test_endpoint_bad_site_400(client, flat_fetch):
    for q in ("", "?lon=-78.9", "?lat=43.0", "?lat=abc&lon=-78.9",
              "?lat=999&lon=-78.9", "?lat=43.0&lon=181"):
        r = client.get("/api/projection" + q)
        assert r.status_code == 400, q
        assert r.get_json()["error"] == "bad_site", q


def test_endpoint_elevation_unavailable_503(client, monkeypatch):
    monkeypatch.setattr("wardriving.los._fetch_elevations",
                        lambda pts, timeout=10.0: [None] * len(pts))
    r = client.get("/api/projection?lat=43.0&lon=-78.9&radials=4"
                   "&samples_per_radial=4&max_range_m=1000")
    assert r.status_code == 503  # mirrors the /api/los degrade posture
    j = r.get_json()
    assert j["ok"] is False and j["error"] == "elevation_unavailable"


def test_endpoint_wall_blocks_north_radial_only(client, monkeypatch):
    monkeypatch.setattr("wardriving.los._fetch_elevations",
                        lambda pts, timeout=10.0: _wall_at_1000m(pts, 10.0))
    j = client.get("/api/projection?lat=43.0&lon=-78.0&radials=4"
                   "&samples_per_radial=25&max_range_m=5000").get_json()
    by_bearing = {r["bearing_deg"]: r for r in j["radials"]}
    assert by_bearing[0.0]["reach_m"] == pytest.approx(1000.0)
    assert by_bearing[0.0]["stop_reason"] == "terrain"
    for b in (90.0, 180.0, 270.0):
        assert by_bearing[b]["reach_m"] == pytest.approx(5000.0)


def test_endpoint_budget_params_flow_through(client, flat_fetch):
    j = client.get("/api/projection?lat=43.0&lon=-78.0&radials=4"
                   "&samples_per_radial=5&max_range_m=2000&rx_sens=-60").get_json()
    for r in j["radials"]:
        assert r["reach_m"] == pytest.approx(400.0)
        assert r["stop_reason"] == "budget"
    # the echoed params carry what the client sent
    assert j["params"]["rx_sens"] == -60.0


def test_endpoint_additive_only_back_compat(client, flat_fetch):
    # ADDITIVE-ONLY guarantee (task constraint): the existing reads keep
    # answering with the same mocked fetcher, shapes unchanged.
    r = client.get("/api/los?pts=43.0,-78.9;43.05,-78.9&samples=8")
    assert r.status_code == 200
    j = r.get_json()
    assert j["ok"] is True and j["verdict"] == "clear"
    assert len(j["profile"]) == 8
    g = client.get("/api/grid")
    assert g.status_code == 200
    assert "cells" in g.get_json() or isinstance(g.get_json(), (list, dict))


# ---------------------------------------------------------- 3 · client layer

def _extract_fn(src: str, name: str) -> str:
    """Brace-match a top-level `function <name>(...) {...}` out of app.js
    (house pattern, cf. tests/test_gaps.py)."""
    i = src.index(f"function {name}")
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        c = src[k]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError(f"unbalanced braces in function {name}")


def _run_node(script: str):
    assert NODE, "node not on PATH (client JS harness tests need it)"
    p = subprocess.run([NODE, "--input-type=module", "-e", script],
                       capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, f"node failed: {p.stderr[-800:]}"
    return json.loads(p.stdout)


@pytest.mark.skipif(NODE is None, reason="node not available")
def test_client_proj_ring_to_feature():
    out = _run_node(_extract_fn(APP_JS, "projRingToFeature") + """
const ring = [[-78.9, 43.0], [-78.8, 43.0], [-78.8, 43.1], [-78.9, 43.0]];
const f = projRingToFeature(ring);
console.log(JSON.stringify({
  type: f.type,
  geom: f.geometry.type,
  coords: f.geometry.coordinates[0],
  predicted: f.properties.predicted,
  kind: f.properties.kind,
  short: projRingToFeature(ring.slice(0, 3)),
  bad: projRingToFeature("nope"),
}));
""")
    assert out["type"] == "Feature" and out["geom"] == "Polygon"
    assert out["coords"][0] == [-78.9, 43.0] and out["coords"][-1] == out["coords"][0]
    assert out["predicted"] is True and out["kind"] == "projection"
    assert out["short"] is None and out["bad"] is None  # <4 verts / junk -> draw nothing


@pytest.mark.skipif(NODE is None, reason="node not available")
def test_client_proj_info_text_labels_predicted():
    out = _run_node(_extract_fn(APP_JS, "projInfoText") + """
const good = projInfoText({ok: true, stats: {max_reach_m: 4212.0,
  mean_reach_m: 3100.0, reachable_radials: 31, total_radials: 36}});
const bad = projInfoText({ok: false});
const none = projInfoText(null);
console.log(JSON.stringify([good, bad, none]));
""")
    good, bad, none = out
    # PREDICTION-ONLY labelling is mandatory in UI copy (task constraint)
    assert "PREDICTED" in good and "not observed" in good
    assert "4.2 km" in good and "3.1 km" in good and "31/36" in good
    assert "stay truth" in good
    assert "unavailable" in bad and "unavailable" in none


def test_client_projection_layer_wiring():
    # the ring layer exists, is DASHED + distinct cyan (house style: visually
    # distinct from observed cells), and sits UNDER the dots (user stacking
    # rule, cf. gaps-line)
    assert 'id: "projection-line"' in APP_JS
    seg = APP_JS[APP_JS.index('id: "projection-line"'):][:700]
    assert '"line-dasharray"' in seg
    assert "#06b6d4" in seg
    assert "client-positions-fill" in seg
    assert 'id: "projection-fill"' in APP_JS
    # persisted toggle, honoured at layer creation (house pattern)
    assert 'localStorage.getItem("wardriving-projection")' in APP_JS
    assert 'localStorage.setItem("wardriving-projection"' in APP_JS
    assert 'getElementById("projBtn")' in APP_JS
    # refreshed on toggle AND on style load (cf. refreshGaps)
    style_seg = APP_JS[APP_JS.index('map.on("style.load"'):][:600]
    assert "refreshProjection();" in style_seg
    assert "refreshProjection()" in APP_JS[APP_JS.index("function setProjection"):]
    # the fetch rides the LOS budget form (same radio, from here) and the
    # PREDICTION-ONLY endpoint — no observed-coverage write path
    assert 'apiUrl("/projection?"' in APP_JS
    assert "losReadBudget()" in APP_JS[APP_JS.index("async function refreshProjection"):]


def test_client_html_controls_and_legend():
    assert 'id="projBtn"' in HTML and 'id="projInfo"' in HTML
    assert "Predicted reach" in HTML
    # clearly labelled predicted/inferred in the control copy (task constraint)
    assert "PREDICTED" in HTML and "never observed" in HTML
    # legend entry: distinct from the dead-zone rose dashed swatch
    assert "predicted reach" in HTML
    assert "NOT observed" in HTML
    assert "#06b6d4" in HTML


def test_client_version_bumped_for_projection():
    m = re.search(r'CLIENT_VERSION\s*=\s*"(\d+)"', VERSION_JS)
    assert m, "CLIENT_VERSION not found in version.js"
    assert int(m.group(1)) >= 181  # bumped from 180 for this client change