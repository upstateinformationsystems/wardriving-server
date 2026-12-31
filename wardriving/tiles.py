# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Coverage raster tiles (F8): pre-rendered transparent PNGs of the grid.

Serves MapLibre/Leaflet-compatible XYZ tiles at /tiles/{z}/{x}/{y}.png so
low-powered devices can drop a single raster layer instead of pulling the
full GeoJSON grid (a "coverage only" lightweight mode).

Web-Mercator projection, 256 px tiles; cells drawn as filled rects in the
same palette the vector map uses. Rendered on demand with an
on-disk cache keyed by (z,x,y, generation) — the generation bumps when any
cell updates so stale tiles are never served.
"""
from __future__ import annotations

import math
import os
import time

TILE_SIZE = 256
PALETTE = {
    1: (30, 126, 52),    # BIDIR green
    5: (23, 162, 184),   # RX cyan
    2: (253, 126, 20),   # TX orange
    3: (108, 117, 125),  # DEAD grey
    6: (111, 66, 193),   # DISC purple
    7: (32, 201, 151),   # TRACE teal
    8: (255, 140, 0),    # OBS_TEAL (bench: orange)
    9: (250, 219, 20),   # OBS_YELLOW
    0: (189, 33, 48),    # DROP red
}


def lon_to_tile_x(lon: float, z: int) -> float:
    return (lon + 180.0) / 360.0 * (2 ** z)


def lat_to_tile_y(lat: float, z: int) -> float:
    r = math.radians(lat)
    return (1.0 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2.0 * (2 ** z)


class TileRenderer:
    def __init__(self, db, coverage, cache_dir: str | None = None,
                 min_zoom: int = 8, max_zoom: int = 14):
        self.db = db
        self.coverage = coverage
        self.cache_dir = cache_dir or os.path.join(
            os.path.expanduser(os.environ.get("WARD_STATE_DIR", "~/.local/state/wardriving")),
            "tiles")
        os.makedirs(self.cache_dir, exist_ok=True)
        self.min_zoom = min_zoom
        self.max_zoom = max_zoom
        # generation bumps whenever the persisted grid changes materially
        self._generation = int(time.time())
        self._last_count = -1

    def _check_generation(self) -> None:
        # DOT-ONLY (Gregory 2026-12-07): the served grid is summarized from
        # ward_dots, so the tile generation must key on the DOT archive — an
        # observation write no longer changes the grid, and a dot write must
        # bump the generation or the tile cache serves a stale empty tile.
        #
        # 2026-12-23 perf review: the signature was COUNT + MAX(ts) only, but
        # grading (dot_cells.grade_dot / grade_dot_by_guid) is an UPDATE of
        # kind + graded_ts — it changes neither the row count nor MAX(ts).
        # Tiles rendered before a grade kept serving the pre-grade color
        # indefinitely (measured: generation unchanged across a cyan->green
        # grade; the served /api/grid path re-fetches graded rows via the
        # graded_ts watermark for exactly this reason — see dots.py).
        # MAX(graded_ts) closes the hole; the subquery rides idx_ward_dots_graded
        # (covering-index SEARCH, ~0.2 ms med on the 23.7k-dot prod copy).
        with self.db.conn() as c:
            n = c.execute(
                "SELECT COUNT(*) n, COALESCE(MAX(ts),0) m, "
                "(SELECT COALESCE(MAX(graded_ts),0) FROM ward_dots) g "
                "FROM ward_dots").fetchone()
        sig = (n["n"], n["m"], n["g"])
        if sig != self._last_count:
            self._last_count = sig
            self._generation += 1

    def render(self, z: int, x: int, y: int) -> str | None:
        """Return a path to a rendered PNG tile, or None if out of range/empty."""
        if not (self.min_zoom <= z <= self.max_zoom):
            return None
        try:
            from PIL import Image, ImageDraw
        except ImportError:
            return None

        self._check_generation()
        cache_path = os.path.join(self.cache_dir, f"{z}_{x}_{y}_g{self._generation}.png")
        if os.path.exists(cache_path):
            return cache_path

        n = 2 ** z
        if not (0 <= x < n and 0 <= y < n):
            return None

        # tile bounds in lon/lat
        lon_min = x / n * 360.0 - 180.0
        lon_max = (x + 1) / n * 360.0 - 180.0
        lat_max = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
        lat_min = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 1) / n))))

        cells = self.coverage.grid_replay(cell_size=300.0)
        img = Image.new("RGBA", (TILE_SIZE, TILE_SIZE), (0, 0, 0, 0))
        drawn = 0
        for cell in cells:
            status = cell["status"]
            color = PALETTE.get(status)
            if color is None:
                continue
            cx, cy, size = cell["cell_x"], cell["cell_y"], cell["cell_size"] or 300.0
            # cell corners back to lat/lon (mirror of coverage.latlon_to_cell at refLat≈43;
            # mercator distortion across one cell is negligible at these zooms).
            # y increases SOUTHWARD (lat = cy*size/m_per_deg_lat is the cell's
            # southern edge), so lat_lo uses cy and lat_hi uses cy+1 — the
            # overlap test below needs lat_lo <= lat_hi.
            m_per_deg_lat = math.pi * 6371000.0 / 180.0
            ref_lat = (lat_min + lat_max) / 2.0
            m_per_deg_lon = m_per_deg_lat * math.cos(math.radians(ref_lat))
            lat_lo = cy * size / m_per_deg_lat
            lon_lo = cx * size / m_per_deg_lon
            lat_hi = (cy + 1) * size / m_per_deg_lat
            lon_hi = (cx + 1) * size / m_per_deg_lon
            # overlap test against this tile's bbox
            if lon_hi < lon_min or lon_lo > lon_max or lat_hi < lat_min or lat_lo > lat_max:
                continue
            px0 = int((lon_lo - lon_min) / (lon_max - lon_min) * TILE_SIZE)
            px1 = int((lon_hi - lon_min) / (lon_max - lon_min) * TILE_SIZE)
            py0 = int((lat_max - lat_hi) / (lat_max - lat_min) * TILE_SIZE)
            py1 = int((lat_max - lat_lo) / (lat_max - lat_min) * TILE_SIZE)
            alpha = 90 + 40 * min(3, cell.get("quality") or 0)
            d = ImageDraw.Draw(img)
            d.rectangle([px0, py0, max(px1, px0 + 1), max(py1, py0 + 1)],
                        fill=(*color, alpha))
            drawn += 1

        if drawn == 0:
            return None     # empty tile → client falls through to next layer
        tmp = cache_path + ".tmp"
        img.save(tmp, "PNG")
        os.replace(tmp, cache_path)
        self._prune_cache()
        return cache_path

    def _prune_cache(self, keep: int = 2000) -> None:
        try:
            files = [os.path.join(self.cache_dir, f) for f in os.listdir(self.cache_dir)]
            if len(files) <= keep:
                return
            files.sort(key=os.path.getmtime)
            for f in files[:len(files) - keep]:
                os.unlink(f)
        except OSError:
            pass
