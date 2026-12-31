# Wardriving — Gamification design notes (2026-10-17)

Status: working design document (DEV tree). Links to kanban task `t_ed23c7d6`
(Gamification / prominent leaderboard + boundaries·theming·ranks·power-ups).

## Design floor (non-negotiable)
EVERY gamification element is built on **real observed dot-facts** (cells the client first
mapped, RF the observer/watcher actually heard) — never on synthetic control. No paid/boosted
power-ups, no global multi-region ranked ladder (analysis explicitly recommends against both
for a small self-hosted mesh). Otherwise the "mayor" / leaderboard trust model is poisoned.

## Buckets (independently shippable, from t_ed23c7d6)
1. **Prominent leaderboard + time-bucketed stats** — daily/weekly/monthly/all-time boards for
   clients (wardrivers) **and observers/watchers**; first-class client view not buried.
   Reuses ts-bucketed observations.
2. **Political-boundary first-discovery + "mayor"** — map obs/cells onto townships/counties
   (OSM admin boundaries); first-explore / first-observe notify the wardriver in-app;
   "four-square mayor" (most cells inside an admin area) contested on gains.
3. **Theming engine** — client-only skins: Battleship, Age of Empires, World of Warcraft,
   SimCity + proposed others.
4. **Military-rank progression** on the all-time board — cumulative cells+observations mapped
   to a rank ladder; ranks gate cosmetics, not power.
5. **Event/rank-focused "power-ups"** — opt-in, spoof-resistant, docked to real mapped cells
   (e.g. temporary "control" flag over a cell you legitimately mapped vs the incumbent mayor).

## Proposed theming roster
- Battleship (5x5 grid motifs, peg/miss/hit language)
- Age of Empires (tech-tree ranks, town maps, wonder-badge cells)
- World of Warcraft (factions, zone discovery, raid-style objectives)
- SimCity (city sim stats, zone colours, "Simile" growth read-outs)
- Plus (proposed in brainstorm): Post-Apoc/Storm; Mining & Paydirt (claims!); Kenku/Radio-ether
  (magic-radio flavour); Stargate/MAY (gate addresses as cells); Grand-Fleet (naval hexes);
  Sci-Fi HUD; Karaoke/party skins.

## Brainstorm (full idea set, 2026-10-17) — grouped by incentive
### Exploration / progression
- **Expeditions & logs** — auto-bundle each drive as a named venture with route, cells,
  firsts, shareable summary card; map-as-log, not just stats.
- **Hex-claim streaks** — contiguous-cell "regions" you hold (separate, harder leaderboard
  rewarding map shape not volume).
- **First-light badge set** — dawn/dusk/midnight / weather-condition firsts.

### Social / rivalry (best engagement-per-effort)
- **Local territory rivalries** — mayor-vs-mayor of adjacent townships; closest-neighbour
  cell-battles between two named wardrivers. Pure garnish on real data.
- **Scavenger / beacon hunts** — admin plants a "be first to map cell X this week" objective;
  lightweight, no rank changes.

### Retention / rhythm
- **Weekly reset micro-goals + season framing** — season start dates with a theme so all-time
  stays, weekly gives newcomers a winnable category tomorrow.
- **Comeback / lapsed-rider revival** — "welcome back — your [township] mayor seat is
  contested by X" prompt on a returning mapper.

### Rank / power by tiers (pairs with military rank)
- **Rank unlocks cosmetics, not power** — general → exclusive map icon/skin, custom call-sign.
- **Duration-capable observer/watcher rank** — separate ladder for reliable listeners
  ("RF ear" / sentry rank), distinct from mappers (ties to the observer enable + rename work).

### Data-science flourishes (cheap, high wow)
- **Personal knowledge-graph / signal-calibrator streak** — feed the model a consistent label
  (e.g. the new antenna-type the client now reports) to earn a "calibrator" badge / per-antenna
  calibration. (Hooks directly onto the antenna-switch feature shipped v147.)
- **Replay crumb-trail** — animated per-session ego replay of your dots, shareable.

### Deliberately excluded (anti-patterns)
- Global multi-region ranked ladder (hostile for small self-hosted mesh).
- Paid / boosted power-ups (breaks the honest-measure floor).

## Sequencing recommendation (from t_ed23c7d6)
1 (S–M) → 4 (S) → 2 (M, needs boundary data) → 3 (M, client-only) → 5 (L, hardest to keep honest).

## Prerequisite (current build)
Before scoring runs, enable the client's observer/radio-watch functionality BY DEFAULT (today
it is opt-in `?observer=1`, BENCH-TEST ONLY) and brand-rename the observer role to a
Wardriving-aligned name (user chose: SENTRY). This also powers the "watcher/sentry" ladder
bucket and the observer leaderboards.