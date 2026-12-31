# Recon observer: promote the DOT, never add one (v155)

Status: IN BUILD — dev-first, gate-ledgered. 2026-10-24 (user spec).

## The model (Gregory, 2026-10-24 — authoritative)
One wardriving channel RF event, two independent facts:

1. **Node A transmits** a `0|lat|lon` survey ping. When the server RF ear hears
   it (or A's app reports its own poll), that creates **A's dot** — an
   observation at A's coordinates (the fact).
2. **Node B (a recon/observer) receives** A's ping on RF. B is also a wardriver
   with a locked fix, so like ANY received traffic B generates **B's own dot at
   B's GPS** (purple "heard here", via `onHeard` — already live). Over the
   internet B also tells the server that fact: *"I received A's `0|lat|lon` on
   the Wardriving channel (pkt=...)".*

**The server then:**
- records the recon relay as a first-class observation — **retaining who
  observed** (`listener_node`=B, `obs_lat/obs_lon`=B's seen pos, `pkt_id`,
  `observer_role`) — the FACT, not just an outcome;
- **promotes A's existing dot** upward toward **TEAL → YELLOW** — only if those
  rungs are higher than the dot's current rank, and **never below and never
  new** (the relay does NOT create a dot/observation at A's foreign coords);
- classifies the tier from **BOTH parties' mobility**:
  - TEAL if A or B held a fixed spot; YELLOW if both were moving/unknown;
    BIDIR is unreachable via recon (needs the server's own RF ack);
- **notifies A's client over WS** ("your ping is now observer-confirmed") so
  A's dot updates live;
- lets the **cell recompute from dots** (`grid_replay`) — DOT is the fact,
  CELL is the top-dot summary. No cell is written directly.

## Invariants
- DOT = fact; CELL = summary of the top dot in that cell.
- Recon adds **no new dot** — it only raises an existing A-dot's rank.
- **Foreign coordinates never fabricate a dot/cell.** Only A's own (or B's own
  heard-at-B) positions are dots.
- Server **retains who observed** on every relay (B identity + position + pkt).

## Data model
`observations` already carries the full fact: `actor_node`(=A),
`listener_node`(=B), `obs_lat/obs_lon`(=B's pos), `pkt_id`, `observer_role`,
`src='obs'`. No schema change.

**Nothing is stored per cell — everything is per observation.** The recon relay
is an observation row (the fact, with full who-observed identity). The cell is
always a *recomputed summary* of the observations in it (`grid_replay`); it
derives teal/yellow from the observer/recon observation rows present at render
time. There is no `grid_cells` write for recon, no per-cell flag persisted.
(Gregory, 2026-10-24: "Nothing is stored per cell. But per observation.")

## Code changes (server)
1. `coverage.grid_replay` / `classify`: when a cell contains an observer/recon
   row (`src='obs'` or `observer_role in ('recon','observer')`) that confirms
   an existing dot tier, promote the cell to **max(cell_status, teal/yellow)**
   per mobility. Emit teal/yellow (status 8/9) from replay.
2. `coverage.add_observer_observation` → re-scope to **promote-only**: never
   upsert a new cell when none exists; no new dot for foreign coords; still
   persist the relay observation with full observer identity.
3. `app.py` observer block: after recording + promoting, publish a WS event to
   **A** (`actor_node`) so A's client can advance its dot. Keep the flood guard.

## Code changes (client)
4. WS handler: on the observer/recon-confirm event targeting `myNodeNum`,
   mark the matching dot teal/yellow (in addition to existing green path).
5. (Recon forwarding already sends the relay with full identity — verify only.)

## Tests
- `test_observer.py` (or new): relay persist who-observed; promote-only (no
  cell when none exists); teal when either stationary / yellow when both move;
  never BIDIR; no dot at foreign coords; WS notify carries A + observer id.
- Full suite green (current baseline 516 passed / 31 skipped / 1 pre-existing
  test_tiles 404).

## GATES (evidence file: GATES.recon-dot.evidence.md)
## Co-travel detection (v158, 2026-10-24)

**Problem:** two wardrivers traveling together is a self-fulfilling prophecy —
B hears A everywhere because B rides in A's backpack, so B's recon/heard
confirmations fake yellow/teal/purple coverage along the whole shared route.

**New rung `CO_TRAVEL` (status 10, pink).** When a dot's coverage evidence
traces to a co-traveling partner, the dot is demoted to the skip-like
`CO_TRAVEL` rung:
- **`client_heard` (purple/cyan) dot** whose `heard_from` node is a co-travel
  partner → excluded from the cell's coverage (never paints purple/DISC), the
  cell reverts to its true winning colour from the *other* dots, and the dot is
  exposed (`co_travel`/`co_travel_dots`) so the client paints it pink.
- **recon promotion (yellow/teal)** whose observed↔observer pair co-travels →
  suppressed (cell keeps its honest pre-recon colour; never self-fulfilling).
- A cell whose **only** dots are co-travel renders pink `CO_TRAVEL` (never a
  faked coverage colour).

**Detector (option A — spatial + temporal correlation):** two nodes co-travel
when, over the recent 2h window, ≥70% of their time-aligned (≤5 min) own-GPS
fix pairs sit within 600 m — i.e. they usually share the same place at the same
time and both have enough fixes to say so. Fail-closed: self-pairs, or either
node with a sparse/unknown history, are never flagged. Reuses
`CoverageEngine.party_positions` so a node that doesn't report its own spot
can't be adjudicated.

**Evidence source:** the client now records `heard_from` (the foreign node
whose RF traffic caused each purple/cyan heard-dot) — without that identity,
co-travel was undetectable from the client data.
