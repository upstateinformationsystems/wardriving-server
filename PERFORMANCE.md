# Wardriving server — performance ledger

Measurements are on this host (the prod box), prod data volume copied to a
scratch DB so nothing raced the live ingest. Week of 2026-11-13.

## Snapshot 2026-11-13 (weekly perf review)

Data volume at measure time: 19,741 observations, 406 distinct actor nodes,
1,307 grid cells, 178,957 noise readings, 68,389 node_metrics, 17.5 MB DB.

### Hot path: `/api/grid` cold rebuild — THE finding

| metric | before | after | how |
|---|---|---|---|
| cold `grid_replay()` (no cache) | **10.4–12.2 s** | **1.1–1.3 s** | covering index + per-replay position memo |
| hot-node `party_positions` SQL call | 3.08 ms | 0.11 ms | `idx_obs_actor_pos` covering index (28×) |
| SQLite work in one rebuild | 9.76 s of 12.2 s (80%), 3,650 queries | ~0.4 s, ~400 queries | `CoverageEngine._party_positions_memo` |
| live `/api/grid` (SWR-stale hit) | 0.014 s | 0.014 s | unchanged — SWR already hides rebuilds from clients |
| worst-case client-visible MISS (cold cache / stale past 120 s ceiling) | 11.5 s | ~1.4 s | measured live before, math after |

Root cause: `_grid_replay_compute` ran `is_co_travel` per heard-dot row-pair;
each miss re-queried `party_positions` (up to 3,648 SELECTs per rebuild), and
`idx_obs_actor` forced a temp-B-tree sort + table lookups per call (hot actor
= thousands of rows → 3 ms each).

Fixes (both behavior-preserving; output **bit-exact** verified — old code vs
new code on the same DB snapshot, JSON diff empty):

1. `idx_obs_actor_pos (actor_node, ts DESC, lat, lon)` and
   `idx_obs_listener_pos (listener_node, ts DESC, obs_lat, obs_lon)` in the
   SCHEMA (runs at every DB open; live DB picks them up on next restart or via
   `migrate()` — creating them out-of-band on the live DB is safe/additive).
2. Per-replay position memo (`_pos_memo`, lifetime = one compute) — one query
   per (role, node, limit) per rebuild instead of one per row-pair check.

Growth headroom: rebuild is now dominated by the O(N) Python row loop over
observations (~0.7 s/10k obs). At ~550 obs/day that's ~+2 s/year — fine until
~10× volume, at which point an incremental cell-aggregate cache is the next
step (see candidates).

### Other measured baselines (unchanged this run)

| endpoint / path | value | notes |
|---|---|---|
| `/api/health` | 8–9 ms | |
| `/api/nodes` | 5–15 ms (12 KB gz) | cached |
| `/api/grid` body | 35.7 KB gz / 988 cells | P5 trim is doing its job |
| `add_observation` ingest | 2.6 ms/insert | corr-query (actor±30 s window) + upsert + commit; ear feeds ~1 pkt/2.5 s → <1% duty. OK. |
| `client_actors` DISTINCT scan | ~5 ms | fine |
| PWA poll cadence | 10 s adaptive → 60 s hidden | `makeAdaptive` (app.js) |

### PWA main-thread (measured 2026-11-13)

988-cell poll ≈ 35 KB gz JSON → parse + 988 polygon builds + `setData`.
Well under a frame budget at this size; the poll payload, not the parse, is
the scaling axis (delta-tiled grid still an open candidate).

## Candidates (not implemented — tradeoff or size calls)

