# Security Policy

## Reporting a vulnerability

Please report security issues **privately** — do not open a public issue for a
suspected vulnerability.

- Email: hello@upstateinformationsystems.com (subject: `[wardriving security]`)
- Include: affected version/commit, a description, and a minimal reproduction if
  possible.

You can expect an acknowledgement within a few days. This is a self-hosted
hobby project maintained in spare time, so please allow reasonable time for a
fix before any public disclosure.

## Supported versions

Only the latest `main` is supported.

## Deployment assumptions (important)

This server is designed for a **private / tailnet deployment**, not the open
internet. If you expose it publicly, review these first:

- **Authentication.** Write and admin endpoints require an API key
  (`X-API-Key`), where the admin key is the `WARD_SECRET` environment variable.
  `WARD_SECRET` must be set outside the repo (e.g. a systemd unit or secret
  manager) and never committed.
- **Open registration.** `POST /api/register` issues a client key with **no
  invite required** by default. That is fine on a trusted tailnet; for a public
  deployment, set `WARD_INVITE_CODE` to arm the global invite gate (requests
  must then carry a matching `X-Invite` header), gate issuance behind per-use
  invites (the invite path already exists), or disable registration.
- **Read exposure.** GET endpoints are open by default. Set `WARD_AUTH_READ=1`
  to require a key on reads as well.
- **Reverse proxy.** The built-in rate limiter trusts `X-Forwarded-For` when no
  API key is presented. Only run behind a proxy you control, and have the proxy
  strip/overwrite client-supplied `X-Forwarded-For`.

## Secrets

Never commit API keys, `WARD_SECRET`, TLS private keys, or database files —
they are covered by `.gitignore`. If a secret ever reaches git history, rotate
it **first**, then remove it from history.

---

# Security review 2026-11-13 (weekly baseline — automated review agent)

## Threat model

| Attacker | Can | Cannot |
|---|---|---|
| Drive-by anonymous | read every GET/WS event; register a client key; POST reports with that key | write endpoints without a key; the host |
| Hostile client with its own key | poison coverage stats within the bounds below; flood endpoints | forge attribution (server binds the authenticated `client_id`), forge an RF hearing (`src="rf"` is in-process-only since this review), bypass body/queue/row bounds |
| Hostile radio node broadcasting spoofed MeshPackets | claim false positions on air (inherent amateur-radio trust model) | mint green cells via HTTP — a green tier needs a real server-ear reception; redelivery + observer flood guards bound replay amplification |
| Malicious APK installer | **OUT OF SCOPE** (user-approved installs; APKs hash-verified against the manifest) | — |

## Findings (fixes on branch `security/review-2026-11-13`)

| # | Severity | Location | Finding | Status |
|---|---|---|---|---|
| SEC-1 | High | `/api/report` | Client-asserted `src:"rf"` was honored: fabricated server-ear RF confirmation → false green cells, fabricated `best_rssi/best_snr`, fake live `heard` dots to all clients. | **Fixed** — HTTP `src` whitelisted to `app`/`obs`; anything else demoted to `app`. Only the in-process ingest (and the gated DEV-TRUST moto-g key) may stamp `rf`. |
| SEC-2 | High | `/api/report` ingest | No bounds: NaN/±Infinity coordinates, lat ±91, >int64 magnitudes (sqlite OverflowError → 500), junk node-id strings (`int('!zz',0)` → 500), far-future `ts` (cells never age under time-decay). | **Fixed** — `_validate_report()`: closed-range bounds (`lo <= v <= hi`, never equality — the −180==180 bug class; ±90/±180 pass), `math.isfinite`, int64-safe, uint32 node ids (`!hex`/`0x…`/decimal accepted, junk → 400), future `ts` clamped to server clock. |
| SEC-3 | Medium | `Hub` (WS fan-out) | Unbounded per-client `queue.Queue`, unbounded batch buffers, uncapped connection count → a non-reading WS client grew memory forever per event. | **Fixed** — queue cap 1024 (drop-oldest), batch cap 512, connection cap 256 (close 1013). Env: `WARD_WS_QUEUE_MAX` / `WARD_WS_BATCH_MAX` / `WARD_WS_MAX_CLIENTS`. |
| SEC-4 | Medium | `_normalize_node_payload` | Unbounded `long_name`/`short_name` via `nodes[]` (DB bloat, giant WS frames, popup stuffing in every viewer); out-of-range ids crashed the bind. | **Fixed** — names control-stripped + truncated 64/16 (firmware caps 40/4; honest traffic untouched), ids/coords validated else node dropped. |
| SEC-5 | Medium | HTTP surface | No request body cap. | **Fixed** — `MAX_CONTENT_LENGTH` 8 MiB (`WARD_MAX_BODY_BYTES`); boundary-GeoJSON imports are the largest legit payloads. |
| SEC-6 | Low | `/api/client-debug` | Unauthenticated + un-rate-limited + verbatim logging of client strings → log-flood and multi-line journal forgery. | **Fixed** — rate-limited; control chars stripped before logging. |
| SEC-7 | Info | SQL | All queries bind parameters; the one f-string SQL (`db.py:661`) interpolates only a hardcoded column whitelist. | Clean. |
| SEC-8 | Info | Static serving | `send_static_file` (werkzeug `safe_join`) everywhere; `/map/*` restricted to `.geojson`; APK name reduced to one path component. | Clean. |
| SEC-9 | Info | Secrets | Constant-time compares; no default-key fallback (only `WARD_AUTH=off` opens writes); no key material in any log statement. | Clean. |
| SEC-10 | Info | PWA | Hostile node/user-set names HTML-escaped at every `innerHTML` sink (popups, leaderboard, chips, traceroute, me-card); badges via `textContent`. | Clean. |
| SEC-11 | Info | `/api/register` | Self-serve key issuance open with no invite (accepted tailnet risk; post-SEC fixes a minted key buys *client* power only). | Mechanism available; unarmed pending Gregory UX decision (public PWA embeds nothing). Arming: set env `WARD_INVITE_CODE` — the endpoint then requires a matching `X-Invite` header (constant-time compare) and answers 403 `invite_required` otherwise; unset/empty is byte-for-byte the current behavior. |

