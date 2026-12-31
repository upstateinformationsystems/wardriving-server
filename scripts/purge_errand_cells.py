# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Pass-3 cleanup: errand-era phantom cells (Gregory 2026-12-01).

The Oct/Nov internet-era sessions recorded survey pings answered by
INTERCEPTING nodes (KLED/LEDS class) or by poll-timeout reaper rows — never
confirmed by the server's own RF ear. Their surviving cells render as red/
DROP on the DEV map and pollute a developer's ability to judge whether a fix
may be promoted to prod.

Rule (all from the authoritative ladder semantics in coverage.classify):
  real-obs row = an rf row with a USABLE measure (-128 < rssi < 0) AND
                 hops 0 (direct, no relay chain) AND the server's own ear
                 (listener == the server node / ear node).
  A phantom cell = a stored cell where:
    (a) replay ABSENT, or replay RED (DROP) AND the cell has zero real-obs
        rows, or
    (b) replay grades the cell ABOVE what any real-obs row could ever prove
        (BIDIR without one), AND every painting row is dead.
  Real-obs rows anywhere in the cell rescue it entirely.
  Higher rungs from replay (RX/teal, DISC/purple, ACK) are KEPT — this is a
  RED cleanup, not a ladder rewrite; those cells are client-ack or hearing
  artifacts the ladder legitimately keeps.

The delete list is exact: phantom cell's rf rows + every app row of that cell.
App-only cells (no rf history at all) are kept (a client's own trail is
sacred; those render from client dots too).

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
    # CRITICAL: replay and the audit must read the SAME snapshot. WAL-mode dbs
    # hold the freshest rows in the -wal file; a non-checkpointed replay of a
    # busy db sees a stale row set (this exact bug made replay "miss" rows the
    # audit found). Fold the WAL into the main db first.
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    from wardriving.db import DB
    from wardriving.coverage import CoverageEngine, latlon_to_cell, COV_DROP, COV_RX

    ear = int(os.environ.get("WARD_EAR_NODE") or "2216030517")
    server_node = None
    try:
        server_node = int(os.environ["WARD_SERVER_NODE"])
    except (KeyError, ValueError):
        pass
    # The server's own ear IS the device the green rung is about; the stored
    # 'server' observer rows come from it. listener_node == ear == server-node.
    cov = CoverageEngine(DB(args.db))
    replay = {(c["cell_x"], c["cell_y"]): c for c in cov.grid_replay()}
    rows = [dict(r) for r in con.execute(
        "SELECT * FROM observations WHERE lat IS NOT NULL AND lon IS NOT NULL")]
    cell_rows = {}
    for r in rows:
        cell_rows.setdefault(latlon_to_cell(r["lat"], r["lon"], CELL), []).append(r)

    def usable(v):
        return v is not None and -128 < v < 0

    def real_obs(r):
        # rf row from our own ear, direct, with a usable measure
        return (r["src"] == "rf" and usable(r["rssi"])
                and (r.get("hops") or 0) == 0
                and (r.get("listener_node") == ear
                     or (server_node and r.get("listener_node") == server_node)))

    phantom, rescued = [], 0
    for t in con.execute("SELECT cell_x, cell_y, status FROM grid_cells"):
        k = (t["cell_x"], t["cell_y"])
        rs = cell_rows.get(k, [])
        if any(real_obs(r) for r in rs):
            rescued += 1
            continue
        rp = replay.get(k)
        if rp is None:
            phantom.append(k)
            continue
        st = rp["status"]
        if st == COV_DROP:
            # replay says red: the cell has NO rf hearing at all (has_rf false
            # would make it not-red via app rows...) — with zero real-obs rows
            # and red, every painting row is dead: phantom.
            phantom.append(k)
        elif st > COV_RX and not any(r["src"] == "rf" for r in rs):
            # rung higher than RX (TEAL/YELLOW/BIDIR) can only be proven by
            # real rf hearings — none exist: phantom.
            phantom.append(k)

    del_obs = []
    for k in phantom:
        for r in cell_rows.get(k, []):
            del_obs.append(r["id"])
    del_obs = sorted(set(del_obs))
    print(f"stored cells: {con.execute('SELECT COUNT(*) FROM grid_cells').fetchone()[0]}"
          f" | replay cells: {len(replay)}")
    print(f"PHANTOM cells: {len(phantom)} (rescued by real-obs rows: {rescued})")
    for k in phantom[:args.limit_print]:
        rs = cell_rows.get(k, [])
        print(f"  cell {k}: rf={sum(1 for r in rs if r['src']=='rf')} "
              f"app={sum(1 for r in rs if r['src']=='app')}")
    print(f"observation rows to DELETE: {len(del_obs)} | grid_cells to DELETE: {len(phantom)}")
    if not args.apply:
        print("DRY-RUN — nothing written.")
        return
    cur = con.cursor()
    cur.executemany("DELETE FROM observations WHERE id=?", [(i,) for i in del_obs])
    cur.executemany("DELETE FROM grid_cells WHERE cell_x=? AND cell_y=?",
                    [(k[0], k[1]) for k in phantom])
    con.commit()
    print(f"APPLIED: deleted {len(del_obs)} observation rows + {len(phantom)} cells.")


if __name__ == "__main__":
    main()
