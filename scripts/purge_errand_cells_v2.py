# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Pass-3 DEV cleanup: cells that CONTRADICT replay (Gregory 2026-12-01).

The map (and every verdict about whether a fix may promote to prod) reads the
stored grid_cells table. grid_replay() re-derives the same ladder from raw
observations and is the single source of truth the dots already use. Where
the table disagrees with replay — e.g. replay says the cell never painted
(red with no evidence, or absent entirely) while the table holds a stale rung,
or replay is red because every row in the cell is dead errand-era evidence —
the stored cell is phantom.

Rule (conservative, dot-first per Gregory's model):
  A stored cell is deleted iff REPLAY ITSELF refuses to render it as a dot:
    (a) absent from replay output, OR
    (b) replay says DROP/DEAD (red) AND no row in the cell is a paint event:
        rf row:   usable RSSI (-128 < rssi < 0)  — the green rung
        app row:  client_acked=1                  — the cyan rung
        app row:  client_heard=1                  — the purple rung
        app row:  any usable rssi                 — client's own reading
  (c) higher rungs replay keeps (RX/DISC/TX) are KEPT even if their stored
      rung disagrees — those colors carry real dot evidence.
Cells are never re-painted; the cleanup only removes what replay cannot
explain. Observation rows are NEVER touched — they are the client's history,
sacred even when the quantized summary around them was wrong.

Usage:
  .venv/bin/python scripts/purge_errand_cells.py --db gates/<snapshot>.db       # dry-run
  .venv/bin/python scripts/purge_errand_cells.py --db wardriving-dev.db --apply
"""
import argparse
import os
import sqlite3
import sys

CELL = 300.0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.environ.get("WARD_DB", "wardriving-dev.db"))
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--limit-print", type=int, default=40)
    args = ap.parse_args()

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    os.environ["WARD_DB"] = args.db
    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row
    # WAL-fold: replay and the audit MUST read one snapshot (a WAL-blind
    # replay of a busy db "misses" rows the audit sees — this exact bug bit
    # twice). Read-only otherwise: no writes touch observations ever.
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    from wardriving.db import DB
    from wardriving.coverage import CoverageEngine, latlon_to_cell, COV_DROP

    cov = CoverageEngine(DB(args.db))
    replay = {(c["cell_x"], c["cell_y"]): c for c in cov.grid_replay()}
    cell_rows = {}
    for r in con.execute("SELECT id,src,rssi,client_acked,client_heard,lat,lon "
                         "FROM observations WHERE lat IS NOT NULL AND lon IS NOT NULL"):
        k = latlon_to_cell(r["lat"], r["lon"], CELL)
        cell_rows.setdefault(k, []).append(dict(r))

    def usable(v):
        return v is not None and -128 < v < 0

    def paintable(r):
        if r["src"] == "rf":
            return usable(r["rssi"])
        if r["src"] == "app":
            return bool(r["client_acked"] or r["client_heard"] or usable(r["rssi"]))
        return False

    phantom = []
    for t in con.execute("SELECT cell_x, cell_y, status FROM grid_cells"):
        k = (t["cell_x"], t["cell_y"])
        rp = replay.get(k)
        if rp is None:
            phantom.append(k)   # replay refuses to render it at all
            continue
        if rp["status"] != COV_DROP:
            continue            # replay keeps a dot here: real evidence
        if any(paintable(r) for r in cell_rows.get(k, [])):
            continue            # red but with a live dot inside: client's truth
        phantom.append(k)

    print(f"stored cells: {con.execute('SELECT COUNT(*) FROM grid_cells').fetchone()[0]}"
          f" | replay cells: {len(replay)}"
          f" | replay red: {sum(1 for c in replay.values() if c['status'] == COV_DROP)}")
    print(f"PHANTOM cells (replay refuses to render them): {len(phantom)}")
    for k in phantom[:args.limit_print]:
        print(f"  cell {k}")
    print(f"grid_cells to DELETE: {len(phantom)} | observation rows: NEVER (0)")
    if not args.apply:
        print("DRY-RUN — nothing written.")
        return
    cur = con.cursor()
    cur.executemany("DELETE FROM grid_cells WHERE cell_x=? AND cell_y=?",
                    [(k[0], k[1]) for k in phantom])
    con.commit()
    print(f"APPLIED: deleted {len(phantom)} grid_cells rows. Observation rows untouched.")


if __name__ == "__main__":
    main()