- **Delta-tiled grid** (ledger'd): payload and full-FC rebuild scale with
  total cells; a viewport+since delta cuts both but changes the client/server
  protocol (feature-latency risk on missed tiles).
- **Materialized incremental cell state** for the 300 m default view
  (grid_cells already stores the monotone ladder — the replay re-derives it
  from scratch every rebuild). Consistency rule (single classifier) is the
  reason replay is canonical; a refresh job feeding render is a design call.
- **`party_positions LIMIT-before-window` truncation**: the co-travel fetch
  takes the newest 200 fixes WITHOUT the 2 h window bound; a node with >200
  lifetime fixes inside recent history can have its in-window fixes cut off →
  co-travel silently fails → pink-dot promotion lost. ~49 obs/actor median
  today (max actor ≈ 2–3 k), so it bites the busiest actors SOON. Fixing it
  (window-scoped fetch, index `(actor_node, ts DESC)` already helps) changes
  classification output on that edge → FOR GREGORY.
- **WS live-dots on every observation**: `on_observation` publishes per event;
  fine at ~0.4 pkt/s, batch before hundreds of keys.

## Snapshot 2026-12-09 (weekly perf review)

Measured on live prod (under load: 6.9/4 cores, 5.1 GB swap in use) + a
read-only prod DB copy (31,280 obs) for contention-free numbers. Main moved
since 12-02: **Option-B hot cache** is now the /api/grid served path
(grid_cells retired, 76a70dd/3b77858), with the 12-06 hang fixes (incremental
refresh + single-flight + 5 s floor, 1216e9d/7d55c7e) verified in code and
live. NOTE: the 11-18/11-25/12-02 review sections live on UNMERGED branches
(perf/review-2026-12-02, perf/apply-stack-2026-12-02); main's ledger resumed
here. The apply-stack is now STALE (Option-B rewrote the grid/stats paths it
targeted) — its still-valid piece (the stats cache) is re-cut below.

### Measured (before → context)

| endpoint | local (loaded) | funnel (public) | copy probe (uncontended) |
|---|---|---|---|
| /api/grid | MISS 4.69 s / STALE 0.078 s, 617 KB | MISS 1.29 s / HIT 0.37 s | — |
| /api/stats | 4.16 s / 3.23 s per hit, 367 B, NO cache | 1.24 s / 1.12 s | body compute 0.81–1.17 s |
| /api/rides | 0.71 s / 0.90 s, 1.64 MB, no cache | — | body compute 0.12–0.16 s |
| /api/nodes | MISS 1.34 s → HIT 0.023 s | — | — |
| /api/health | 0.061–0.064 s | 0.20–0.24 s | — |

- **Hot cache characterization**: daily path = INCREMENTAL refresh, **1.0 ms**
  per new-row batch (EQP: `SEARCH observations USING INTEGER PRIMARY KEY
  (rowid>?)`); STALE serving 0.078 s local. Full rebuild = **0.70 s** at
  31,280 positioned rows — by design no age cutoff (the mirror must equal
  grid_replay's input so unfiltered /api/grid matches full replay); runs ONLY
  cold start / post-wipe. Hang-fix behavior (single-flight, 5 s floor) holds:
  no rebuild storm observable in live X-Cache cadence.
- **EQP**: stats `SELECT * FROM observations` = SCAN (full table — the fix is
  caching, not indexing); rides `ORDER BY ts` = `SCAN USING INDEX idx_obs_ts`
  (no temp sort); hot-cache incremental = PK search. No pathological plans.
- **WoW growth (12-02 → 12-09)**: observations 28,749 → 31,280 (+8.8%);
  grid payload 549 → 617 KB raw (+12.4%); rides 1.52 → 1.64 MB (+8.1%);
  served cells 1,967 → 1,879 (decay window; grid_cells table retired).
- **Pairing observability (12-02 carry-over)**: survey rows now
  **263 paired=1** + 782 paired=0 + 12,509 non-survey rf (12-02: 50 rows,
  ZERO paired). The "nothing pairs" gap materially closed; the counted-drop
  counter recommendation stays valid as hygiene, no longer urgent.
- **Machine**: the 13-h-old firecrawl-local renderers (~16% CPU each, 2 h+
  CPU apiece) were reaped 2026-12-09 (service healthy after); a transient
  ollama llama-server spike (233%) overlapped the live measurements — the
  copy-probe column is the contention-free reference.

### Fixed this run (branch perf/review-2026-12-09)

- **/api/stats → `_json_cached`** (re-port of 3614b8f onto the Option-B
  handler shape; the 12-02 stack went stale when main moved). Before: every
  anonymous hit paid a FULL observations scan — 3.2–4.2 s loaded, 0.8–1.2 s
  uncontended — for a 367-byte answer. After (prod copy): MISS 3.0 s →
  **HIT 5.9 ms**, bodies byte-identical, content matches a direct recompute
  on the same copy (12 data keys), serialization FORM byte-identical to live
  prod jsonify (367 B vs 366 B = trailing newline). Gen-keyed with nodes-tight
  params (ttl ≤ 5 s, STALE ceiling 5 s); rebuild off-thread via the existing
  single-flight rebuilder. Regression tests: tests/test_stats_cache.py (3);
  test_lifecycle sim-run aligned to the SWR poll convention. Suite: see cron
  report for the run count.

### Candidates (unchanged / new — tradeoff or size calls → FOR GREGORY)

- **Delta-tiled grid** — still the unstarted structural fix for payload growth
  (+12.4% WoW on grid, +8.1% on rides). Protocol change = his call.
- **/api/rides unbounded** (1.64 MB, +8.1% WoW) — same family; caching alone
  doesn't bound the payload.
- **Hot-cache full-rebuild growth** (new, minor): the cold/wipe rebuild
  copies ALL positioned history (0.70 s @ 31.2k rows, linear in total
  history). Windowing the mirror to the 7-day param would cut it ~12×
  (2,531 rows in-window) but CHANGES what unfiltered /api/grid returns —
  behavior contract, not a free fix. Cold-start-only impact today.
- **Folded-row ack cliff** (server caps 1,001 ids/fold-row vs uncapped client
  ledger) — unchanged carry-over.
- **KMP `isStatic`** iOS corresponding-source decision — unchanged escalation.

## Snapshot 2026-12-16 (weekly perf review)

Measured on live prod (load ~3.2/4 cores, 4.3 GB swap in use; prod process up
1 d 14 h, running the DOT-ONLY grid model — e762514 merged 12-08, cells
summarize ward_dots, observations never paint) + a read-only prod DB copy
(35,100 obs / 19,947 dots) for contention-free numbers. Main moved since
12-09: dot-only model + guid-join grading + admin opacity + heard-first
grading (5524748/8f18e68) + pytest split + GPL note (de56e95, docs-only).
The 12-09 stats-cache branch was still unmerged; it re-cut cleanly onto
dot-only main here (one test_lifecycle conflict, resolved to the SWR-poll
side). The 12-15 security branch is also unmerged (SEC-24 adds a per-assert
corroboration query to /api/dots — worth a perf look WHEN merged).

### Measured (prod live + copy probe)

| endpoint | local (loaded) | funnel (public) | notes |
|---|---|---|---|
| /api/grid | STALE 0.011–0.032 s / MISS 0.42–0.63 s, 517,268 B raw / 52,038 B gz, 1,613 cells | HIT 0.42 s | per-cell keys grew in the dot model (acked/heard/opacity/quality/...) |
| /api/stats | 3.1–4.0 s per hit, 368 B, NO cache on main | 2.36 s | full SELECT * + recompute per anonymous hit — the standing SEC-13 |
| /api/rides | 0.55 s, 1.78 MB (181 KB gz), no cache | 1.05 s | +8.6% WoW, unbounded (protocol fix = Gregory) |
| /api/nodes | HIT 0.089 s, 81 KB | MISS 0.30 s | cached, fine |
| /api/health | 0.047 s, 502 B | 0.080 s | fine |

- **WoW growth (12-09 → 12-16)**: observations 31,280 → 35,100 (+12.2%);
  ward_dots 19,944 (guid 8,758 / skipOther 4,831 / green 1,528 / pending
  1,195 / acked 797 / ...); cells 988 (11-13) → 1,613 (+63%); grid payload
  35.7 KB gz (11-13) → 52 KB gz. ward_dots has NO retention (SEC-22) — every
  mirror/rebuild/scan cost below scales with it forever.
- **Dot-mirror hot cache (copy, 19,947 dots)**: FULL rebuild 0.60–0.63 s
  (vs 0.70 s @ 31.2k obs on 12-09 — the dot mirror is per-row cheaper but
  row count grows without bound); query_cells serve 113–187 ms; INCREMENTAL
  no-op 10.7–14.6 ms; +1-dot incremental 12.4 ms.
- **EQP (before)**: incremental fetch `WHERE id > ? OR graded_ts > ?` =
  **SCAN ward_dots** — the OR defeated BOTH indexes (rowid range +
  idx_ward_dots_graded); guid-join grading `WHERE survey_guid=? OR dot_id=?`
  = **SCAN ward_dots, 44.2 ms med** (no standalone dot_id index); redelivery
  guard / corr window / grade_dot pkt_id / region bbox = all indexed SEARCHes.
- **Ingest hot path (copy, new grading shape)**: add_observation full
  **0.53 ms med / 1.40 ms p90** (was 2.6 ms on 12-09 — Option-B removed the
  cell materialization; the heard-first grading commits added NO per-obs
  scan); duplicate re-delivery short-circuit 0.05 ms; grade_dot/grade_by_guid
  selects 0.02–0.04 ms indexed. Ear feed ~1 pkt/2.5 s → ingest duty <1%.

### Fixed (behavior-preserving; parity PROVEN byte-identical)

1. **Mirror `rung` column** (hot_cache.py): dot_rung(kind) is a pure function
   of kind — materialize it at mirror-load (full + incremental inserts) and
   read the column in query_cells instead of calling the Python UDF per row
   per served query. query_cells **113–187 ms → 59–107 ms** (SQL-only
   115 → 60 ms; post-proc 5.5 ms; output identical). This is the per-MISS /
   background-rebuild cost of every /api/grid refresh.
2. **Incremental fetch: OR → two index-backed queries** (hot_cache.py):
   `id > hw` (rowid SEARCH) + `graded_ts > ghw` (idx_ward_dots_graded SEARCH)
   merged in Python with id-dedupe (a new already-graded row matches both
   predicates). INCREMENTAL no-op **10.7–14.6 ms → 2.1–3.1 ms**, +1 dot
   12.4 → 2.8 ms; O(delta) instead of O(total dot history). PITFALL recorded
   in code: do NOT recombine as `graded_ts > ? AND id <= ?` in one statement —
   the extra rowid predicate derails the planner into a rowid<? full scan
   (11.8 ms vs 0.02 ms measured).
3. **idx_ward_dots_dot_id migration** (db.py): the guid-join grading query
   `survey_guid=? OR dot_id=?` SCANned the whole archive per heard v2 ping
   (44.2 ms med @ 20k dots, O(history), grows with SEC-22's unbounded
   archive). Additive CREATE INDEX IF NOT EXISTS → SQLite plans MULTI-INDEX
   OR (both sides SEARCH): **44.2 ms → 0.03 ms**, identical result set.
   Applies at next service start (migration block); prod DB untouched today.
4. **/api/stats cache re-cut** onto dot-only main (cherry-pick of
   perf/review-2026-12-09 a7d8d3d → this branch): the handler shape did not
   move in the dot-only wave (verified by diff), so the gen-keyed SWR cache
   (ttl ≤ 5 s, STALE ceiling 5 s, off-thread single-flight rebuild) applies
   unchanged. Main pays the full recompute per anonymous hit: 261 ms
   uncontended / **2.4–4.0 s loaded** for a 368-byte answer; cached HIT is
   ~6 ms (12-09 measurement, shape unchanged).

**Parity proof**: old (prod tree 8f18e68) vs new (this branch) query_cells on
the same prod-copy state (19,947 dots), fixed clock → **byte-identical** JSON
(1,615 cells, 668,982 B, md5 10cadb3722df2cf362cccde876fcd9e6). Regression
tests: 2 new in test_hot_cache_incremental.py (union-branch fetch-once +
rung-column invariant through grading).

### Clients (code inspection, no changes)

- **PWA**: grid poll 10 s active / 60 s hidden (makeAdaptive, wall-clock
  gated), nodes 30 s, health 15 s. WS `heard`/`server_ack` events each call
  refreshGrid() with NO coalescing — at the current ~0.4 pkt/s ear rate a
  connected tab can stack ~0.4 extra full-grid fetches/s on top of the timer
  (each = 52 KB gz + parse + 1,613 polygon builds + setData). Coalescing =
  update-latency trade → FOR GREGORY (recommend an in-flight coalescer:
  worst-case freshness +1 fetch cycle, removes redundant parse/render
  bursts).
- **Android**: pollLoop grid 15 s; MapLibre setIfChanged render memo
  (t_81acbbea) skips structurally-equal restyles — healthy. BLE
  SCAN_MODE_LOW_LATENCY (continuous) = the standing battery carry-over
  (detection trade → Gregory, unchanged).
- **iOS**: differentiated timers grid 10 s / nodes 30 s / noise 60 s /
  health 15 s + WS instant refresh; grid disk-persisted. BLE continuous scan
  (service-filtered, no duplicates) = same standing battery carry-over.

### Carry-overs (unchanged, numbers updated)

- /api/rides 1.78 MB unbounded (+8.6% WoW) — delta/trim = protocol change.
- Delta-tiled grid — cells +63% since 11-13 makes the full-payload model the
  scaling axis; protocol change → Gregory.
- Hot-cache FULL rebuild copies ALL positioned history (0.60 s @ 19,947
  dots, linear, no age cutoff by design) — windowing changes the unfiltered
  /api/grid contract → Gregory. Cold-start-only impact today.
- SEC-24 (security branch, unmerged): per-assert corroboration query on
  /api/dots — re-measure the ingest path when that branch merges.

## Snapshot 2026-12-23 (weekly perf review)

Measured on live prod (read-only curls; load ~4.9/4 cores, 3.8/7.7 GB swap in use,
ollama + agent co-resident — numbers contended-inflated) plus a read-only sqlite
backup copy (39,195 obs / 23,710 dots) for contention-free figures. Prod process
up 2 d 13 h; prod tree 5 commits behind origin/main (promote pending; its dirty
docs files block promote.sh until the concurrent session commits them).

### WoW growth

- observations 35,100 -> 39,195 (+11.7%); ward_dots 19,947 -> 23,710 (+18.9%)
- served grid cells 1,613 -> 1,756 (+8.9%); /api/grid payload 517 -> 562 KB raw
  (+8.8%), 52 -> 54.3 KB gz; landing /grid.geojson 617 KB raw / 47.5 KB gz
- SEC-22 (dot/guid retention) remains the scaling axis: every mirror/rebuild/
  generation-scan cost grows with the archive forever.

### Live prod (contended) vs copy (contention-free)

- /api/grid: 1.260 s first hit -> 0.009-0.011 s hot (SWR healthy); copy replay
  med 5.5 ms -> 1,756 cells (cold max 661 ms, 2 s TTL replay cache absorbs bursts)
- /api/stats: 3.196 s on prod — the unmerged-branch cost, unchanged since 12-16
- /api/health: 0.035-0.042 s; /grid.geojson (landing 30 s poll): 0.622 s first ->
  0.009 s hot
- /tiles/12/1152/1506.png: 0.860 s first hit (1,579 B). Copy: HIT 7.1-7.3 ms;
  MISS warm 30-40 ms; MISS cold-replay ~496 ms (replay TTL expiry); first-ever
  MISS dominated by one-time PIL import (~0.24 s)
- generation-check query: 6.0-6.7 ms med per tile request (covering-index SCAN,
  O(n) in dots — fine at opt-in tile traffic; throttle = staleness trade, noted
  for Gregory only if tile usage ever grows)

### FIXED — stale tile cache on grading-only writes

TileRenderer._check_generation keyed the cache generation on COUNT(*) + MAX(ts).
Grading (dot_cells.grade_dot / grade_dot_by_guid) is an in-place UPDATE of kind +
graded_ts — it changes neither — so tiles rendered before a grade served the
pre-grade color indefinitely (proven on the prod-scale copy: generation stuck at
the same value across a cyan->green grade; PNG bytes identical). The served
/api/grid path already handles this via the graded_ts watermark re-fetch (dots.py);
the tile path was never wired to it, violating the renderer's own "stale tiles
are never served" contract. The dot-first ordering (ear hears a ping for an
already-synced dot => grade only, no insert) hits exactly this path.

Fix: signature is now (COUNT, MAX(ts), MAX(graded_ts)) — the subquery rides
idx_ward_dots_graded (covering-index SEARCH; +0.2 ms med, 6.19 vs 5.99 ms, on the
23.7k-dot copy; max actually improved 158.8 -> 16.9 ms). Regression test
test_tile_generation_bumps_on_grading_only_write: red without the fix, green with.
Trade note: the generation now also bumps on grades => slightly more tile
re-renders during grade-heavy periods. That IS the freshness contract; tile
traffic is opt-in (PWA coverage-only mode — no HTML page uses /tiles/, verified),
client-cached 5 min (Cache-Control max-age=300), server disk cache prunes at
2,000 files. Cost bounded, correctness restored.

### Stats cache re-verified on the merged branch (today's data)

create_app against the prod copy: /api/stats MISS 2,886 ms -> HIT med 2.4 ms
(1.9-3.5 ms across 7 calls), 366 B byte-identical. The 12-16 claim (5.9 ms HIT)
holds — better — on 11.7% more data. Prod keeps paying ~3.2 s per anonymous hit
until the branch merges (2nd week pending).

### Clients (code inspection, no changes)

- PWA: poll timers unchanged (grid 10 s active / 60 s hidden, nodes 30 s, health
  15 s); WS heard/server_ack refreshGrid() still uncoalesced — decision pending
  with Gregory since 12-16 (no code change since).
- Landing: /grid.geojson + ?fill_opacity=0.55 every 30 s (not tiles — verified:
  grep 'tiles/' across static/*.html = 0 hits; only client/app.js:935, the
  opt-in coverage-raster layer).
- Android/iOS: no poll-path changes this cycle (native commits = iOS F1/F2 +
  drawer instrumentation; see native PERFORMANCE.md note).

### Carry-overs (unchanged)

- Merge perf/review-2026-12-23 (supersedes 12-16): stats cache + mirror rung
  column + indexed incremental fetch + idx_ward_dots_dot_id + this week's tile
  fix. Suite + parity + stats re-measure all validate it.
- /api/rides unbounded growth — delta/trim = protocol change (Gregory).
- Delta-tiled grid — full-payload model is the scaling axis (Gregory).
- Hot-cache FULL rebuild windowing — behavior contract (Gregory).
- PWA WS refresh coalescing — update-latency trade (Gregory, since 12-16).
- SEC-22 retention policy — now load-bearing for perf (Gregory).
- SEC-24 (security branch, unmerged): per-assert corroboration query on /api/dots
  — re-measure the ingest path when that branch merges.
