#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Rebuild grid_cells from the full observation history under the monotone
ladder (cell = TOP recorded status ever seen, never demoted; user model
2026-10-11).

The live table was built under the old model where poll-timeouts demoted
purple cells to red, so the map (and /grid.geojson) show red where the dots
say purple. This recomputes every cell's status by replaying ALL its
observations in ts order through classify() + monotone promotion, so the
table matches the dots again.

Usage (from the repo root):
  .venv/bin/python scripts/rebuild_grid_monotone.py            # apply
  .venv/bin/python scripts/rebuild_grid_monotone.py --dry-run  # report only
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from wardriving.coverage import CoverageEngine, _ladder, classify, latlon_to_cell
from wardriving.db import DB

DB_PATH = str(Path(__file__).resolve().parents[1] / "wardriving.db")


def main() -> int:
    dry = "--dry-run" in sys.argv
    db = DB(DB_PATH)
    eng = CoverageEngine(db)
    cell_size = eng.cell_size
    WINDOW_MS = 30_000

    with db.conn() as c:
        rows = c.execute(
            "SELECT ts, src, lat, lon, rssi, snr, actor_node, listener_node, "
            "       client_acked, client_heard "
            "FROM observations WHERE lat IS NOT NULL AND lon IS NOT NULL "
            "ORDER BY ts ASC"
        ).fetchall()

    # Replay in TRUE time order: the correlation for each report sees only
    # events the actor logged in the SAME cell within +/- WINDOW (spatial
    # scoping, user model 2026-10-11). Aggregating first would leak signals
    # across locations, so we walk history per-actor and track per-cell.
    per_actor: dict[int, list[dict]] = {}
    for r in rows:
        per_actor.setdefault(r["actor_node"] if r["actor_node"] is not None else -1,
                            []).append(r)

    with db.conn() as c:
        cells = {tuple(r[:2]): r for r in c.execute(
            "SELECT cell_x, cell_y, status, last_ts FROM grid_cells")}
        changes = 0
        n_new = 0
        for _actor, evts in per_actor.items():
            hist: list[dict] = []           # this actor's events in ts order
            for r in evts:
                (cx, cy) = latlon_to_cell(r["lat"], r["lon"], cell_size)
                ts = r["ts"]
                listeners: set[int] = set()
                best_rssi = None
                has_rf = False
                lo, hi = ts - WINDOW_MS, ts + WINDOW_MS
                # window: events in [lo, hi] landing in THIS cell
                for h in hist:
                    if h["ts"] < lo:
                        continue
                    if h["ts"] > hi:
                        break               # hist is ts-ordered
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
                # track top status per cell (monotone)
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
            c.commit()
    print(f"cells={len(per_actor and cells)} status_changes={changes} new_cells={n_new}"
          + ("  (dry-run)" if dry else "  (applied)"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
