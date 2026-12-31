# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Regression: the client's latlonToCell projection must match the server's
coverage.latlon_to_cell (same GRID_REF_LAT=43, same metres/degree), so every
session breadcrumb is coloured by the exact grid square it sits in. We drive the
PURE latlonToCell from app.js in Node and compare to the Python implementation
over a sweep of points/cell sizes.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "app.js"
NODE = shutil.which("node")

# Independent JS projection (NOT the code under test) — mirrors coverage.py
# exactly so a projection bug in app.js can't hide behind a mirrored bug here.
_J = """
const EARTH_R = 6371000;
function refLatlonToCell(lat, lon, size) {
  const mPerDegLat = (Math.PI * EARTH_R) / 180;
  const mPerDegLon = (Math.PI * EARTH_R) / 180 * Math.cos((43 * Math.PI) / 180);
  return [Math.floor(lon * mPerDegLon / size), Math.floor(lat * mPerDegLat / size)];
}
"""


def _app_js_projection_fn(name):
    """Extract a pure top-level function definition from app.js as text."""
    src = APP_JS.read_text(encoding="utf-8")
    start = src.index(f"function {name}")
    # stop at the next "\n}" that ends this function (functions here close with
    # "}\n" at column 0 — newline then a non-space char)
    i = start
    depth = 0
    while True:
        c = src[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
        i += 1


def _render_exec(code):
    p = subprocess.run([NODE, "--input-type=module", "-e", code],
                       capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise AssertionError(f"node failed: {p.stderr[-500:]}")
    return p.stdout


def _run_app_latlon_points(cases):
    """Run app.js latlonToCell over a set of [lat, lon, size] cases in Node."""
    cases_json = json.dumps(cases)
    fn = _app_js_projection_fn("latlonToCell")
    code = f"""
const EARTH_R = 6371000;
{fn}
const cases = {cases_json};
const out = cases.map(([lat, lon, size]) => latlonToCell(lat, lon, size, 43));
console.log(JSON.stringify(out));
"""
    return json.loads(_render_exec(code))


def _server_latlon_to_cell(lat, lon, size):
    from wardriving import coverage
    return coverage.latlon_to_cell(lat, lon, size)


@pytest.fixture(scope="module", autouse=True)
def _node_or_skip():
    if NODE is None:
        pytest.skip("node not available; skipping projection regression", allow_module_level=True)


def test_latlon_to_cell_matches_server_buffalo():
    cases = [
        # Buffalo downtown + surrounding area, 300m + 100m cells
        (42.886, -78.878, 300.0),
        (42.886, -78.878, 100.0),
        (42.9, -78.9, 300.0),
        (42.87, -78.86, 300.0),
        (42.95, -78.75, 300.0),
        (42.99, -78.92, 100.0),
        (0.0, 0.0, 300.0),
        (43.0, 0.0, 300.0),
        (-42.5, 78.25, 300.0),
    ]
    got = _run_app_latlon_points(cases)
    for (lat, lon, size), (gx, gy) in zip(cases, got, strict=False):
        sx, sy = _server_latlon_to_cell(lat, lon, size)
        assert (gx, gy) == (sx, sy), f"mismatch for ({lat},{lon}) sz={size}: client {gx,gy} vs server {sx,sy}"


def test_latlon_cell_roundtrips_to_sw():
    """SW-corner back-projection of a cell key falls inside its own cell both
    sides (client cellToLonLat mirrors server _cell_to_latlon)."""
    cases = [(300.0, 42.886, -78.878), (100.0, 42.9, -78.9)]
    for size, lat, lon in cases:
        cx, cy = _server_latlon_to_cell(lat, lon, size)
        # client back-projection
        src = APP_JS.read_text(encoding="utf-8")
        fn = src[src.index("function cellToLonLat"):src.index("// Fit the map")]
        code = f"""
const EARTH_R = 6371000;
{fn}
console.log(JSON.stringify(cellToLonLat({cx}, {cy}, {size}, 43)));"""
        out = json.loads(_render_exec(code))
        sw_lon, sw_lat = out
        sx, sy = _server_latlon_to_cell(sw_lat, sw_lon, size)
        assert (sx, sy) == (cx, cy), f"SW of cell {cx,cy} maps back to {sx,sy}"


def test_breadcrumb_color_is_grid_independent():
    """Session dots are the client-side precursor to grid cells: their colour is
    NOT keyed to any grid square / cell size. New dots resolve from the global
    DOT_GRAY (pending) in addClientPosition and never read a grid lookup — the
    old coupling made dots green at 100m / purple at 300m. Per-dot transitions
    (addRxDot/markDotAcked/markDotServerConfirmed/reapPendingDots) recolor each
    dot by its own client-side packet status."""
    src = APP_JS.read_text(encoding="utf-8")
    # New dots start gray from the constant, not a grid lookup.
    assert "DOT_GRAY" in src
    assert "color: DOT_GRAY" in src
    # The grid→dot colour coupling is gone entirely (no cellKey/gridColorByCell
    # in the client build).
    assert "gridColorByCell" not in src
    assert "function cellKey" not in src
    # Independent per-dot status machine drives recolors (no cell-wide recolor).
    assert "function latlonToCell" in src
    assert "function addRxDot" in src
    assert "function markDotAcked" in src
    assert "function markDotServerConfirmed" in src
    assert "function reapPendingDots" in src
    # The old all-in-the-cell recolor path is gone.
    assert "function clientDotStatus" not in src
