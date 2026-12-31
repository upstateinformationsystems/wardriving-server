# Route Planner web app (`/plan/`)

Server-side, **deterministic** cell-collection route optimizer with a web UI.
Plans a driving loop — start → target → back home — that surveys the most
**uncollected** grid cells (cells absent from the served map) while staying
within a configurable budget over the ideal round-trip distance. Shows the
planned loop, every target cell and the waypoints on a map, and hands off a
Google-Maps-compatible **loop** link (origin == destination == start), plus an
Apple Maps loop link in the same unified format.

The algorithm is a library port of the validated `cell_route.py` utility
(same search phases, same proven defaults). Cell math is imported from
`wardriving/coverage.py`, so planner keys and drawn polygons land exactly
where the served map puts them — no drift.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/plan/` | The web app (single static page). |
| POST | `/api/route/plan` | Queue a plan. Body: `{"origin", "destination", "budget_pct"}`. Returns `202 {job_id, state, deduped}`. |
| GET | `/api/route/plan/<job_id>` | Job status: `{state: queued\|running\|done\|error, progress, result, error}`. |

Validation: `origin` and `destination` are required (≤200 chars; address
string or `"lat,lon"`); `budget_pct` must be a number 0..50 (default 10).
Invalid input → 400 **before** a job is created. Queue at capacity → 429.

## UI

- **Starting location** — free text, or 📍 *Use my location*
  (`navigator.geolocation`; needs a secure context — HTTPS or localhost —
  and fills the field as `lat,lon`).
- **Target location** — free text.
- **Allowed over ideal** — slider 0..50 %, default 10 %. Budget =
  ideal round trip × (1 + pct/100).
- Result: miles, % of ideal, within-budget verdict, new-cell count, major
  roads, waypoints, and a MapLibre preview (vendored, same tilesets as
  `landing.html`) drawing the route line, the **cells to survey** (cyan
  polygons), waypoints, start/finish and target. Click any element for a
  popup. The big button opens the loop in Google Maps; a second button opens
  the same loop in Apple Maps.
- Budget verdict is on **measured** distance: the search gates candidates
  on the OSRM `/table` leg-sum estimate, then the winner is rescored on
  real `/route` geometry. If that measurement exceeds the cap, the
  planner re-gates — rescoring the top-5 feasible candidates on real
  geometry, then falling back to the rescored ideal loop, and only if no
  candidate measures within budget returning the measured-minimum
  candidate with an honest `within_budget: False`. Reported miles always
  match the delivered route's real geometry.
- Last inputs are remembered in `localStorage` under the app's own
  `wardriving-plan` key (never touches client-app keys).
- Mount-prefix aware: works at `/plan/` directly and behind a reverse-proxy
  prefix (`/<prefix>/plan/`).

## Hand-off links: Google + Apple Maps

The result payload carries both `google_maps_url` and `apple_maps_url`,
built from the same winning `pts` (waypoints = `pts[1:-1]`, in order).
The Apple link uses Apple's unified Maps URL format
(https://developer.apple.com/documentation/mapkit/unified-map-urls):

```
https://maps.apple.com/directions?source=<lat,lon>&destination=<lat,lon>&waypoint=<lat,lon>&...&mode=driving
```

`source` == `destination` (the origin coordinates, `%.6f,%.6f`,
percent-encoded) and `waypoint=` is repeated once per detour/destination
point; with no mid points, no `waypoint=` parameters are emitted. The
unified format's repeated-`waypoint` support is what makes a full-fidelity
loop link possible (the legacy `maps.apple.com/dir?saddr=&daddr=` scheme
has no waypoint support). Availability: iOS 18.4+, macOS 15.4+, watchOS
11.4+ — on older Apple devices the unified URL may not render the route.
The UI hides the Apple Maps button when `apple_maps_url` is absent
(pre-change cached results).

## Search performance: one /table call, then pure arithmetic

After geocoding and building the corridor pool, the planner makes **one**
OSRM `/table/v1/driving?annotations=distance,duration` call over
`[origin, destination] + pool` (≤62 points) and scores every candidate loop
(pairing, shrink, hill-climb) as arithmetic on that leg-distance matrix —
**zero network during search**. Only the winning loop is fetched via
`/route` (geometry + road names: 2 calls). Cold plans went from 454s
(68 `/route` calls) to ~2s wall-clock against the public OSRM demo.
Unreachable legs return `null` in the table and reject the candidate.
The `/table` URL is built from the same server-side `self.base` as
`/route`, so a self-hosted OSRM base works unchanged. See
`gates/plan-table-matrix.md`.

## Self-hosted OSRM (local, operator-configured)

The OSRM base URL is operator-controlled via the process env var
`WARD_OSRM_URL` (systemd unit `Environment=`), read by
`routeplanner.osrm_base_from_env()`. Unset → the public demo router
(`https://router.project-osrm.org`); set → every OSRM call (`/route`
and `/table`) uses it. Request input never carries a base URL, so the
SSRF posture is unchanged. The DEV unit (:8010) points at a local
`osrm/osrm-backend` container serving a Buffalo-clipped Geofabrik
extract on `127.0.0.1:5000` (see `docs/OSRM_SELF_HOSTED.md` and
`scripts/osrm-refresh.sh`). With the local OSRM, a cold plan measured
**0.92 s** (1 `/table` + 2 `/route`, `cached: False`) vs 2.2 s against
the public demo and 454 s before the `/table` matrix. The OSRM
response cache keys include the base URL, so switching bases never
serves another server's cached responses. PROD units are not yet
repointed — that promotion is human-gated.

