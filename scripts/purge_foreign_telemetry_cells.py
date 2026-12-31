#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Purge grid cells whose ONLY coverage evidence is foreign-node telemetry.

Rule (Gregory 2026-12-01): "Foreign node telemetry is not reliable. Cells
only from client users." The replay path already enforces this (Foreign RF
gate, 2026-10-27) and the live write path enforces it since 491085f — but
cells painted BEFORE those gates still sit in grid_cells. This script aligns
the stored table with what replay would produce: a cell is a phantom iff
NONE of its qualifying paint-evidence rows comes from a client user.

Paint evidence for a cell (300 m key, matching the live add_observation):
  * rows at the cell's exact coords whose src is NOT ('rf','telemetry','obs')
    — the app's own reports, mesh replies, etc. (observer-role rows included:
    a client forwarding a foreign position is still client evidence);
  * src='rf' rows ONLY IF the actor is a KNOWN CLIENT (posted src='app' once)
    — same client_actors rule as the replay Foreign RF gate.
excluded src values ('telemetry' pure-position rows, 'obs' recon
confirmations) mirror the replay skips ('obs' is never a dot/cell producer;
it only promotes existing cells, so dropping it can demote a cell but never
phantom-purge a real one — the ladder note below keeps any such cell alive).

An observation row is attributed to a cell the same way the engine does:
lat/lon rounded into the 300 m cell (grid lat/lon, falling back to obs_lat/
obs_lon for forwarder rows). A cell with ZERO qualifying rows is deleted from
grid_cells. Observations are NEVER deleted: every row is still needed for
node pills, co-travel history, and the popup; the replay gate keeps them
from ever painting again, so no phantom can regenerate.

ACKED SAFEGUARD: cells whose acked=1 are KEPT even if phantom — "the client
app saw an ack here" is client-side evidence under any reading; the script
lists them so the set can be reviewed and purged deliberately later.

Safety: refuses to run without a snapshot file whose name it verifies next
to the DB (--snapshot PATH, must exist and be non-empty). Dry run by
default; --apply to delete. Prints a per-status report + area stats.

Usage:
  .venv/bin/python scripts/purge_foreign_telemetry_cells.py --db wardriving-dev.db \
      --snapshot /mnt/wdnas/backups/…/pre-purge.db --dry-run
"""
import argparse
import math
import os
import sqlite3
import sys

CELL_SIZE = 300.0
M_PER_DEG_LAT = math.pi * 6371000.0 / 180.0
REF_LAT = 43.0
M_PER_DEG_LON = math.pi * 6371000.0 / 180.0 * math.cos(math.radians(REF_LAT))
NON_PAINT_SRC = ("telemetry", "obs")   # never create cells (replay skips them)


def floor_div(a, b):
    return math.floor(a / b)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--snapshot", required=True,
                    help="path that MUST exist (sqlite snapshot of --db taken "
                         "immediately before this run); purge refuses without it")
    ap.add_argument("--apply", action="store_true",
                    help="actually DELETE (default: dry run)")
    args = ap.parse_args()

    if not (os.path.isfile(args.snapshot) and os.path.getsize(args.snapshot) > 0):
        sys.exit(f"refusing: snapshot missing/empty: {args.snapshot}")

    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row
    cur = con.cursor()

    client_actors = {r[0] for r in cur.execute(
        "SELECT DISTINCT actor_node FROM observations "
        "WHERE src='app' AND actor_node IS NOT NULL")}

    # cell -> [client_evidence, foreign_evidence, n_rows]
    cells: dict[tuple, list] = {}
    rows = cur.execute(
        "SELECT id, lat, lon, obs_lat, obs_lon, src, actor_node, portnum "
        "FROM observations WHERE lat IS NOT NULL OR obs_lat IS NOT NULL")
    for r in rows:
        lat = r["lat"] if r["lat"] is not None else r["obs_lat"]
        lon = r["lon"] if r["lon"] is not None else r["obs_lon"]
        if lat is None or lon is None:
            continue
        cx = floor_div(lon * M_PER_DEG_LON, CELL_SIZE)
        cy = floor_div(lat * M_PER_DEG_LAT, CELL_SIZE)
        key = (cx, cy)
        entry = cells.setdefault(key, [0, 0, 0])
        entry[2] += 1
        src = r["src"]
        if src in NON_PAINT_SRC:
            continue                      # never paint evidence (client or foreign)
        if src == "rf":
            if r["actor_node"] in client_actors:
                entry[0] += 1
            else:
                entry[1] += 1
        else:
            entry[0] += 1                 # app reports, mesh replies: client evidence

    grid = {  (r["cell_x"], r["cell_y"]): dict(r)
              for r in cur.execute("SELECT * FROM grid_cells WHERE cell_size=?",
                                   (CELL_SIZE,))}

    phantom, kept_acked = [], []
    for key, g in grid.items():
        ev = cells.get(key)
        client_ev = ev[0] if ev else 0
        foreign_ev = ev[1] if ev else 0
        if client_ev == 0 and foreign_ev > 0:
            (kept_acked if g["acked"] else phantom).append(
                dict(g, foreign_ev=foreign_ev, rows=ev[2] if ev else 0))

    print(f"DB: {args.db}")
    print(f"client actors: {len(client_actors)} | cells (300m): {len(grid)}")
    print(f"PHANTOM (foreign-only evidence): {len(phantom)}")
    print(f"KEPT despite phantom (acked=1 safeguard): {len(kept_acked)}")
    for k in kept_acked:
        print(f"  kept-acked cell ({k['cell_x']},{k['cell_y']}) status={k['status']}")
    by_status: dict[int, int] = {}
    for p in phantom:
        by_status[p["status"]] = by_status.get(p["status"], 0) + 1
    print("phantom by status:", dict(sorted(by_status.items())))
    if phantom:
        area_km2 = len(phantom) * (CELL_SIZE / 1000.0) ** 2
        print(f"phantom area: {area_km2:.2f} km2 "
              f"({area_km2 * 0.386102:.2f} sq mi)")

    if not args.apply:
        print("DRY RUN — nothing deleted. Re-run with --apply.")
        return

    ids = [p["id"] for p in phantom]
    cur.executemany("DELETE FROM grid_cells WHERE id=?", [(i,) for i in ids])
    con.commit()
    print(f"DELETED {len(ids)} phantom cells; grid_cells now "
          f"{cur.execute('SELECT COUNT(*) FROM grid_cells').fetchone()[0]}")


if __name__ == "__main__":
    main()