## Accepted risks (deliberate)

Open reads (map is the product; `WARD_AUTH_READ=1` exists) · self-service
registration by design on this deployment — post-fix a key buys *client*
power only · no WS origin check (read-only channel, data already public) ·
no CSP on the PWA (needs inline-style refactor → behavior change, owner's
call) · first-run `?key=` in URL (history leak; `Referrer-Policy:
no-referrer` + HTTPS edge mitigate) · write rate limits 1200/min + burst
100 per key/IP · GETs un-throttled by design (JsonCache/SWR collapses floods
to one build) · on-air spoofing is the amateur-radio trust model · future
`ts` clamped, not rejected (broken-clock devices keep working).

## Verification

Full suite on the fix branch: **662 passed, 31 skipped** (baseline 638 +
24 new regression cases in `tests/test_security_validation.py`, one per
fixed finding). Native review (same date) lives in the companion repo's
`SECURITY.md`.


# Security review 2026-11-17 (weekly — automated review agent)

Scope: new code since the 2026-11-13 baseline (hotfix `13533a4`, perf/grid
`37b142b`+merge, applied stack `6e03418`, release `69823fe`, vendored
MapLibre 3.6.2) **plus a seeded route×param×garbage sweep of every public
GET** (19 routes × 26 params × 10 junk values, real observations seeded —
the methodology that caught the hotfix's prod-only crash class).

Re-verified clean on the new code: both f-string SQL sites interpolate only
closed whitelists (`db.py:669` region-column tuple; `coverage.py`
`col_lat/col_lon/where` fixed literals); `_parse_node_id` routing from the
hotfix holds on every surface probed; the invite gate uses
`hmac.compare_digest` and is unarmed (byte-identical default behavior); the
vendored MapLibre dist is data-only from the PWA's perspective (no new
`innerHTML` sinks — HTML diffs were license headers + vendor tags); hub and
static-serving untouched since baseline.

## Findings

| # | Severity | Location | Finding | Status |
|---|---|---|---|---|
| SEC-12 | Medium (availability) | public GET query params: `/api/los`, `/api/observations`, `/api/grid`, `/api/noise`, `/api/leaderboards`, `/api/topology` | One bug family, four variants, **267 empirical 500s** before fix (unauthenticated, zero-cost to fire): (a) bare/short/NaN `pts` reached the LOS service with an empty/NaN waypoint list — 252 hits; (b) raw `int(request.args['limit'])` — junk → 500, and negatives passed the cap **as SQLite LIMIT −1 = full-history read**; (c) out-of-int64 magnitudes (`99999999999999999999999`) parsed via `type=int` / `int(s,16)` (decimal digits are valid hex) then exploded the sqlite3 bind; (d) `nan` float params slipped past every `or default` guard (NaN is truthy) into grid math → 500. | **Fixed** — all reuse the baseline's `_finite_in`/closed-range pattern: LOS requires ≥2 finite in-bounds points else 400; `limit` parsed with 400-on-junk and clamped to closed [1..2000] (note: `limit=0`/negatives previously meant empty/unlimited, now clamp to 1 — no honest client sends those); `actor` capped to uint32; `region/at/since/from/to` require int64; non-finite `size/cell_size` fall back to 300 exactly as junk strings already did. Zero behavior change for valid params (probe re-run: 0 of 4,940 requests answer 500; 0 invalid-JSON bodies). |
| SEC-13 | Info | `/api/stats` | Only un-cached read endpoint doing a full `SELECT * FROM observations` per call — floods do **not** collapse to one build the way `/api/grid`/`/api/nodes` do. Bounded by retention, but it's the one GET where the "un-throttled by design" premise doesn't hold. | **Escalated** (unfixed) — recommend wrapping in the existing `_json_cached` SWR (short TTL) or bounding the scan; owner call on freshness semantics. |

## Accepted-risk register updates

No changes to the 2026-11-13 register. SEC-11 (invite gate) remains armed-
by-env, unarmed-in-deployment. `/api/los` honest behavior (200 ok / 503
elevation-downgraded) unchanged; only malformed requests now see 400.

## Verification

Full suite at this commit: see cron report. `tests/test_security_validation.py`
grew to 49 tests (+19; one per fixed variant plus honest-path pin-downs, e.g.
`actor=ffffffff` still 200, two-point LOS still reaches the service).

---

# Weekly review 2026-11-24 (cron)

Scope: commits since 2026-11-17 (`8ccdd08` web legend, `b7deeab` known-wardriver
observer gate, `2262a67` v1.6.8 release tag, `cd83040` promote-gate scripts),
plus a re-run of the full seeded route×param×garbage sweep against main at
`cd83040` — **before this week's fix, 336 empirical unauthenticated 500s**
(the 11-17 family was still live AND had grown).

## Findings

