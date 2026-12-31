#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Purge phantom grid cells built from drifted/un-locked GPS reports.

No wardriving recordings were actually made far from the Buffalo region —
cells appearing outside the region ring are phantoms (drifted phone fixes
recorded before the GPS-lock gate existed). Deletes grid cells (and the
'src=app' observations that created them, so grid_replay cannot regenerate
the phantoms) outside the region ring.

Usage:
  .venv/bin/python scripts/purge_phantom_cells.py --dry-run
  .venv/bin/python scripts/purge_phantom_cells.py
"""
import argparse
import math
import os
import sqlite3
import sys

CENTER = (42.886, -78.878)   # Buffalo, NY
RADIUS_KM = 45.0              # generous: covers the whole operative driving area
CELL_SIZE = 300.0
M_PER_DEG_LAT = math.pi * 6371000.0 / 180.0
REF_LAT = 43.0
M_PER_DEG_LON = math.pi * 6371000.0 / 180.0 * math.cos(math.radians(REF_LAT))


def cell_center(cx, cy, size=CELL_SIZE):
    lat = (cy + 0.5) * size / M_PER_DEG_LAT
    lon = (cx + 0.5) * size / M_PER_DEG_LON
    return lat, lon


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--radius-km", type=float, default=RADIUS_KM)
    ap.add_argument("--db", default=os.environ.get("WARD_DB",
                    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "wardriving.db")))
    args = ap.parse_args()

    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row

    # cells outside the ring (phantoms)
    phantom_cells = []
    for r in con.execute("SELECT id, cell_x, cell_y, cell_size, status FROM grid_cells"):
        lat, lon = cell_center(r["cell_x"], r["cell_y"], r["cell_size"])
        dlat = (lat - CENTER[0]) * 111.32
        dlon = (lon - CENTER[1]) * 111.32 * math.cos(math.radians(CENTER[0]))
        if math.hypot(dlat, dlon) > args.radius_km:
            phantom_cells.append(dict(r, lat=lat, lon=lon))

    # app observations outside the ring (phantom producers -> replay regenerates)
    phantom_obs = []
    for r in con.execute("SELECT id, lat, lon, src, app_id FROM observations WHERE src='app' AND lat IS NOT NULL"):
        dlat = (r["lat"] - CENTER[0]) * 111.32
        dlon = (r["lon"] - CENTER[1]) * 111.32 * math.cos(math.radians(CENTER[0]))
        if math.hypot(dlat, dlon) > args.radius_km:
            phantom_obs.append(dict(r))

    print(f"phantom cells: {len(phantom_cells)}")
    for c in phantom_cells[:12]:
        print(f"  cell ({c['lat']:.3f},{c['lon']:.3f}) status={c['status']}")
    print(f"phantom app observations: {len(phantom_obs)}")
    for o in phantom_obs[:12]:
        print(f"  obs ({o['lat']:.3f},{o['lon']:.3f}) app={o['app_id']}")

    if args.dry_run:
        print("DRY RUN — nothing deleted")
        return 0

    con.execute("BEGIN")
    for c in phantom_cells:
        con.execute("DELETE FROM grid_cells WHERE id=?", (c["id"],))
    # client dots outside the region box (phone-reported positions)
    con.execute("DELETE FROM client_dots WHERE layer IN ('observed','observed_from') "
                "AND (lat IS NULL OR lon IS NULL "
                "OR lat NOT BETWEEN ? AND ? OR lon NOT BETWEEN ? AND ?)",
                (CENTER[0] - 0.5, CENTER[0] + 0.5, CENTER[1] - 0.7, CENTER[1] + 0.7))
    ids = [o["id"] for o in phantom_obs]
    if ids:
        con.executemany("DELETE FROM observations WHERE id=?", [(i,) for i in ids])
    con.commit()
    n_cells = con.execute("SELECT COUNT(*) FROM grid_cells").fetchone()[0]
    n_obs = con.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
    print(f"deleted {len(phantom_cells)} phantom cells and {len(phantom_obs)} phantom observations; "
          f"remaining cells={n_cells} observations={n_obs}")
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
