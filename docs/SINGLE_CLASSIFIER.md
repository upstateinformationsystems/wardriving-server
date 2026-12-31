# Single Classifier: grid_replay is the one source of truth for painted cells

Status: in implementation (approved 2026-10-15, "Consistency will be necessary for trust")
Ticket/area: cell parity / 100 m-vs-300 m consistency (option 1)
Tree: ~/wardriving-dev (DEV)
Next client version: **146**

## Problem

The user observed a green cell on the **100 m** view that was **not** green on the **300 m**
view for the same 🧪-node position. Investigation proved the *computation* is not the
problem:

- `grid_replay(100.0)` at cell `(-64065,47775)` -> status `1` (BIDIR, green).
- `grid_replay(300.0)` at cell `(-21355,15925)` -> status `1` (BIDIR, green).
- `grid_snapshot()` (materialized `grid_cells` table) at `(-21355,15925)` -> status `5`
  (RX, cyan, NOT green).

Site-wide: **every** parent-300 block whose best 100 m child is green is green in
`grid_replay(300)`. The 100->300 rule already holds under replay. The divergence lives in
the **materialized `grid_cells` table**, which the live default map reads via
`grid_snapshot()`.

## Why the materialized table drifts from replay

- `grid_replay` recomputes every cell from raw `observations` with `classify(...)`
  (has_rf + acked + heard correlation in a per-cell +/-30 s window). This is correct and
  matches the "300 m = top rung of its contained 100 m blocks" rule.
- `grid_snapshot` reads `grid_cells`, maintained *incrementally* by
  `add_observation -> _upsert_cell`. As data ages/expires and the ladder re-promotes, the
  incremental table can classify the same event differently from a full replay (STALE).

## Design decision (option 1, approved)

Make `grid_replay` **the single classifier** : every cell-painting surface reads replay.
The materialized `grid_cells` table becomes cache/admin-stats only — never a render path.
This eliminates the class of bug (two algorithms disagreeing) rather than patching one cell.

### Changes

1. `coverage.grid_replay(...)` accepts `region_id` (applies the region bbox to the output
   cells) so region-scoped views stay correct after removing the snapshot branch.
2. `/api/grid` `_build`: drop the `grid_snapshot` else-branch — always `grid_replay`
   (default size 300.0). `region` is passed through to replay filtering.
3. `/grid.geojson` / `/map/<name>.geojson` `_grid_build`: same — always `grid_replay`.
4. `tiles.py` raster renderer: read `grid_replay` instead of `grid_snapshot` so the raster
   coverage tiles agree with the vector view.
5. Materialized `grid_cells`: left intact for admin/stats `COUNT(*)` and reset; no render
   path reads it. (Not removed — tiles/regions re-use concepts; keep diff small.)

### Performance (measured, PROD-scale)

Cold `grid_replay(300)` over 7,890 observations = **~338 ms**; warm (2 s replay cache +
JSON cache + `_replay_gate` Semaphore(1)) = **~0.4 ms**. Cost is bounded by the cache TTL
(~once per 2 s per query key) regardless of client count, so dozens of simultaneous
clients stay under ~17% of one core. This is the same guarded path the
`?size=100`/`?at=`/`?actor=` views already use.

## Parity guarantee (the trust rule, now automated)

For every 100 m cell that exists, its 300 m parent cell's served status must never be a
**lower** ladder rung than the best (highest) 100 m child inside it. This is tested for
both the fixture DB and the live dev DB.

## Out of scope

- `POSITION_APP -> observation` hygiene (teleport/future-dated): Kanban `t_cb1b4a73`.
- Admin "winning dot only" map toggle: Kanban `t_6cd71135`.
- PROD promotion: waits for explicit user OK.