| # | Severity | Location | Finding | Status |
|---|---|---|---|---|
| SEC-12 (ext.) | Medium (availability) | `/grid.geojson`, `/map/<name>.geojson` (`_grid_params` in app.py) | The grid query-param parser exists in **two copies**: the inline one in `/api/grid` (guarded 2026-11-17) and `_grid_params()` shared by the two geojson routes — missed by that fix. Same family: `actor` via `int(s,16)` (decimal digits are valid hex) and `region/at/since` via `type=int` accept out-of-int64 magnitudes which then overflow the sqlite bind → 500. 4 sweep variants confirmed empirically. | **Fixed** — mirror of the 11-17 guards: `actor` capped to uint32, `region/at/since` require int64, both routes answered 400 with the same `bad_*` error shapes. Honest params byte-identical. Recommend a follow-up refactor to collapse the two parser copies into one (behavior-preserving, owner call). |
| SEC-13 | Info | `/api/stats` | Unchanged from 2026-11-17: still the only un-cached full-scan read. | **Escalated** (unchanged). |

## Reviewed clean this cycle

- `b7deeab` (known-wardriver observer gate): parameterized SQL only; the
  positive-only `_wardriver_seen` cache is bounded by distinct node ids; DB
  errors fail **closed** (no observer evidence); mirror gates in
  `coverage.py` are pure in-memory membership checks. The gate reduces
  accidental recon poisoning; it does not (and does not claim to) stop a
  hostile client that posts its own `src='app'` report — that is the
  open-ingestion model (SEC-11 context).
- `cd83040` promote-gate scripts: read-only by construction (sqlite `mode=ro`,
  GETs only). Note for the register: `audit_remaining_recon.py` extracts
  `WARD_SECRET` from the server process `/proc/<pid>/environ` to call the
  admin-gated cell popup over localhost HTTP. Accepted: operator-run local
  script; the secret never leaves the box and `/proc` access already implies
  same-user compromise.
- `8ccdd08` web legend: static HTML rows + fixed label→status map; no dynamic
  HTML strings, no new `innerHTML` sinks.
- F-string SQL sites, hub, static/`.gz` serving, invite gate: re-checked, no
  changes since baseline.

# Weekly review 2026-12-08 (cron)

Scope: everything on main since the 2026-11-24 baseline (`cd83040` → `9e37fc2`,
52 commits): the Option-B hot-cache grid rewrite (`hot_cache.py`), the v2 GUID
survey registry (`guids.py`, ingest `2|guid` resolution + PRIMARY-LEAK gate
extension), the internet-pairing gate (`pairing.py`), the foreign-telemetry
gate, the version/`/api/hello` refactor, follow-me PWA work, region
`radius_miles` admin input, the dot-archive hardening wave, and the 2026-12-06
HANG FIX. Empirical sweep re-run per the standing methodology (seeded obs
through real `/api/report`, every public GET route × every query param × 12
junk values, auth ON, plus a huge-`<int:>`-path pass).

**Headline: the 2026-11-17/11-24 SEC-12 fix branches were never merged into
main, and Option-B rewrote `/api/grid` after them — so the family regrew.**
Pre-fix sweep: **337 hits (25 crash-500s** across `/api/observations?limit`,
`/api/grid`, `/grid.geojson`, `/map/grid.geojson`, `/api/noise`,
`/api/leaderboards?size`, plus probe-found `/api/regions/<huge>/boundary`,
`/api/rides/<huge>/stats`, `/api/los` NaN coords**)**. The guards below
re-apply that family by hand onto the current Option-B shapes (the old patch
hunks no longer apply), and close the new families found this cycle.

Findings numbering note: SEC-14…18 were assigned inside the interrupted
2026-12-01 review run whose report was lost (only SEC-16, native survey-guid
entropy, survived — on the recovered branch
`security/review-2026-12-01-sec16-wip`). This review numbers from SEC-19 to
avoid colliding with the lost numbering.

## Findings

