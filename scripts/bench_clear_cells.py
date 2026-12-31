#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Upstate Information Systems, LLC. GPL-3.0-or-later.
"""BENCH-ONLY: surgically clear coverage cells around a point (dry-run default).

Lets a bench test start from an empty neighbourhood (e.g. around the 🧪 node's
spot) without wiping the whole heat map. Deletes ONLY derived rows
(`grid_cells`, and optionally `client_dots`); never observations/regions.

    .venv/bin/python scripts/bench_clear_cells.py --lat 42.90 --lon -78.88          # dry run
    .venv/bin/python scripts/bench_clear_cells.py --lat 42.90 --lon -78.88 --apply  # do it

A timestamped DB backup is written before any delete. After applying, RESTART
the app (the JsonCache is generation-keyed and won't see external deletes).
"""
import argparse
import math
import os
import shutil
import sqlite3
import sys
import time
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from wardriving.coverage import DEFAULT_CELL_SIZE_M, latlon_to_cell


def cells_within(lat: float, lon: float, radius_m: float, cell_size: float) -> set:
    """Cell keys (cell_x, cell_y, cell_size) whose centres fall inside radius_m."""
    keys = set()
    step = 50.0  # sample finer than a cell so no cell is missed
    n = int(radius_m / step) + 2
    coslat = math.cos(math.radians(lat))
    for i in range(-n, n + 1):
        for j in range(-n, n + 1):
            north = i * step
            east = j * step
            if math.hypot(north, east) > radius_m:
                continue
            dlat = north / 111_320.0
            dlon = east / (111_320.0 * (coslat or 1e-9))
            cx, cy = latlon_to_cell(lat + dlat, lon + dlon, cell_size)
            keys.add((cx, cy, cell_size))
    return keys


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=os.environ.get("WARD_DB", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "wardriving.db")))
    ap.add_argument("--lat", type=float, required=True)
    ap.add_argument("--lon", type=float, required=True)
    ap.add_argument("--radius-m", type=float, default=2000.0)
    ap.add_argument("--block", type=int, default=0,
                    help="clear an NxN block of cells centred on the point's cell "
                         "(3 = the 9 cells around it); overrides --radius-m")
    ap.add_argument("--cell-size", type=float, default=DEFAULT_CELL_SIZE_M)
    ap.add_argument("--apply", action="store_true", help="actually delete (default: dry run)")
    ap.add_argument("--include-dots", action="store_true", help="also clear client_dots in the area")
    a = ap.parse_args()

    if not os.path.exists(a.db):
        print(f"no such db: {a.db}")
        return 2

    if a.block and a.block >= 1:
        half = a.block // 2
        ccx, ccy = latlon_to_cell(a.lat, a.lon, a.cell_size)
        keys = {(ccx + dx, ccy + dy, a.cell_size)
                for dx in range(-half, half + 1) for dy in range(-half, half + 1)}
        label = f"{a.block}x{a.block} block ({len(keys)} cells) centred on cell ({ccx},{ccy})"
    else:
        keys = cells_within(a.lat, a.lon, a.radius_m, a.cell_size)
        label = f"radius {a.radius_m:.0f} m"
    con = sqlite3.connect(a.db)
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute("SELECT cell_x, cell_y, cell_size, status FROM grid_cells")]
    hit = [r for r in rows if (r["cell_x"], r["cell_y"], r["cell_size"]) in keys]

    print(f"{label} around {a.lat},{a.lon}: "
          f"{len(keys)} cell keys in window, {len(hit)} grid_cells rows match")
    print("  matched by status:", dict(Counter(r["status"] for r in hit)))

    if not a.apply:
        print("DRY-RUN — add --apply to delete (a timestamped backup is taken first).")
        return 0

    backup = f"{a.db}.bench-{time.strftime('%Y%m%d-%H%M%S')}.bak"
    shutil.copy2(a.db, backup)
    print("backup:", backup)

    cur = con.cursor()
    n = 0
    for r in hit:
        cur.execute("DELETE FROM grid_cells WHERE cell_x=? AND cell_y=? AND cell_size=?",
                    (r["cell_x"], r["cell_y"], r["cell_size"]))
        n += cur.rowcount
    nd = 0
    if a.include_dots:
        for (cx, cy, _cs) in keys:
            cur.execute("DELETE FROM client_dots WHERE cell=?", (f"{cx},{cy}",))
            nd += cur.rowcount
    con.commit()
    con.close()
    print(f"deleted grid_cells={n} client_dots={nd}")
    print("now RESTART the app so its grid cache drops the old view.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
