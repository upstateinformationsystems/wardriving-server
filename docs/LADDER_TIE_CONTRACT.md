# Decision memo — ladder tie contract at the /api/ladder boundary

- Date: 2026-12-18
- Author: coder (kanban task t_6fd16149, decomposed from t_d8f0674a)
- Status: **DECISION MADE. Implementation gated on Gregory's sign-off** (the decision changes the API surface).
- Scope: decision only — **no production code changes in this task.**

## 1. Decision

**CHOSEN OPTION: (a)** — an additive `rungs` map in the `/api/ladder` response. Clients use
`rungs` (the server's promotion semantics, ties included) for every rank/progress comparison;
`order` is unchanged and remains the display/legend source.

Option (b) (document index semantics as intentional) is rejected for the reasons in §2. If
sign-off is declined, §7 states exactly what (b) would require instead.

## 2. Rationale

The boundary currently serves only `order` — a lossy projection of `ladder._RANKS` — and all
three clients re-derive rank as the array index (web `applyLadder` app.js:166
`p.order.forEach((s,i)=>{r[s]=i})`; Android `LadderOrder.rankOf` SmartBackoff.kt:151-154
`order.indexOf(status)`; iOS `SurveyController.swift:1530` `ladderOrder.firstIndex(of: r.status)`).
That fabricates a strict total order where the server explicitly ties: a cell flipping DEAD→TX
(server: both rung 1; `best()` returns its first argument on ties — verified by execution
`best(3,2)==3`, equal rungs never promote) reads as client-side progress 2→3 and resets the
20 s × 3^step geometric backoff ramp, re-pinging at the floor interval a cell the server
considers unchanged. **Verified scope (honesty note):** against today's dot-sourced served paths
this divergence is *latent, not actively observable* — both served paths (`hot_cache.dot_rung`,
`dot_cells.DOT_KIND_BY_COLOR`) can only emit {DROP(0), DISC(6), RX(5), YELLOW(9), TEAL(8),
BIDIR(1)}, each with a distinct rung, so index order ≡ rung order over the entire served set;
the tied members DEAD(3), TX(2), TRACE(7), CO_TRAVEL(10) are unreachable because the
observation-sourced `record_cell`/`grid_cells` path is retired from serving (OPTION-B,
2026-12-04, coverage.py:777-783). The divergence becomes *active* when a client points at an
older (pre-2026-12-04) server that serves tied statuses, when a within-tie flip occurs through
the age-out restart path (coverage.py:736-742 replaces the status outright, bypassing
`best()`), or when a future dot kind / served path re-exposes tied statuses. The parent card
(t_d8f0674a) already ruled that the server's `_RANKS` (ties included) is the truth and the
order array its lossy projection; option (b) would enshrine the lossy projection as the client
contract, contradicting that ruling and the `/api/ladder` docstring's own promise ("the client
ranks/colours cells with the SAME order the server promotes with" — the server promotes with
RUNGS, not indices). Option (a) is additive (old clients ignore the new key; new clients fall
back to index semantics when `rungs` is absent — exactly today's behavior), derived 1:1 from
`_RANKS` in `as_payload()` (no new source of truth, no drift possible), and it is the only
option under which the CO_TRAVEL ruling (§4) is enforceable across every surface.

## 3. Contract (option (a))

### 3.1 Response shape

GET /api/ladder → green_top (current live `order`, verified by computation 2026-12-18:
[0, 10, 3, 2, 6, 7, 5, 9, 8, 1]):

```json
{
  "name": "green_top",
  "order": [0,10,3,2,6,7,5,9,8,1],
  "green_set": [1,8],
  "rungs": {"0":0,"10":0,"3":1,"2":1,"6":1,"7":1,"5":2,"9":3,"8":4,"1":5}
}
```

- `rungs` keys are status ids as strings (JSON object keys); values are the `_RANKS` rungs.
- teal_top derives automatically: {"0":0,"10":0,"3":1,"2":1,"6":1,"7":1,"5":2,"9":3,"1":4,"8":5}
  (BIDIR↔TEAL swap at rungs 4/5) — verified by computation from `ladder._RANKS`, not hand-written.
- Server implementation is one derived line in `ladder.as_payload()` — never hand-maintained:
  `"rungs": {str(s): r for s, r in _ranks().items()}`.

### 3.2 Rules

1. **`order` is unchanged and remains the display/legend source.** It is not re-sorted and does
   not lose tied members. The web legend (app.js:3318 `legendMap`), the Android StatusPalette
   legend, and iOS display keep keying off status/color and `order` exactly as today.
2. **Every comparison uses rungs.** Backoff progress (`backoffTrack`, `backoffStepOnPoll`,
   Kotlin `track`/`stepOnPoll`, the smart-ping decision) compares `rungs[status]`: progress =
   strict rung increase only; equal rungs = no progress = the ramp keeps growing (mirrors
   `best()`, where a tie returns the previous status).
3. **Fallback:** if `rungs` is absent from the payload (old server) or a status is missing from
   it, clients fall back to index semantics (`indexOf`/`firstIndex`/forEach) — exactly today's
   behavior. Unknown/unmapped statuses keep ranking at the floor (0), per existing client
   defaults (web `cellRank` app.js:162, Android `rankOf`, iOS `?? 0`).
4. **Backward compatible:** additive key only; existing clients ignore it, and existing
   servers' payloads remain valid input for new clients via rule 3.

### 3.3 Sign-off

**Gregory's sign-off is required before implementation proceeds** — this decision changes the
`/api/ladder` API surface (additive field). Implementation tasks: t_54369acc (server),
t_3ad9cf07 (web), t_6343ee93 (Android), t_210b2720 (iOS), t_c62ca8b5 (verification); four of
the five are already written against rung consumption.

## 4. CO_TRAVEL(10) ruling

**Ruling: ranked identically to DROP everywhere.**

The alternative — "never consulted by any surface" — remains true as a matter of fact about
live data (§4.2) but is not enforceable as a contract: stale-server / stale-cache rows carrying
status 10 can reach client rank functions, and the parent card explicitly flags that
inconsistency. The server has already ruled 10's rung — the tombstone — so the boundary should
carry that ruling rather than silently drop it.

Mechanism (three layers, all named):

1. **Server tombstone crosses the boundary.** `ladder.py:34-36` and `:44-46` tie
   `COV_CO_TRAVEL` to rung 0 with `COV_DROP` in both orders — "RETIRED 2026-11-28: never
   served; a stale cached 10 can never win a cell." The served `rungs` carries `"10":0` by
   derivation (§3.1), so every client ranking from the payload places 10 at DROP's rung: a stale
   10 can never outrank a heard cell, on any surface.
2. **Live data never carries 10 (fact, verified).** `COV_CO_TRAVEL` has zero write sites in
   serving code (`db.py:34` defines it; `coverage.py:25` imports it only). Both served paths map
   every wire dot kind into {0,1,5,6,8,9}: PINK→`COV_DROP` (`dot_cells.py:75`),
   pink/unknown→rank 0 (`hot_cache.py:94`). The observation-sourced path that once served status
   10 is retired from serving (`coverage.py:777-783`, OPTION-B 2026-12-04). Gregory's ruling
   2026-11-28 stands: "co-travel is DOT evidence ONLY, never a cell" (app.js:1142-1145).
3. **Client fallback/defaults align to the tombstone** (cleanup items inside the follow-up
   tasks):
   - Web `app.js:160` hard-coded default `CELL_RANK` carries `10: 1` (used pre-fetch and on
     fetch failure, app.js:1089 `.catch(() => {})`) → correct to `10: 0` and fix the adjacent
     comment.
   - Android `Ladder.kt:21-23` comment claims 10 "sits at rank 1 — just above DROP … Mirrors
     the live `/api/ladder` order" — that conflates the client-side index with the server rung
     (the server ties 10 at 0). Fix the comment; add a `rungs` mirror (including `10:0`) to
     `Ladder.DEFAULT`.
   - iOS has no hard-coded default (`SurveyController.swift:195` `ladderOrder = []`; a cold
     start ranks everything 0 = DROP's rung) — already consistent, no change needed.

**Parity gap noted during verification (for t_6343ee93):** Android's rank path ranks every
served cell — `SurveyForegroundService.kt:515-521` carries no co-travel filter, unlike web
(`app.js:1165` `fillCells` filter) and iOS (`SurveyController.swift:1529` skip). Harmless today
(dot-sourced co-travel-only cells are status DROP with `sample_count ≥ 1`, so the
`isCoTravelOnly` belt never fires), and the rung ruling makes it moot for ranking; the paint-path
filters stay as they are.

## 5. Files each surface must touch

### Server — wardriving-dev (task t_54369acc)
- `wardriving/ladder.py` — `as_payload()`: add the derived `rungs` (§3.1); module docstring:
  state the tie contract (rungs = promotion truth incl. ties; order = display projection; equal
  rungs never promote via `best()`).
- `wardriving/app.py` — `ladder_meta()` docstring (app.py:1350-1358): mention `rungs`. No code
  change (the handler passes `as_payload()` through).
- `tests/test_ladder.py`, `tests/test_ladder_shipping.py` — assert the `rungs` payload shape and
  tie values (`rungs[10]==rungs[0]`; `rungs[3]==rungs[2]==rungs[6]==rungs[7]`).
- `tests/test_legend_rainbow.py:81` — **shape-pinning assertion**
  `set(payload) == {"name", "order", "green_set"}` will fail on the new key; update it
  deliberately to include `"rungs"` (the test's display-axis guard `order != DISPLAY` stays).

### Web — wardriving-dev (task t_3ad9cf07)
- `wardriving/static/client/app.js` — `applyLadder()` (:163-174): build `CELL_RANK` from
  `p.rungs` when present, falling back to the order-index derivation when absent; correct the
  hard-coded default (:160) `10:1`→`10:0` + comment (§4.3). `cellRank()` (:162) unchanged (reads
  `CELL_RANK`). Legend (:3318) untouched — display.
- `tests/test_smart_backoff.py` — the harness fixture (:33) already encodes rung semantics
  (`{0:0, 3:1, 2:1, 6:1, 7:1, 5:2, 1:3}` — four-way tie at 1): add the explicit tie-no-progress
  test through `applyLadder`/`cellRank` (feed DEAD→TX→DISC; assert the ramp is NOT reset).
- `tests/test_smart_ping_decision.py` family — tie-no-progress at the decision level.

### Android — wardriving-native (task t_6343ee93)
- `core/src/main/kotlin/org/wardriving/core/SmartBackoff.kt` — `LadderOrder` (:146-156): add an
  optional `rungs: Map<Int,Int>`; `rankOf` prefers rungs, falls back to `indexOf`.
- `core/src/main/kotlin/org/wardriving/core/net/Ladder.kt` — `DEFAULT` (:25-29): add the rungs
  mirror of green_top `_RANKS` (incl. `10:0`); fix the :21-23 comment (§4.3).
- `android/src/main/kotlin/org/wardriving/android/ServerApi.kt` — `fetchLadder()` (:90-101):
  parse the `rungs` JSON object → pass to `Ladder.fromJson`.
- `ios/shared/src/commonMain/kotlin/org/wardriving/shared/SmartBackoff.kt` — mirror the
  `LadderOrder` change (duplicate of the core file; currently identical except package+comments
  — keep in sync).
- Tests: `core/src/test/kotlin/org/wardriving/core/SmartBackoffTest.kt` (tie-no-progress),
  `core/src/test/kotlin/org/wardriving/core/net/NetCoreTest.kt` (`fromJson` with rungs).

### iOS — wardriving-native (task t_210b2720)
- `ios/ServerClient.swift` — `Ladder` struct (:163-167): add `rungs: [String:Int]?`.
- `ios/SurveyController.swift` — store the rung map at fetch (:1720-1723); replace the
  `firstIndex` rank derivation (:1530) with a rung lookup, falling back to `firstIndex` when
  absent/status missing; the display feed (:861 `cellRank: row?.rank`) inherits the corrected
  rank automatically.
- `ios/shared/.../RadioBridge.kt` — **no change required** (verify only): it holds a
  `LadderOrder` (:85) but derives no rank from it — ranks arrive from Swift via `GridRowInput`
  (:675, :762).

### Verification (task t_c62ca8b5)
- Cross-surface tie-no-progress on the same fixture ladder: web harness + Kotlin
  `SmartBackoffTest` + iOS (Swift test where a harness exists, else the documented manual repro
  from t_210b2720).
- CO_TRAVEL consistency: `rungs["10"]==rungs["0"]` on the wire; web/Android defaults rank 10 at
  0; iOS cold-start 0.
- `order`/legend unchanged: the `test_legend_rainbow.py` display-axis guard stays green.

## 6. Verification performed (evidence, 2026-12-18)

- `ladder.order()` / `_RANKS` computed from source (the server is not running on this machine;
  the computation is deterministic): green_top order [0, 10, 3, 2, 6, 7, 5, 9, 8, 1] — matches
  the live value recorded in t_d8f0674a / t_96808476; teal_top [0, 10, 3, 2, 6, 7, 5, 9, 1, 8].
  green_top rungs {0:0, 10:0, 3:1, 2:1, 6:1, 7:1, 5:2, 9:3, 8:4, 1:5}.
- `best()` tie semantics verified by execution: `best(3,2)==3`, `best(0,10)==0` (equal rungs →
  first argument → no promotion), `best(2,5)==5` (true promotion); `rank(10)==rank(0)==0`.
  Promotion call site: coverage.py:751 `best(prev_status, status)`.
- Served-set closure: /api/grid → hot-cache `query_cells` (app.py:1431-1434) or `grid_replay` →
  `compute_dot_cells` (app.py:1436-1443; coverage.py:876-877); tiles use `grid_replay`
  (tiles.py:94). `dot_cells.DOT_KIND_BY_COLOR` (:65-76) and `hot_cache.dot_rung` (:63-94) map
  every wire kind into {0,1,5,6,8,9}. No served path emits 2/3/7/10.
- Client rank derivations: web app.js:166; Android SmartBackoff.kt:151-154 (+ GridCell.kt:73);
  iOS SurveyController.swift:1530. Backoff consumers: web app.js:201-227; Kotlin
  SmartBackoff.kt:75-102.
- Caveats (out of scope, recorded for accuracy):
  - The popup detail path (/api/grid/cell → `cell_detail` → `classify`, coverage.py:165+) can
    still return COV_TX for display — it never enters rank comparisons.
  - The web legend still lists `Gray: 3` / `Pink: 10` entries (app.js:3318) — display vestiges
    of statuses the dot-sourced grid can no longer produce; `order`/legend are unchanged by this
    decision.
  - Live /api/ladder was not curl-able from this machine (no wardriving server process here);
    order/rungs were verified by deterministic computation from `_RANKS` and cross-checked
    against the live value recorded on the parent card.

## 7. If sign-off is declined (option (b) fallback)

Document index semantics as intentional: a contract note in the `ladder.py` docstring ("order is
the only client contract: display order = rank order; ties in _RANKS are a server-internal
promotion detail and are never served as orderable transitions"), the `Ladder.kt:21-23` comment
fix, and a reworded `/api/ladder` docstring promise (app.py:1354-1355). No code change, no API
change, no sign-off needed. Accepted consequences under (b): the CO_TRAVEL ruling degrades to
"never consulted by any surface" (true for live data; stale-cache rows carrying status 10 keep
ranking above DROP at index 1 on all three clients, inconsistent with the server's rung-0
tombstone), and client "progress" stays index-based, diverging from `best()` promotion
semantics whenever tied statuses become servable again.

---
*Decision memo for t_6fd16149 — committed under wardriving-dev docs/ and attached to the kanban
card. Decision awaits Gregory's sign-off before any implementation task proceeds.*