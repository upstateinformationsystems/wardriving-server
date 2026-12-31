# Cell color semantics (current) + test cases

Current code in wardriving-server. Colors = the "status" overlay (the default);
the "effective" overlay replaces color with a red→green (or red→blue) gradient
by `quality` (0–3). Default palette below.

## ══ PROPOSED color semantics (per user, 2026-09-07)t═
User-defined model (highest-confidence wins when a cell qualifies for multiple):
- 🔴 **red** = unconfirmed / dropped (nothing confirmed it). A failed send with
  no hope to upgrade until the cell is genuinely revisited.

- 🟣 **purple** = the CLIENT node heard **any valid inbound incidental traffic** at
  that location — channel messages, a DM to it, telemetry from other nodesand
  e.g. any decoded FromRadio packet there. Capability already exists (client decodes
  all FromRadio.) — a report carries the flag `heard_traffic`/`heard`..
- 🔵 **cyan** =the client SENT a packet on the wardriving channel and **got the ack**
   (2-way, strongest client-side proof.. Requires NEW ability: send with want_ack +
  catch the ack over BLE (research in progress)).
- 🟢 **green** = a server/listener node heard the node's RF traffic there (already
   implemented via bd53f2c.. Equivalent to the reference RX.
- **Priority when multiple:** green > cyan > purple > red. Server/ack are "confirmed",
  purple is "traffic present", red = none.

This replaces the old categorical statuses (BIDIR/TX/DEAD/DROP) as THE client-facing cell
fill color. (Status may still be computed internally.)

## ══ OLD status semantics (current, for reference/back-compat)t═

| Color | Status | Meaning | Server sets when |
|---|---|---|---|
| 🔴 `#bd2130` | DROP (0) | nothing heard / dropped | A web-report (`src=app`) lands with NO confirming listener in-window, OR a bad/no-signal sample. **This is the "unconfirmed" state.** A client poll-timeout (reaped dot, POSTed with `note:"poll-timeout"`) lands here — so red cells now exist wherever red dots are. |
| ⬜ grey `#6c757d` | DEAD (3) | heard but not re-broadcast | |
| 🟣 `#6f42c1` (DISC=6) | node discovered / client heard traffic, no ack | |
| 🟠 `#fd7e14` | TX (2) | sent into mesh, not confirmed back | web report but no RF confirmation of the actor |
| 🔵 `#17a2b8` | RX (5) | **one leg proven** | server RF ear heard it (no matched ack), OR client got an ack (no RF). One listener is enough — the old ≥2 bar is dropped (user Q4: smart routing suppresses duplicate retransmissions, a second ear adds nothing). |
| 🟢 `#1e7e34` | BIDIR (1) | **bidirectional path PROVEN** | client sent its poll AND an ack landed AND the server RF ear heard the traffic (RF + ack). This is the top rung; the old "≥2 distinct listeners" bar is retired. |

Opacity is a **time function** (user 2026-10-11, shipped): full opacity (1.0)
for 30 days after a cell's last report, then a linear decay over the *next*
30 days to a **10% floor** — never 0, never dropped from the map. The server
computes it (`coverage.cell_opacity`) and `/api/grid` carries an `opacity`
field on every row; the client fills with `["coalesce",["get","opacity"],0.10]`.
The map and the smart-pinger agree by construction (both read `last_proven_ts`).

## ══ Observer tiers (teal / yellow) — the two-party rule (2026-10-06)

Every **wardriver is also an observer**, so an observer-sourced observation has
TWO parties: the **observer** (who forwarded it) and the **observed** (who
reported it). The server infers each party's mobility from its own recent fixes
(≥3 fixes within ~450 m over ~15 min ⇒ parked; fewer ⇒ unknown, treated as
moving).

| Color | Status | Meaning | Set when |
|---|---|---|---|
| 🟨 yellow `#fadb14` | OBS_YELLOW (9) | observer-confirmed but transient — use caution | **BOTH** parties moving (or unproven ⇒ unknown) |
| 🟩 teal `#0d9488` | OBS_TEAL (8) | observer-confirmed; a network member is parked there — **PROVEN** (skip) | **EITHER** party held a fixed spot |

- Yellow is the same technical promotion over cyan, painted as **caution**: a
  mover↔mover encounter is transient — neither node is likely to still be there
  to relay traffic later, so the cell should not be relied on.
- Teal is a **promotion over cyan AND yellow** and, with green, is the **proven set**
  (`green_set = {BIDIR, OBS_TEAL}`, served via `/api/ladder`): teal/green cells
  let the smart-pinger rest (black dot); cyan (merely "heard") keeps probing.
  Teal means at least one party was provably parked — a stronger claim than
  yellow's transient pair.
- **Unknown mobility ⇒ moving ⇒ yellow** (conservative: an unproven pair never
  gets the benefit of teal).
- **server-heard still wins** → GREEN (BIDIR); an observer tier never demotes it.
- Both dots of an observation (the `observed` location and the `observed_from`
  location) carry the same tier colour.

## How `effective` (quality 0–3) maps
- BIDIR=3 · RX/DISC=2 · TX/DEAD=1 · DROP=0
- +1 if sample_count ≥5 (or ≥2 for RX), −1 if stale (older than retention_hours),
  floor 0 / cap 3. Used by the "effective" overlay gradient and the minq filter.

