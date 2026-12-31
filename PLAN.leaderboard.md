# Leaderboards — PLAN + contract

Engaging per-node leaderboards for wardriving. Source of truth = server; web,
iOS, Android only render. Built for extension (seasons, "conquest" by political
boundary).

## Metric definitions (per meshtastic node_num; all from real observations)
- **explored**   = distinct 300 m grid cells the node appeared in
                   (`actor_node = N AND lat IS NOT NULL`, cell = latlon_to_cell).
- **confirmed**  = distinct grid cells where the node was *confirmed*, i.e. it has
                   an observation with `actor_node = N` and
                   (`src='rf'` [server RF ear] OR `observer_role IN ('recon','observer')`
                   [observer/recon heard it]). Mirrors the server's own bidir rule
                   (app.py:1177). "observer or server" per the request.
- **recon**      = recon/observer observations the node FORWARDED as observer,
                   i.e. `src='obs' AND observer_role IN ('recon','observer') AND
                   listener_node = N`. (listener_node = the observing node.)

Label = nodes.short_name || long_name || "!<hex8>". Rank = ordinal by
(-value, node_num) so ties are deterministic.

## Rendering rule (the "top 4 + you, or top 5" ask)
- You in top 5  -> show ranks 1..5 (the "you" row flagged, e.g. `4. You` then `5. Jsbe`).
- You outside 5 -> show ranks 1..4 then `37. You` (real rank).
- No identity   -> show top 5.

## Contract: GET /api/leaderboards
Query: `?me=<node_num>` (optional; the caller's node), `?size=<cell_m>` (default 300),
`?boards=explored,confirmed,recon` (optional subset).
```json
{ "ok": true, "cell_size": 300, "asof_ms": 179...,
  "boards": {
    "explored": {
      "metric": "explored", "title": "Explored cells", "unit": "cells",
      "total_participants": 137,
      "you": {"present": true, "rank": 37, "value": 5, "name": "Abc6", "node": 123},
      "rows":  [ {"rank":1,"node":123,"name":"Abc6","value":812,"you":false}, ... ]
    },
    "confirmed": {...}, "recon": {...}
  } }
```
`rows` already encode the top-4/+you vs top-5 rule server-side so every client
renders identically. Clients show header "Leaderboard", `"{rank}. {name}"`
("You" for the caller's row), value right-aligned, one board per section/tab.

## Extensibility (future boards — do NOT build now, keep the shape)
`boards` is a dict; new boards append without breaking clients:
- `compute_season_board(db, season)`  -> rank by cells earned in a time window.
- `compute_conquest_board(db, region)` -> rank by cells inside a political
  boundary (regions table already exists: min/max lat/lon + boundary_json +
  radius_km). "Most wardriving cells inside a village/town/city subdivision."
Add each as a function + register it in `BOARDS` in community.py + a `/api/
leaderboards?boards=...` token. Clients iterate `boards` and render whatever
keys come back.

## Surfaces
- Server (DEV): community.compute_metric_boards + `/api/leaderboards` + tests.
- Web (DEV): a Leaderboard panel in static/client/app.js fetching the contract.
- iOS (wardriving-native): drawer "Leaderboard" section; me = connected node num.
- Android (wardriving-native): drawer leaderboard section; me = paired node num.
