# Precision-Gated Coverage (100 m floor) + Client Warning + Manual-Position Flag

Status: DESIGN (dev). Owner: unlazy-portfolio-manager. Date: 2026-10-14.
Design decisions locked with user (clarify, 2026-10-14).

## Problem

Out-of-town "coverage" cells appear (e.g. North Tonawanda) even though our client
nodes never drove there. Root cause: the map paints 300 m cells from low-precision
mesh GPS reports (many NT nodes report only to ~0.7–2.9 km resolution — Meshtastic
reduced-precision, visible as coordinate quantization: lat_i/lon_i are multiples of
2^p). A node that reports at km resolution is not at the exact painted cell, so the
cell paints a region the node was never really at.

## Decisions (locked 2026-10-14)

1. **Precision floor = 100 m.** A GPS/position report whose effective precision is
   worse than 100 m is NOT valuable enough to paint a map cell → drop the cell-paint
   at INGEST (source of truth). The node BADGE (nodes.last_lat/last_lon) is still
   recorded wherever the node reports — badges are not cell paints.
2. **Client (app) users:** if, after a fix, the client would share an imprecise
   position, show an on-screen WARNING that their position will not be considered and
   further packets will not generate that session, and STOP transmitting survey
   packets until a precise fix returns.
3. **Manual (non-GPS) precise client reports:** flag them (e.g. manual_position=true)
   for potential exclusion; surface the flagged reports via a simple admin endpoint so
   an admin can decide. Build the DB flag + endpoint now; review UI later.

## Facts confirmed in code

- Grid cells are 300 m in the DB (`coverage.py:DEFAULT_CELL_SIZE_M=300.0`, 127 cells).
  The 100 m floor is the precision FILTER level, not the cell size.
- RF-ear ingest: `ingest.py:549-573` builds the obs from `lat_i/lon_i` (1e7-scaled
  int32) and calls `self.sink.on_observation(obs)` → `coverage.py:add_observation`
  → `_upsert_cell` paints the cell. Node badge update happens separately at
  `ingest.py:513-523` via `self.sink.on_node(node)`.
- Reduced-precision fingerprint: if lat_i & lon_i are both multiples of 2^p, the
  reported position is on a ~(2^p * 1e-7 * 111319) m lattice. Data shows a clean
  bimodal split: fine nodes p=0–3 (sub-m–m), coarse nodes p=16–18 (~0.7–2.9 km). A
  100 m threshold corresponds to p≈13 (2^13*1e-7*111319 ≈ 91 m).
- Client GPS gate: `setLivePosition` (app.js:1231) requires accuracy ≤ GPS_MAX_ACCURACY_M
  (80 m) and GPS_LOCK_FIXES (3) before `_gpsLocked`. `_surveyPing` (app.js:2080)
  returns early when `!_gpsLocked`. So the coarse-fix TX block partly exists; the
  missing pieces are (a) the USER-FACING warning and (b) explicit stop-generating-session
  once the client is knowingly imprecise.

## Design

### A. Precision filter at ingest (server, point 1)

`ingest.py`: before building the coverage obs, compute the report's effective
precision from quantization:

    def reported_precision_m(lat_i, lon_i):
        p = 0
        while p < 24 and lat_i % (2**(p+1)) == 0 and lon_i % (2**(p+1)) == 0:
            p += 1
        return (2**p) * 1e-7 * 111319.0   # metres (lat approx)

If `reported_precision_m(...) > PRECISION_FLOOR_M` (100.0) → do NOT call
`on_observation` (no cell paint), but STILL update the node badge via `on_node`.
Log the dropped report (throttled) for diagnosability. This is the source of truth:
the imprecise report never becomes a cell.

Additionally, capture `precision_bits` from the packet going forward into the obs
(`pos.get("precisionBits")`) and carry/record it, so precision is explicit/queryable
rather than only inferred. If the packet provides it, trust it over the inference.

Threshold constant: `PRECISION_FLOOR_M = 100.0` (env-overridable, e.g. WARD_PRECISION_FLOOR_M).

### B. Client warning + stop transmit (point 2)

- When a geolocation fix arrives with accuracy that would be imprecise (accuracy >
  GPS_MAX_ACCURACY_M, i.e. the fix is not adopted into _clientLat/_clientLon), show a
  one-time on-screen warning banner: "Your position is not precise enough to be
  considered. Further packets will not generate this session until a precise fix
  returns."
- While imprecise (no lock), `_surveyPing` already returns early (`!_gpsLocked`); keep
  that as the transmit gate, but make the warning explicit and ensure the client does
  not extend/arm the session route or generate gray session dots while imprecise.
- When a precise fix returns (re-lock), dismiss the warning and resume normal TX.

Pure + testable: factor a `isImpreciseFix(accuracyM)` and a warning state, tested via
the Node harness (no geolocation needed).

### C. Manual-position flag + admin endpoint (point 3)

- Client: when a position is reported from a MANUAL (non-GPS) source (user-entered /
  follow-me-manual, not the geolocation watch), include `manual_position: true` in the
  `/api/report` body.
- Server: add a `manual_position` column to observations; persist the flag from the
  report body / obs dict.
- Admin endpoint: `GET /api/admin/flagged-positions` → list observations where
  `manual_position = 1` (id, ts, actor, lat, lon, rssi, src, observer_role) so an
  admin can review and decide exclusion. Read-only here.
- (Review UI deferred — tracked in the admin map task t_6cd71135.)

## Open / deferred

- Review UI for flagged manual positions → admin task t_6cd71135.
- Whether to also reject manual positions from cell-paint by default (admin decides
  per report via the endpoint; no auto-exclusion in this change).
- The 300 m DB grid vs 100 m floor: this change filters GPS REPORT precision, not the
  cell size. If the map should show 100 m cells, that is a separate cell-size change.

## Test plan

- `tests/test_precision_gate.py`: `reported_precision_m` unit (fine p=0 < floor;
  coarse p=16/18 > floor); ingest drops coarse cell-paint but keeps node badge; env
  override; precisionBits from packet preferred when present.
- `tests/test_client_dot_lifecycle.py` or new: client `isImpreciseFix` + warning
  state + transmit gate while imprecise.
- Server: /api/admin/flagged-positions returns manual_position=1 rows.
- Full suite green; GATES ledger for the change.