## Determinism & caches

No randomness; every tie-break is a fixed sort key. Three disk caches under
`cache/routeplanner/` (gitignored; override with `WARD_ROUTE_CACHE`):

1. `geocode_cache.json` — US Census geocoder answers.
2. `osrm_cache.json` — every OSRM route response (paced, call-capped).
3. `results/<sha>.json` — **whole-result cache** keyed by
   (inputs + budget + cell size + OSRM base + search params + the full
   collected-cell set). Identical inputs against an identical served map
   reproduce the identical route instantly; the UI flags these runs
   *result cache hit*.

Because the collected set is live server state, "new cells" drift as dots
arrive — re-plan right before driving for a current answer.

## Concurrency & security notes

- A single `PlanJobs` worker (in-memory, per process) means **at most one
  plan hits the external routers at a time, server-wide**; identical
  queued/running requests dedupe to the same job id; the queue is capped
  (`max_queued=8`, then 429).
- The OSRM base URL and geocoder are **fixed server-side** — request input
  never controls an outbound URL (no SSRF surface). Inputs are length-
  capped and validated before any job exists.
- The endpoint is public and compute-only like `/api/grid`; the only side
  effects are the disk caches above.
- Jobs live only as long as the process (restart = queue cleared; results
  survive via the whole-result cache).

## CLI (ops)

The module doubles as a CLI against a running server:

```bash
PYTHONPATH= .venv/bin/python -m wardriving.routeplanner \
  "65 Pearl St, Buffalo, NY" \
  "1020 Humboldt Pkwy, Buffalo, NY" \
  --budget 10 --server http://127.0.0.1:8000 --out /tmp/plan.json
```

## Tests

`tests/test_route_planner.py` — headless and OFFLINE: FakeRouter (straight-
line synthetic), fake geocoder, explicit collected sets. Covers cell-math
parity with `coverage.py`, result shape/budget gate, determinism, whole-
result cache short-circuit, all-collected edge case, lat/lon inputs,
PlanJobs lifecycle (done/error/dedupe/queue cap) and the API contract
(page, validation, stubbed flow). Live verification lives in the evidence
gates: `gates/route-planner-web.md` (G5–G7, G10).