| # | Severity | Location | Finding | Status |
|---|---|---|---|---|
| SEC-12 (re-application) | Medium (availability) | `/api/grid` inline parser, `_grid_params()` (geojson twins), `/api/observations`, `/api/noise`, `/api/leaderboards`, `/api/topology`, `/api/los` | The unmerged 11-17/11-24 family, empirically re-confirmed: 23-digit `actor` (decimal digits are valid hex) / `region` / `at` / `since` / `from` / `to` overflow the sqlite int64 bind → 500; junk `limit` crashed `int()` and `limit=-1` meant SQLite UNLIMITED (full-history read); `size=nan` is truthy and slipped past `or 300.0`; NaN/inf `pts` coords sailed into the elevation math; nan/inf `ha`/`hb` antenna heights likewise. | **Fixed** — same `bad_*` 400 contract as the 11-17/11-24 branches: actor capped to uint32 after hex parse, int64 loop on region/at/since/from/to, `limit` parsed-guarded + clamped [1..2000], `isfinite` fallback on cell sizes, finite closed-range coord + antenna-height guards on `/api/los` (empty list → 400; a single VALID point keeps the service's `ok:false` contract, pinned by tests/test_los.py). All 18 restored regression tests pass. |
| SEC-19 | Medium (availability) | `region_boundary` GET/PUT/DELETE, `end_ride`, `ride_stats`, `admin_set_region` (all `<int:>` routes except tiles) | Flask's `<int:>` converter accepts arbitrarily long digit strings; a 23-digit id passed routing and then `sqlite3` raised `OverflowError` on the bind — **unauthenticated 500s** on the public GETs (`/api/regions/<huge>/boundary`, `/api/rides/<huge>/stats`). Tiles range-check in the renderer (verified 404s) and were left alone. | **Fixed** — `_int64_ok()` guard at the top of each handler; out-of-int64 ids cannot exist, so each answers with its own miss shape (404 / count-0). 6 regression tests. |
| SEC-20 | Medium (availability) | `dots.py upsert` (ts/count/tier/cell_x/cell_y/first_ts/last_ts), `create_ride` start_ts, `end_ride` end_ts, `guids.py register` float(), admin radius/center | Huge numerics escaped the `(TypeError, ValueError)` guards as `sqlite3`/`float()` `OverflowError` → 500: 7 dot fields (empirically confirmed), POST `/api/rides` start_ts, `float(10**400)` in guid registration (killed the whole batch), nan/inf admin radius stored verbatim (`radius_km=nan` poisons later boundary math), junk admin center reached `float()` unguarded. Keys are self-serve, so this is drive-by reachable. | **Fixed** — `_i64()` coercion turns huge/junk numerics into per-dot rejects (honest dots still ack — pinned); `bad_start_ts`/`bad_end_ts` 400s; `OverflowError` added to the guid register + dots except clauses; nan/inf admin radius → unset; junk/nan/out-of-range admin center → `bad_center` 400. 17 regression tests. |
| SEC-21 | Low-Medium (resource) | `X-Client-Id` reads (sessions start/end, dots ingest/have), `dot_id`/`dot_ids[]`, ride `name`/`owner`, session `name` | 100 KB client-controlled strings were stored **verbatim** in `ward_dots`/`ward_sessions`/`rides` (empirically confirmed: `client_id` length 100000) — DB bloat and WS-frame stuffing surface. The 8 MiB body cap bounds per-request size but not stored length. | **Fixed** — capped at the edge: cid 64 (registered cids are 8 hex chars), dot_id/dot_ids 128 (honest ids ≤ ~30 chars), ride name 128, owner 64, session name 64 (matches the register cap). Truncation never fires for honest traffic; the `have()` read path caps identically so lookups still match. 4 regression tests. |
| SEC-22 | Low (resource policy) | `ward_dots`, `ward_guids` | No retention on the dot archive / guid registry (observations have `retention_hours`; these tables grow forever). A self-serve key can amplify writes: 1000-dot batches × 1000 folded ids each, bounded per request by the 8 MiB body cap (~400K rows worst case) at the 1200/min write rate limit. | **Escalated** — a purge/quota policy is a product decision (evicting old acked rows touches the client's trim-frontier contract; rejecting needs a threshold nobody has measured). Recommendation: retention sweep deleting `count`-acked rows older than N days, or a per-client row cap with oldest-acked eviction. |
| SEC-13 | Info | `/api/stats` | Unchanged: still the only un-cached full-scan read on main. The fix exists unmerged on `perf/apply-stack-2026-12-02` (`4b9fb6d`, `_json_cached` wrapper). | **Escalated** (unchanged — merge the perf branch or this stays open). |
| SEC-16 | Low (native) | client survey-guid mint | 8-hex (32-bit) guids are mass-registerable over the rate-limited `/api/dots` → position-poisoning oracle on the server's guid→coords join. Fix (≥96-bit CSPRNG, wire-compatible, server grammar unchanged) sits on `security/review-2026-12-01-sec16-wip`, merges cleanly into current main. | **Escalated** (unchanged) — awaiting Gregory's airtime (+16 B per `2|guid` ping) and mixed-fleet ruling. |

## Reviewed clean this cycle

- `hot_cache.py` (589 lines, Option B): parameterized SQL throughout (the
  f-string sites interpolate only hard-coded WHERE literals); `RLock` +
  single-flight refresh; high-water-mark incremental with wipe regression
  detection → full rebuild; min-refresh floor keeps the 2026-12-06 hang class
  dead; memory bounded by the observations retention (mirrors positioned obs
  only).
- `pairing.py`: parameterized, bounded cache (512 actors × 64 entries),
  fail-closed on DB errors; one-way `survey_paired` 0→1 repair.
- `guids.py`: strict grammar validated at both edges, parameterized,
  lat/lon range-checked (plus the SEC-20 OverflowError fix). The guid-keyed
  resolve privacy limitation stays documented in-module.
- `jsoncache.py`: bounded 512-entry LRU, generation-keyed (no stale hits
  after invalidation), single-flight + min-interval rebuild threads.
- `server_ack` decoupling (`948edf2`): publish moved out of the tapback gate;
  payload carries node nums + cell coords that `/api/grid` and
  `/api/nodes` already serve publicly — no new exposure; wrapped non-fatal.
- New coverage gates (foreign telemetry, internet pairing): parameterized
  SQL, dedicated test files. `views.py`/`dots.py` schema DDL is static.
  `tiles.py` generation-source change: static SQL, renderer range-checks.
- PWA: the `app.js`/`radio.js` diffs add **no** new `innerHTML`/`eval`/
  `insertAdjacentHTML` sinks; `radio.js` fetches only `/api/client-debug`
  (rate-limited, control chars stripped since SEC-6). No secrets in JS.
- New operator scripts (`migrate_dots.py`, `purge_*`, `wire_dots_api.py`,
  `version_truth.sh`, `legacy_v0_compat_probe.sh`, `dots_live_proof.sh`):
  standalone, not imported by live code; DEV-only probes register throwaway
  clients and never log keys.
- `metrics.py`, `sweep.py`, `tapback.py`, `observer.py`, `noise.py`, `los.py`
  (service): unchanged since baseline.

## Notes for the owner

- `grid_api.py` is a **dead, unwired** Option-B draft (no route imports it;
  the only grep hit is a same-named test). It carries a THIRD, unguarded copy
  of the grid param parser — do not wire it without the SEC-12 guards, or
  delete it. Owner call; not touched here.
- Branch hygiene: `security/review-2026-11-24` (`d77a37f`) is **superseded**
  by `security/review-2026-12-08` (same guards, current main shapes) — safe
  to discard. `license/sweep-2026-12-07` (`c967ee4`) is orthogonal (headers
  on 6 files, zero overlap with this branch) — merges in either order.

## Verification

- Full suite (scratch clone @ this branch, prod venv): **790 passed,
  33 skipped** (was 729/33 at `9e37fc2`+headers; +18 restored 11-17/11-24
  tests, +43 new parameterized cases this cycle).
- `tests/test_security_validation.py`: **92 passed** (24 baseline + 18
  restored + 50 new).
- Empirical sweep re-run: **13,444 requests → 0 crash-500s, 0 bad-JSON 200s,
  0 unexpected 503s** (pre-fix: 337 hits / 25 crash-500s). Huge-path pass
  (`/api/regions/<23-digit>/boundary`, `/api/rides/<23-digit>/stats`, tiles)
  included: clean. stderr shows no OverflowError tracebacks.
- Honest-traffic behavior preserved: every guard fires only on malformed or
  out-of-range input; the restored 11-17/11-24 tests pin the `bad_*` 400
  contract, and the new tests pin honest-still-works paths (dots ack, rides
  create, LOS two-point reaches the service, grid/geojson honest params 200).

# Weekly review 2026-12-15 (cron)

Scope: everything on main since the 2026-12-08 baseline (`9e37fc2` → `8f18e68`,
13 commits): the **dot-only grid model** (`e762514` — ward_dots became the sole
paint source), **guid-join grading** + admin opacity (`7fd7b7e`), precision-gate
polarity fix, admin gating behind `WARD_SECRET` (`350c9b2`), pytest.ini spec
split, v0.4.0 release docs. Native: **read-only review** — the in-progress
seed-fix workstream (uncommitted) was not touched; the iOS BLE-debug wave and
launch-arg hooks surfaced no new server-side findings (client-debug stays
rate-limited + control-char-stripped; launch args are device-owner scope, out
of the threat model).

Method per standing practice: seeded route×param×junk sweep (22,176 requests,
44 GET routes, 28 param names) + targeted probes + a read-only production
ground-truth audit (the forensics below pinned every fix-safety decision).

**Headline: the dot-only model regrew the SEC-1 guarantee through the new
surface.** `ward_dots.kind` became the sole paint source, so a client-asserted
`kind:"#1e7e34"` (green / "server-confirmed") served a BIDIR cell with zero RF
evidence — probe-confirmed. Separately, the 2026-12-08 guard branch (`3a383b1`,
SEC-12/19/20/21) was **still unmerged** and the family had regrown (pre-fix
sweep on main: 24 real crash-500s). This branch cherry-picks those guards
(`eda16ed`) and closes the new dot-model family.

## Findings

| # | Severity | Location | Finding | Status |
|---|---|---|---|---|
| SEC-24 | High (integrity) | `/api/dots` → `ward_dots.kind` → `/api/grid` | kind is client-supplied on the wire, but green/teal/yellow (`#1e7e34`/`#0d9488`/`#fadb14`) are SERVER-resolved rungs ("the server's RF ear heard this dot's packet"). The dot-only model made kind the sole paint source, so an uncorroborated assert minted a "server-confirmed" cell with zero radio (probe: 1 BIDIR cell forged at will). | **Fixed** — corroboration gate at the wire edge (`dots.clamp_server_rungs`, called by the route before upsert): a pkt_id (wire field, or the `p<N>`/`p-<N>` dot_id convention, uint32-masked like `grade_dot`) must match a retained `src='rf'` hearing **within 1500 m** of the dot's position, or a retained RF hearing's `survey_guid` must match the dot's guid (the heard-first v2 join). Uncorroborated asserts demote to CYAN (`#17a2b8`) — the highest rung a client may honestly claim for itself. Position binding is load-bearing: `/api/observations` exposes pkt_id publicly, so a harvested id must not corroborate a forged dot elsewhere. Radius evidence (prod audit): 16/16 honest ungraded server-rung dots corroborate, 15 within 14 m (same GPS fix), worst 710 m — a `count=312` folded spool row whose representative position is a cell aggregate. Existing rows are never touched (sync is INSERT OR IGNORE); server-side grading is untouched and can still raise a demoted dot; in-process trusted callers are not clamped. 10 regression tests. |
| SEC-25 | High (integrity) | `/api/report` → `observations.survey_guid` → heard-first grading | `survey_guid`/`survey_contract`/`survey_paired` were client-settable and `survey_guid` is the heard-first grading join key: plant it via report, sync a dot `guid:<same>` → auto-graded GREEN with zero radio (probe-confirmed chain). | **Fixed** — all three fields stripped in `_validate_report` (the single HTTP ingest edge; the mesh-ingest path never passes through it). Safety evidence (prod audit): 100% of survey_guid/contract/paired rows are `src='rf'` (777/2643/2643); no honest HTTP client sends them (PWA report bodies verified field-by-field; native greps empty; tools grade by pkt_id, never guid). 2 regression tests incl. the full chain dead. |
| SEC-26 | Medium (integrity/availability) | `/api/dots` region auto-derive → `regions` bbox | The auto-derive loop ran on the RAW client list: dots upsert rejected (JSON Infinity/NaN coords parse fine) still reached `_auto_region` → `expand_region_bbox`, whose COALESCE(MIN/MAX) absorbs the poison — one junk dot served `min_lat=inf` to every region-scoped reader (admin map center broke; probe-confirmed in sandbox, prod bbox was finite). | **Fixed** — the route loop is gated on `_finite_in` (the same bounds upsert enforces) AND `expand_region_bbox` refuses non-finite/out-of-range points at the chokepoint (future-caller-proof). 1 regression test with an honest-growth positive control. |
| SEC-27 | Low-Medium (secret guessing) | `/api/admin/login` | The login endpoint was an unauthenticated oracle for `WARD_SECRET` — unlimited guesses per minute from the public funnel (probe: 30 wrong keys, all 401, no throttle). | **Fixed** — the standard `_rate_limited()` budget now applies; an honest admin logs in once per 7-day cookie, so it is invisible in normal use. XFF-trust caveat = the documented limiter risk, unchanged. 2 regression tests (throttle fires; correct key still works + sets the cookie). |
| SEC-28 | Low-Medium (availability) | `dots.py upsert` | Non-dict elements (`dots:[5]`, `["str"]`, `[null]`, `[[..]]`) crashed the loop with AttributeError → 500 — the route validates the LIST, not its ELEMENTS (same unhandled-crash family as SEC-19/20). | **Fixed** — junk elements counted as rejected. 6 regression tests (parametrized + mixed-batch valid-dot-still-acks). |
| SEC-29 | Medium (availability) | `_validate_report` via `/api/report` | A >float-magnitude int coordinate or ts (`10**400` parses from JSON as an exact int) made `math.isfinite`'s float conversion raise OverflowError → unhandled 500. Same family as SEC-19/20 but a different hole: the 12-08 `_finite_in` helper itself was the crash site (the 12-08 sweep used 10**25, which fits a float). Found by the new SEC-26 gate's own test. | **Fixed** — `_finite_in` treats OverflowError/TypeError/ValueError as not-finite (protects every caller: report lat/lon/alt/rssi/snr/hops/ts, the dots region loop). |
| SEC-12/19/20/21 (re-application) | Medium | grid/geojson/noise/leaderboards parsers, `<int:>` routes, dot upsert numerics, string caps | The unmerged 2026-12-08 guards: family empirically re-confirmed regrown on main (pre-fix sweep: 24 real crash-500s — 23-digit ids, huge numerics, uncapped strings, `limit=-1` = SQLite UNLIMITED). | **Fixed (re-applied)** — cherry-pick of `3a383b1` onto the dot-only shapes (`eda16ed`, dots.py conflict hand-resolved). Post-fix sweep: 0 crash-500s. |

## Production ground-truth audit (read-only, 2026-12-15)

The forensics that pinned the fixes — every number reproducible against
`wardriving.db` (read-only URI):

- **Honest server-rung traffic is corroborated**: 735 `mig-` greens + 64
  `mig-` teals all server-graded in place; all `guid:*` greens graded; the 16
  ungraded `p`-prefix greens (clients `4cf2768e`/`c03f1c16`/`ea4669b9`, all
  registered `wardriving-android`) each match a retained `src='rf'`
  observation — 13 by direct pkt_id, 3 via the two's-complement dot_id
  convention (`p-866765181` == 3428202115). Distances: 15/16 within 14 m
  (p50 9.3 m — the same GPS fix), worst 710 m = a `count=312` folded spool row
  (representative position is a cell aggregate, not the ping). Hence the 1500 m
  corroboration radius: >2× the worst honest case, and it binds harvest-style
  forgery to real-hearing positions.
- **Survey fields are RF-internal**: 777/777 `survey_guid`, 2643/2643
  `survey_contract`/`survey_paired` observations are `src='rf'`; zero on
  app/obs/telemetry rows. The SEC-25 strip cannot touch real traffic.
- **PWA wire discipline**: the client pushes only `kind:"guid"` rows to
  `/api/dots`; the server-rung colors in `app.js` are a local render map
  (stColor), never asserted on the wire. Native asserts green only after
  `server_ack` — whose hearing IS the corroboration (and the ack implies the
  observation was retained at ack time).
- **Clamp failure modes are conservative**: existing rows are never demoted
  (INSERT OR IGNORE + monotone grading); a demoted dot is re-raised by the
  trusted graders when the ear hears its packet; the only lossy edge is a
  first-time green sync whose hearing observation was pruned in between
  (retention ≫ session sync latency — negligible, and fail-closed).

## Residuals / escalations (behavior changes — FOR GREGORY, unfixed by design)

- **R-1 — `/api/observations` is `SELECT *` and public**: it exposes `pkt_id`
  (and `survey_guid`) to any drive-by. Position binding shrinks the harvest
  attack to "green within 1.5 km of a real hearing" (bounded pollution — the
  accepted class), but the clean fix is dropping those columns from the public
  response or gating the endpoint. Response-shape change → owner call.
- **R-2 — admin cookie `secure=request.is_secure`**: behind the TLS-terminating
  proxy without ProxyFix, `is_secure` is False → no Secure flag. Funnel is
  HTTPS-only by design and tailnet HTTP is WireGuard-encrypted, so exposure is
  minimal; forcing `secure=True` would break plain-HTTP tailnet admin → owner
  call (ProxyFix(x_proto_count) or accept).
- **Carried, unchanged**: SEC-13 (`/api/stats` un-cached full scan; fix sits
  unmerged on `perf/apply-stack-2026-12-02`), SEC-16 (native guid entropy; WIP
  branch `security/review-2026-12-01-sec16-wip`, airtime ruling pending),
  SEC-22 (no `ward_dots`/`ward_guids` retention), SEC-23 (iOS NSLog
  journal-mirror, documented natively in `1f1f84c`), SEC-11 (invite gate
  unarmed by design), iOS ATS narrowing, Keychain/EncryptedSharedPreferences
  migration, PWA CSP.

## Verification

- Full suite (scratch clone @ this branch, prod venv): **847 passed, 3
  skipped, 30 deselected** (cherry-pick baseline 826/3/30; +21 new regression
  tests this cycle; the 30 deselections are the pytest.ini `spec` split, by
  design).
- Seeded sweep re-run: **22,176 requests → 0 crash-500s, 0 bad-JSON 200s**
  (pre-fix on main: 24 real crash-500s; the 472 `/api/los` 503s in the pre-fix
  run are the sandbox's unreachable elevation service — by-design `ok:false`
  degradation, excluded).
- Probe re-runs: SEC-24 forgery → 0 green cells (demoted to cyan); SEC-25
  chain → fields stripped, guid dot NOT graded; SEC-26 → junk coords rejected,
  region bbox finite with honest growth intact; SEC-19/20 vectors → clean 400s
  (`bad_at`/`bad_since`/`bad_from`/`bad_limit`); admin gating intact.
- Behavior preservation pinned by tests: client-honest rungs (gray/cyan/purple/
  red + legacy names) pass through the clamp untouched; trusted in-process
  upsert is not clamped; corroborated greens survive (wire field, `p<N>`
  convention, and heard-guid paths); honest dots still grow the region; admin
  login with the correct key still works.
- **Branch governance**: `security/review-2026-12-15` supersedes
  `security/review-2026-12-08` (contains its cherry-pick — the old branch is
  safe to discard). Not promoted; prod tree and running service untouched;
  native repo untouched (seed-fix WIP preserved).

## Weekly review 2026-12-22 (cron)

Scope: the 14 new commits on origin/main since the 2026-12-15 baseline
(`8f18e68` → `9c3a538`): shared TCP mesh-bridge topology (compose,
loopback-only digest-pinned broker + fan-out probe tool), docker
container-proofing (parameterised compose + hardened self-test), the
version-stamp rework (`server_release()` strip, idempotent promote.sh stamp,
RELEASE_VERSIONING.md), landing-page status vocabulary + one-shot robust map
fit, the GPLv3 source-offer note (CLIENT_VERSION 175), the Moto-G fixture
secret placeholder swap, and docs/tests. **No new HTTP routes, SQL, or
parsing paths landed on main this cycle.**

### Findings

| # | Severity | Location | Finding | Status |
|---|---|---|---|---|
| SEC-30 | Low | `tests/test_test_inject.py` — added d78643b/23e07ea (2026-10-22), removed ceb2b6e (2026-12-20) | The live Moto-G test-device client secret (32-hex, `eb1538ad…`) was committed into git history with the WARD_TRUST_MOTO_G feature commits and sat in HEAD until the 2026-12-20 placeholder swap. Exposure is bounded: the canonical bare has NO git remote (repo has never left this box — verify no mirror exists before downgrading further); the key is a server-issued client credential for a TEST device, and the RF-trust promotion fires only under `WARD_TRUST_MOTO_G=1` (DEV-only, never set in prod) — without that gate it is an ordinary client key (client-level power only, per the SEC-1 whitelist). | **Resolved (rotated 2026-12-26)** — see the Resolution block below. HEAD was already clean; the value now also exists nowhere live: rotated in BOTH the DEV and PROD `app_clients` rows, verified old-rejected/new-accepted. History rewrite remains deferred to publication (unchanged owner decision). |

### Reviewed clean this cycle

- **landing.html popups/legend** (86cffae, a40df06): the new popup
  interpolates `p.status_name` (server-fixed `STATUS_NAME` dict lookup on an
  int status, `"?"` fallback), `p.n` (int), and `p.coord` (dead reference —
  never served, renders empty). No client-controllable field reaches an
  innerHTML sink. `fitTo` is now one-shot percentile-envelope — no fetch or
  eval change.
- **`fill_opacity` query param** (/api/grid, /grid.geojson): finite-checked
  (NaN/inf → 400 `bad_fill_opacity`) and clamped 0..1 before it reaches
  feature properties.
- **`/api/ladder`**: pre-existing since the 2026-10-09 baseline (3c3c4e4),
  parameterless, static payload from `ladder.py` — no parsing surface. (The
  d7693a3 memo is docs-only; Gregory's sign-off on serving rungs is still
  pending.)
- **mesh-bridge** (9c3a538): loopback-only bind (`127.0.0.1:4403`),
  digest-pinned image, `WEB_UI=false`, profile-gated, DEV-only; prod stays
  direct-USB pending Gregory. `tools/bridge-fanout-probe.py`: dev tool,
  loopback default, no secrets, subprocess via fixed argv (no shell). See the
  accepted-risk register addendum below.
- **promote.sh version stamp** (095b7cd/1f45f37/36a8b58): stamp derived from
  `git describe --abbrev=0` only; no secret handling; idempotent (services
  restart only when `Environment=WARD_VERSION` actually differs). Not run by
  this review.
- **deploy/test-docker.sh** (75bb0bd): isolated compose project + high ports
  (8300/8301), ephemeral `secrets.token_hex(24)` WARD_SECRET, `-v` teardown;
  never touches the prod (:8000) or dev (:8010) services.
- **ceb2b6e fixture swap**: repo-wide grep over origin/main finds no other
  real-looking secret; the moto-g value appears only in the 2026-10-22
  feature commits and the swap itself.
- **`server_release()` refactor** (c0c35d5 + 36a8b58): pure string function
  with a new test; no behavior change on any served surface. The deleted
  `__version__` had zero consumers (verified).
- **Logging**: no new log statement emits key material (grep over the
  window's diff).

### Pending-branch re-verification (week 2)

`security/review-2026-12-15` re-verified against current origin/main
(`9c3a538`): **clean auto-merge** (ort; `app.py` auto-resolved — the
`server_release` refactor and the SEC guards touch disjoint regions).
Test-merge suite (scratch clone, prod venv): **848 passed, 3 skipped, 30
deselected** (+1 vs the 847 at 12-15 — main's new `server_release` test).
This docs commit (SECURITY.md only) does not affect mergeability: main has
not touched SECURITY.md since the merge-base.

### Accepted-risk register addendum

- **mesh-bridge TCP :4403 is unauthenticated** — loopback-only, single-host
  boundary: while the bridge is up, any LOCAL process can read the radio
  stream or inject into the mesh through the feed (same trust class as
  owning the serial device). DEV-only until Gregory's prod-switchover
  decision; the loopback bind is the mitigation.

### Prod-tree note (no action taken)

The prod tree carried a concurrent session's in-flight docs at review time
(`docs/ios-shortcuts-findings.md` modified +
`docs/evidence/ios-shortcuts-wr-ping-2026-12-22.jpeg` staged) — left
untouched. Reminder: promote.sh aborts on a dirty prod tree (staged/untracked
included) until that session commits or moves them.

### Verification

- Test-merge suite: **848/3/30** (above) — branch fixes unchanged since
  12-15 (`eda16ed` + `122ba33`); this cycle adds the docs commit only.
- Native companion review (same date): 274 tests green at `cab9506` — see
  the native repo's SECURITY.md.

### Merge resolution (2026-12-26) — SEC-25 vs the recon guid-v2 forward

Merging `security/review-2026-12-15` into main hit one semantic conflict the
branch left open (its own 12-22 note: "848/3/30" — three known-red tests):

- **SEC-25** strips `survey_guid`/`survey_contract`/`survey_paired` from every
  HTTP report — but the recon guid-v2 forward (observer role, live in prod:
  `WARD_OBSERVER=on` on both prod units) LEGITIMATELY carries the on-air
  `2|<guid>` join key over HTTP. The blanket strip broke it (3 red tests).
- **Resolution (three parts, each independently closed):**
  1. `_validate_report` exempts `survey_guid` ONLY for `observer_role`
     recon/observer AND only while observer mode is enabled. Unresolvable
     guids are still dropped silently by the recon block (no row retained),
     so a fabricated guid plants nothing. `survey_contract`/`survey_paired`
     are NEVER exempt — the recon block sets those server-side after
     resolution, so no client may claim internet-backed status.
  2. `guid_is_heard()` (dot_cells.py) now requires `src='rf'` — matching its
     own docstring ("a retained RF observation"). The heard-first grade can
     only ever fire on the server's own ear, so no client-plantable row
     (src='app'/'obs', incl. recon forwards) can mint a green dot. This
     closes the SEC-25 planting chain on the GRADING side, not just the
     edge — strictly safer than main, which had neither strip nor filter.
  3. `test_since_ladder.py` migrated to the SEC-24 contract: the green
     assert now carries pkt corroboration from a retained RF hearing (the
     clamp itself is pinned by `test_security_validation.py`).
- Post-resolution suite: **980 passed / 3 skipped / 30 deselected** (branch
  adds ~82 tests over main's 898).

### Resolution (2026-12-26) — SEC-30 rotated (Gregory go-ahead)

- **Rotated the moto-g-power client secret** (`client_id e35e572a`): the DEV
  DB row (id 5) AND the PROD DB row (id 11 — the finding doc only covered
  DEV, but prod held the SAME leaked value, so it was a valid prod client
  credential too). Both rows now share one fresh 32-hex secret; the value is
  recorded nowhere (not in this doc, the tool, or any log) — it lives only in
  the two DBs. `dev_regression_test.py` reads it live from the DB, so it
  needs no change; the trust gate compares `client_id`, not the secret value,
  so no code change was needed either.
- **Verified old-dies / new-lives:** old secret → HTTP 401 on `/api/report`
  (dev), nothing written; new secret → 200 and the DEV-TRUST promotion fired
  (exactly one journal line, observation stored `src='rf'`).
  `client_by_secret` queries the DB per request (constant-time compare, no
  cache) — the rotation needed no service restart.
- **Exposure inventory (the "never left this box" premise is stale):** the
  bare repo has no remote, but the NAS backup (changed 2026-12-21) carries a
  BARE MIRROR of wardriving-dev/wardriving-server offsite, and ad-hoc
  `*.db.bak` / `~/wardriving-backups` snapshots contain the old value.
  Rotation deadens every copy; the history rewrite stays deferred to
  publication, per the original recommendation.
- **`verify_staged.py` no longer embeds the canary value** — it loads the
  current secret from the DEV DB at runtime (same pattern as its
  `ward_secret_live` check). Re-scan of the staged trees: `moto_secret`
  CLEAN. (Unrelated pre-existing hit it also reports: a personal email in
  `staged/wardriving/static/client/version.js` — release-gating cleanup, not
  SEC-30.)
- **Moto-G device:** unreachable at rotation time (no route to host). Its
  reports will 401 until the new key is re-pointed — a safe failure; the key
  is readable from the DEV DB row when the device is back.
