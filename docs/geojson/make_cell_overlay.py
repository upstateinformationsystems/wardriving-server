#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Generate sample coverage GeoJSON matching wardriving-server's 300 m cell grid.

Self-contained on purpose (does NOT import the server) so the sample files can be
handed to a tester / dropped into a phone. The math MIRRORS
wardriving/coverage.py:

    * cell key  : (x, y) = floor(lon*m_lon/CELL), floor(lat*m_lat/CELL)
                  with m_lat = pi*R/180 and m_lon = pi*R/180*cos(GRID_REF_LAT)
    * inverse   : SW corner = (y*CELL)/m_lat, (x*CELL)/m_lon
    * GRID_REF_LAT = 43.0 (fixed, so server key and client render agree)

Cell properties mirror what the client's MapLibre `grid` source consumes
(app.js addGridOverlay): `status`, `n`, `q` (plus cell_x/cell_y for traceability).

Status codes / palette (app.js):
    0 DROP   #bd2130 red    1 BIDIR  #1e7e34 green   2 TX     #fd7e14 orange
    3 DEAD   #6c757d grey   5 RX     #17a2b8 cyan    6 DISC   #6f42c1 purple
    7 TRACE  #20c997 teal
`n` = sample count, `q` = quality 0..3 (heat: fill-opacity in app.js).
"""
from __future__ import annotations

import json
import math
import os

DEFAULT_CELL_SIZE_M = 300.0
EARTH_R = 6371000.0
GRID_REF_LAT = 43.0

HERE = os.path.dirname(os.path.abspath(__file__))

STATUS_NAME = {0: "DROP", 1: "BIDIR", 2: "TX", 3: "DEAD", 5: "RX", 6: "DISC", 7: "TRACE"}
STATUS_COLOR = {
    0: "#bd2130", 1: "#1e7e34", 2: "#fd7e14", 3: "#6c757d",
    5: "#17a2b8", 6: "#6f42c1", 7: "#20c997",
}


def _m_per_deg(ref_lat: float = GRID_REF_LAT) -> tuple[float, float]:
    m_lat = math.pi * EARTH_R / 180.0
    m_lon = math.pi * EARTH_R / 180.0 * math.cos(math.radians(ref_lat))
    return m_lat, m_lon


def cell_to_sw(cx: int, cy: int, cell: float = DEFAULT_CELL_SIZE_M) -> tuple[float, float]:
    """SW-corner (lat, lon) of cell (cx, cy) — inverse of latlon_to_cell."""
    m_lat, m_lon = _m_per_deg()
    return (cy * cell) / m_lat, (cx * cell) / m_lon


def cell_polygon(cx: int, cy: int, cell: float = DEFAULT_CELL_SIZE_M) -> list[list[float]]:
    """Closed GeoJSON ring [[lon,lat], ...] for one 300 m square cell."""
    m_lat, m_lon = _m_per_deg()
    sw_lat, sw_lon = cell_to_sw(cx, cy, cell)
    dlat, dlon = cell / m_lat, cell / m_lon
    sw = [round(sw_lon, 7), round(sw_lat, 7)]
    se = [round(sw_lon + dlon, 7), round(sw_lat, 7)]
    ne = [round(sw_lon + dlon, 7), round(sw_lat + dlat, 7)]
    nw = [round(sw_lon, 7), round(sw_lat + dlat, 7)]
    return [sw, se, ne, nw, sw]  # ring must close (first == last)


def latlon_to_cell(lat: float, lon: float, cell: float = DEFAULT_CELL_SIZE_M) -> tuple[int, int]:
    m_lat, m_lon = _m_per_deg()
    return math.floor(lon * m_lon / cell), math.floor(lat * m_lat / cell)


def feature(cx: int, cy: int, status: int, n: int, q: int) -> dict:
    return {
        "type": "Feature",
        "properties": {
            "cell_x": cx, "cell_y": cy, "cell_size": DEFAULT_CELL_SIZE_M,
            "status": status, "status_name": STATUS_NAME.get(status, "?"),
            "color": STATUS_COLOR.get(status, "#6c757d"),  # hint for a manual style
            "n": n, "q": q,
        },
        "geometry": {"type": "Polygon", "coordinates": [cell_polygon(cx, cy)]},
    }


def build(center_lat: float, center_lon: float, span: int) -> list[dict]:
    """A span x span block of 300 m cells centred on the given point.

    Deterministic, plausible distribution: a green 'confirmed' driving line
    through the middle, cyan/purple heard-traffic halo, red unconfirmed gaps,
    plus a couple of TX (orange) and TRACE (teal) cells.
    """
    cx0, cy0 = latlon_to_cell(center_lat, center_lon)
    mid = span // 2
    feats = []
    for dx in range(-mid, span - mid):
        for dy in range(-mid, span - mid):
            # distance from the diagonal 'route' through the block
            route_d = abs((dx + dy) - 0)  # route along the anti-diagonal
            ring_d = max(abs(dx), abs(dy))
            if route_d == 0:
                status, n, q = 1, 14 + (dx % 5), 3          # BIDIR green: driven line
            elif route_d <= 2:
                status, n, q = 5, 6 + (dy % 4), 2           # RX cyan: heard either side
            elif route_d == 3:
                status, n, q = 6, 3 + (dx % 3), 1           # DISC purple: incidental traffic
            elif route_d == 4:
                status, n, q = 2, 2, 1                      # TX orange: sent, unconfirmed
            elif ring_d == mid:
                status, n, q = 7, 1, 0                      # TRACE teal: block edge
            else:
                status, n, q = 0, 0, 0                      # DROP red: gap
            feats.append(feature(cx0 + dx, cy0 + dy, status, n, q))
    return feats


def collection(feats: list[dict], name: str) -> dict:
    return {
        "type": "FeatureCollection",
        "name": name,
        "properties": {
            "generator": "wardriving-server docs/geojson/make_cell_overlay.py",
            "cell_size_m": DEFAULT_CELL_SIZE_M,
            "grid_ref_lat": GRID_REF_LAT,
            "legend": {str(k): {"name": STATUS_NAME[k], "color": STATUS_COLOR[k]} for k in STATUS_NAME},
        },
        "features": feats,
    }


def write(path: str, obj: dict) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=1, sort_keys=False)
        fh.write("\n")


def main() -> None:
    # Buffalo, NY (matches GRID_REF_LAT region) — small, phone-friendly blocks.
    feats = build(42.8864, -78.8784, span=14)     # ~4.2 km across
    v1 = os.path.join(HERE, "coverage_cells_buffalo.geojson")
    write(v1, collection(feats, "wardriving-coverage-buffalo-v1"))

    # v2 = v1 with an EDIT APPLIED OUTSIDE THE APP, for the reload test:
    #   * two features are rewritten to a visibly different status
    #   * two brand-new cells are appended in the NE corner
    v2_feats = [json.loads(json.dumps(f)) for f in feats]
    for i in (2, 3):
        v2_feats[i] = json.loads(json.dumps(v2_feats[i]))
        v2_feats[i]["properties"].update(status=1, status_name="BIDIR", color="#1e7e34", n=9, q=3)
    last = v2_feats[-1]["properties"]
    for k in (1, 2):
        v2_feats.append(feature(last["cell_x"] + k, last["cell_y"] + k, 1, 7, 3))
    v2 = os.path.join(HERE, "coverage_cells_buffalo_v2_edited.geojson")
    write(v2, collection(v2_feats, "wardriving-coverage-buffalo-v2-edited-outside-app"))

    # sanity: re-derive a cell from its own polygon SW corner (round-trip check)
    f0 = feats[0]["properties"]
    sw_lon, sw_lat = cell_polygon(f0["cell_x"], f0["cell_y"])[0]
    rt = latlon_to_cell(sw_lat + 1e-6, sw_lon + 1e-6)
    assert rt == (f0["cell_x"], f0["cell_y"]), f"cell round-trip failed: {rt} != {(f0['cell_x'], f0['cell_y'])}"

    print(f"v1: {len(feats)} cells -> {v1}")
    print(f"v2: {len(v2_feats)} cells -> {v2}")
    print("round-trip check: OK")


if __name__ == "__main__":
    main()