## Timers / how a color changes over time

- **hysteresis = 3** (miss_streak): once a cell is *proven* (RX/BIDIR), a single
  bad sample does NOT downgrade it. It accumulates `miss_streak`; only after **3
  consecutive bad samples** does it finally degrade to the new lower status.
  Any good sample resets the streak. → So a proven (blue/green) cell **holds its
  color through up to 2 transient misses**, then drops.
- **retention_hours = 24** (default): an *unproven* cell is pruned (removed) when
  it hasn't been updated in 24h. **proven_retention_hours = 7×** = 168h (7 days):
  a proven cell survives idle for 7 days before prune.
- **staleness (−1 quality):** if `now − last_ts > retention_hours`, `_cell_quality`
  subtracts 1 → in the `effective` overlay a stale cell scores one step lower
  (fades toward red).

So concretely: a cell's color does **not** tick down minute-by-minute — it stays
its status color until (a) a bad sample and 3 misses downgrade it, or (b) it's
pruned after 24h (unproven) / 7d (proven) with no new data.

## Test cases (to propose/validate)

**Case A — fresh unconfirmed web-report (what you saw)**
- Action: `POST /api/report` at a cell with `src=app`, no RF hearing within 30 s.
- Cell: `status=DROP` → 🔴 red, quality 0, sample_count 1 → low opacity (faint).
- Over time: stays red. If no more data → pruned after **24 h**. Never turns
  blue/green on its own (needs a confirming observation to revisit the cell).

**Case B — server RF-hears the node at that cell (the fix path)**
- Action: RF POSITION_APP arrives with server as listener at that position.
- Cell becomes `RX` → 🔵 cyan, quality 2. Opacity = sample heat.
- Over time: blue. A transient miss won't drop it (hysteresis 3). If it goes
  silent >24h it fades in `effective` (quality −1); if it stays silent 24h as an
  unproven... note RX is proven → survives **7 days** before prune. Needs a real
  re-hear to keep getting blue; a new unconfirmed report alone would age it.

**Case C — two listeners → BIDIR**
- Requires ≥2 distinct listener_nodes (server + another node) hearing the actor.
- Cell → `BIDIR` green, quality 3 (highest opacity). Same 7-day proven retention.

**Case D — repeated visits**
- Each confirming observation resets the streak, bumps sample_count → opacity
  rises; `effective` can reach 3 (sample ≥5) → solid green/cyan at minq filter.

## Open question for the "per-ping blend" (effective mean)
The reference computes a cell's `effective` as the MEAN over *every ping* in the cell
(BIDIR=3, TX/RX/DISC=2, DEAD=1, DROP=0), and exposes `status_mask` of all pings
present. Ours is a single-status-based quality, so a cell with 1 BIDIR + 9 DROP
pings currently shows quality 3 (green), whereas the reference mean would be
~(3×1 + 0×9)/10 = 0.3 → mostly red. That's the real alignment decision we haven't
taken yet — it changes the gradient to a true signal-mix rather than best-status.
This doc is written first so we know exactly what we're changing.

## ══ OPEN — 100 m vs 300 m grid consistency (2026-10-07, user) — DO NOT FIX YET

**User model (to implement later for consistency):**
- **100 m precision observations define how the map is FILLED** — the ground-truth
  detail level.
- The **300 m map display is only a VIEW** on that data: a 300 m cell aggregates the
  status of all **3×3 = 9** of its child 100 m cells, and **displays at the TOP of the
  ladder across its children** — if *any one* 100 m child is green, the 300 m parent
  must display green (top of ladder for any of its children).
- **Consistency requirement:** a block must never read *clear* at 300 m while still
  partly filled at 100 m **for the same GPS course**. In the user's words: "I should
  never see a clear block at 300 m and not fully clear in the same course at 100 m."

**Current reality (why this is open):** the server grid is **100% 300 m** today —
`DEFAULT_CELL_SIZE_M = 300`, every `grid_cells` row has `cell_size = 300`, and
`/api/grid` returns 300 — so there is **no 100 m base layer** and no parent/child
aggregation to enforce the rule above.

**Work needed (later):** decide the 100 m base grid (observation keying) + a 300 m
aggregate view (max status over children), and make the surgical clear/verify tooling
(`scripts/bench_clear_cells.py`) operate consistently at both granularities. Related:
parked decision item kanban `t_6b355289` ("green/proven" definition + freshness).

## Ladder order is configurable — `WARD_LADDER` (2026-10-07)

The rung order is no longer hard-coded. `wardriving/ladder.py` is the single
source of truth; the client reads it from `GET /api/ladder` and ranks/colours
cells with it:

- `WARD_LADDER=green_top` (default, shipping) — `… < RX < YELLOW < TEAL < GREEN`
- `WARD_LADDER=teal_top` (bench) — `… < RX < YELLOW < GREEN < TEAL`

Promotion is **monotone** (rank-max): a cell's next status is
`best(previous, candidate)`, so it only ever climbs the active order and is
never demoted. Under `teal_top` a server-heard observation no longer overwrites a
TEAL cell, so the same cell can be cycled through the whole ladder repeatedly
with a config change only — no clearing of `grid_cells`. Colours never change;
only the relative order does.