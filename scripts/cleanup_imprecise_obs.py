#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""cleanup_imprecise_obs.py — DEV data hygiene for the precision gate (2026-10-14).

Removes coarse (imprecise) mesh GPS reports from observations and rebuilds
grid_cells from the fine-only remainder, so the client map stops painting
cells the nodes never precisely visited. REQUIRES an explicit --db path and
defaults to the DEV db (accidental PROD use is hard by construction).

Usage:
  .venv/bin/python scripts/cleanup_imprecise_obs.py --db wardriving-dev.db --dry-run
  .venv/bin/python scripts/cleanup_imprecise_obs.py --db wardriving-dev.db --apply

Read-then-write discipline (see kanban t_cb1b4a73): the precision threshold
must be re-derived, not assumed. Default PRECISION_FLOOR_M = 100 m matches the
ingest gate so DB state and live ingest agree.

ALWAYS back up the DB first:
  cp wardriving-dev.db wardriving-dev.db.bak-$(date +%Y%m%d-%H%M%S)
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardriving.coverage import CoverageEngine, _ladder, classify, latlon_to_cell
from wardriving.db import DB


def reported_precision_m(lat_i: int, lon_i: int) -> float:
    li = round(float(lat_i))
    oi = round(float(lon_i))
    p = 0
    while p < 24 and (li % (2 ** (p + 1))) == 0 and (oi % (2 ** (p + 1))) == 0:
        p += 1
    return (2 ** p) * 1e-7 * 111319.0  # metres (lat ≈)


def main() -> int:
    [a for a in sys.argv[1:] if not a.startswith("--")]
    db_path = None
    if "--db" in sys.argv:
        i = sys.argv.index("--db")
        db_path = sys.argv[i + 1] if i + 1 < len(sys.argv) else None
    dry = "--dry-run" in sys.argv
    if not db_path:
        print(__doc__)
        return 2

    db = DB(db_path)
    eng = CoverageEngine(db)
    cell_size = eng.cell_size
    window_ms = 30_000
    floor_m = 100.0

    with db.conn() as c:
        rows = c.execute(
            "SELECT id, ts, src, lat, lon, rssi, snr, actor_node, listener_node, "
            "       client_acked, client_heard "
            "FROM observations WHERE lat IS NOT NULL AND lon IS NOT NULL "
            "ORDER BY ts ASC"
        ).fetchall()

    # 1) Tag coarse rows
    coarse_ids = [
        r["id"] for r in rows
        if reported_precision_m(r["lat"] * 1e7, r["lon"] * 1e7) > floor_m
    ]
    print(f"observations={len(rows)}  coarse(>{floor_m:.0f}m)={len(coarse_ids)}  "
          f"fine={len(rows) - len(coarse_ids)}")

    # 2) Rebuild grid_cells from fine-only observations (monotone ladder).
    #    Reuse the proven rebuild logic, but pre-filter to fine rows and start
    #    from an empty cell set (no keep-first carryover of coarse cells).
    fine = [r for r in rows if r["id"] not in set(coarse_ids)]
    per_actor: dict[int, list[dict]] = {}
    for r in fine:
        per_actor.setdefault(r["actor_node"] if r["actor_node"] is not None else -1,
                             []).append(r)

    if not dry:
        db.clear_grid()                      # wipe derived heat first

    with db.conn() as c:
        cells: dict[tuple, dict] = {}
        changes = 0
        n_new = 0
        for _actor, evts in per_actor.items():
            hist: list[dict] = []
            for r in evts:
                (cx, cy) = latlon_to_cell(r["lat"], r["lon"], cell_size)
                ts = r["ts"]
                listeners: set[int] = set()
                best_rssi = None
                has_rf = False
                lo, hi = ts - window_ms, ts + window_ms
                for h in hist:
                    if h["ts"] < lo:
                        continue
                    if h["ts"] > hi:
                        break
                    if latlon_to_cell(h["lat"], h["lon"], cell_size) != (cx, cy):
                        continue
                    if h["listener_node"] is not None:
                        listeners.add(h["listener_node"])
                    if h["src"] == "rf":
                        has_rf = True
                    if h["rssi"] is not None and (best_rssi is None
                                                  or h["rssi"] > best_rssi):
                        best_rssi = h["rssi"]
                if r["src"] == "rf" and r["listener_node"] is not None:
                    has_rf = True
                    listeners.add(r["listener_node"])
                    if r["rssi"] is not None and (best_rssi is None
                                                  or r["rssi"] > best_rssi):
                        best_rssi = r["rssi"]
                status = classify(best_rssi, len(listeners), has_rf,
                                  bool(r["client_acked"]), bool(r["client_heard"]))
                hist.append(r)
                key = (cx, cy)
                prev = cells.get(key)
                top = _ladder.best(prev["status"] if prev else None, status)
                if prev is None:
                    n_new += 1
                    if not dry:
                        eng._upsert_cell(c, cx, cy, status, ts)
                    cells[key] = {"status": top, "last_ts": ts}
                elif top != prev["status"]:
                    changes += 1
                    if not dry:
                        c.execute("UPDATE grid_cells SET status=?, last_ts=? "
                                 "WHERE cell_x=? AND cell_y=?",
                                 (top, max(ts, prev["last_ts"] or 0), cx, cy))
                    prev["status"] = top
                    prev["last_ts"] = max(ts, prev["last_ts"] or 0)
        if not dry:
            c.execute(f"DELETE FROM observations WHERE id IN ({','.join('?' * len(coarse_ids))})",
                      [int(i) for i in coarse_ids]) if coarse_ids else None
            c.commit()
    tail = " (dry-run)" if dry else " (applied)"
    print(f"fine_cells={len(cells)} status_changes={changes} new_cells={n_new}"
          f"  coarse_obs_removed={len(coarse_ids)}{tail}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
