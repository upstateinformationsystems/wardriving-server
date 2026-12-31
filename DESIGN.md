# Wardriving for Meshtastic — Design Document

Version: 0.2.0 | Status: production-ready MVP | License: GPL-3.0-or-later

## 1. Overview

A web-first, self-hosted coverage/wardriving app for Meshtastic. A server-side
CLIENT_MUTE radio node acts as a passive RF
"ear" ingesting mesh position traffic. Wardrivers and observer apps report
their own hearings over the internet (REST + WebSocket). A live MapLibre PWA
map shows coverage cells, node presence, and route traces.

**No custom firmware required** — server node + web apps only.

## 2. Architecture

```
┌──────────────────────────────────────────────────────┐
│                    One Process                        │
│  ┌──────────────┐    ┌────────────────┐              │
│  │ Ingest Thread│───▶│ RecordingSink  │              │
│  │ (RF serial)  │    │ (DB + Hub)     │              │
│  └──────────────┘    └───┬────────┬───┘              │
│                          │        │                  │
│              ┌───────────▼┐  ┌────▼─────────────┐   │
│              │ Coverage   │  │ Hub (per-client   │   │
│              │ Engine     │  │ queue.Queue fan-  │   │
│              │ (grid,     │  │ out to WS clients)│   │
│              │ lifecycle) │  └────────┬──────────┘   │
│              └─────┬──────┘           │               │
│                    │             ┌────▼───────────┐   │
│              ┌─────▼──────┐      │ websockets     │   │
│              │ SQLite (WAL)│      │ :8001 /ws      │   │
│              └─────┬──────┘      │ (asyncio thread)│   │
│                    │             └────────────────┘   │
│              ┌─────▼──────┐                           │
│              │ waitress    │                           │
│              │ :8000 REST  │                           │
│              └────────────┘                           │
└──────────────────────────────────────────────────────┘
```

- **REST/HTTP** — waitress (Flask), port `WARD_PORT` (default 8000)
- **WebSocket live-push** — the `websockets` (asyncio) library, port `WARD_WS_PORT` (default 8001), path `/ws`
- **No MQTT anywhere** — `#wardriving` is RF-only. Return path is internet.

## 3. Server Node

- **Hardware**: Heltec V3 (ESP32), firmware 2.7.26+, connected via USB/serial (`/dev/ttyUSB0`, CP210x UART bridge)
- **Role**: `CLIENT_MUTE` (role=1) — receives RF but never **relays** other nodes' packets. CAN originate directed messages (traceroutes, acks).
- **Channel**: `#wardriving` = private SECONDARY channel (index 1), custom 16-byte PSK (`c073baf3665ffabeba9c5765b912bbbe`), `position_precision = 32` (full precision, fw 2.7.1+ feature)
- **Location**: Primary channel location OFF; precise position lives only on the wardriving secondary channel
- **Test node**: NRF52 Heltec HT-n5262G (`/dev/ttyACM0`, fw 2.8.0, role CLIENT) — used for internal testing

## 4. Channel Design

Two distinct concepts (do not conflate):

1. **Frequency Slot** = physical LoRa radio channel (frequency/spreading factor/bandwidth). Must match across ALL nodes. Never fragments a mesh.
2. **Messaging/logical channels** = Name + PSK buckets on top of the shared frequency slot.

⇒ A dedicated logical channel (`wardriving`) does NOT split the RF mesh. It provides a clean namespace for segregating traffic.

**Private secondary channel rules**:
- Full precision (32-bit) requires a strong custom 16-byte PSK — never pair with default/weak key
- Lowest-indexed secondary channel with location ON receives automatic live position broadcasts
- Primary channel location must be OFF (exact position leaked otherwise)
- `per_channel downlink_enabled` must be OFF (prevents MQTT→LoRa injection)
- `lora.hop_limit = 1` for test nodes (contain test traffic)

## 5. REST API Endpoints

| Endpoint | Method | Auth | Purpose |
|---|---|---|---|
| `/api/health` | GET | open¹ | Liveness + counts + DB probe + version |
| `/api/nodes` | GET | open¹ | Positioned nodes, online/offline (2h threshold) |
| `/api/grid[?region=&at=]` | GET | open¹ | Coverage cells (current or historical snapshot) |
| `/api/regions` | GET | open¹ | Named coverage regions with bbox + cell counts |
| `/api/observations[?limit=&actor=]` | GET | open¹ | Recent observations |
| `/api/observations.csv` | GET | open¹ | Full observation export as CSV |
| `/api/stats` | GET | open¹ | Aggregates (riders, drops, dist, hops, retention) |
| `/api/rides` | GET | open¹ | Ride buckets (named + dynamic) |
| `/api/rides/<id>/stats` | GET | open¹ | Per-ride analytics (obs, actors, cells, RSSI, distance) |
| `/api/report` | POST | client key | Wardriver/hearing report |
| `/api/rides` | POST | client key | Create named ride |
| `/api/rides/<id>/end` | POST | client key | Close a ride |
| `/api/sim/run` | POST | client key | Run urban simulator in-process |
| `/api/traceroute?node=` | GET | client key | Meshtastic route trace to node |
| `/api/auth/check` | GET | client key | Validate a key (no side effects) |
| `/api/register` | POST | rate-limited² | Self-serve key issuance (open) |
| `/api/clients` | POST | admin key | Register a device key |
| `/api/admin/*` | GET/POST/DELETE | admin key | Clients, invites, backup, extended health |
| `/` | GET | open | Status page |
| `/client/` | GET | open | PWA coverage map |
| `/admin/` | GET | open³ | Admin page (stats, clients, backup, sim) |

¹ Open on tailnet by default; `WARD_AUTH_READ=1` requires key for reads (public deployments).
² Rate-limited; optional `invite` code can be supplied and consumed.
³ Admin key required for API calls from the admin page.

## 6. WebSocket Protocol

- **Server**: `ws://<host>:<WARD_WS_PORT>/ws`, app-level heartbeat every 30s
- **Client**: exponential backoff reconnect (1s, 2s, 4s… cap 30s, ±33% jitter), auto-reconnect on stale connection (~75s)
- **Messages** (JSON):
  - `{"type": "heard", "obs": {...}, "status": N}` — new observation + coverage status
  - `{"type": "node", "node": {...}}` — node identity/position update
  - `{"type": "heartbeat", "ts": N}` — connection liveness

## 7. Coverage Engine

### Grid aggregation
- **Cell size**: 300m
- **Projection**: equirectangular metre-offset from equator/prime-meridian (sufficient at local scale)
- **Classification**: distinct-listener correlation (≥2 distinct listeners → BIDIR; single → RX; none → DROP)

### Status vocabulary
| Status | Value | Color | Meaning |
|---|---|---|---|
| BIDIR | 1 | #1e7e34 (green) | Confirmed by ≥2 distinct listeners |
| RX | 5 | #17a2b8 (cyan) | Heard by single listener |
| TX | 2 | #fd7e14 (orange) | Packet routed into mesh |
| DEAD | 3 | #6c757d (grey) | Heard but not re-broadcast |
| DISC | 6 | #6f42c1 (purple) | Node discovered/answered |
| TRACE | 7 | #20c997 (teal) | Traceroute reachable |
| DROP | 0 | #bd2130 (red) | No coverage |

### Lifecycle
- **Hysteresis**: proven cell (RX/BIDIR) does NOT flip to DROP on single bad obs — needs `WARD_HYSTERESIS` (default 3) consecutive misses
- **Retention**: `WARD_RETENTION_HOURS` (default 24h) for unproven cells; proven cells persist 7× longer
- **Pruning**: background thread every `WARD_PRUNE_INTERVAL_S` (default 300s)
- **Quality**: 0–3 scale (base from status + sample count bonus − recency penalty), drives fill-opacity heat

## 8. Data Model

### observations
Primary event: "a listener heard a position from an actor at a given time."
```
ts            INTEGER NOT NULL   — unix ms
src           TEXT NOT NULL      — 'rf' | 'app' | 'sim'
app_id        TEXT               — reporting client id
actor_node    INTEGER            — nodenum being observed (sender)
listener_node INTEGER            — nodenum that heard it (server or observer)
lat, lon      REAL               — coordinates
alt           REAL
rssi, snr     REAL
hops          INTEGER
portnum       TEXT               — 'POSITION_APP' | 'NEIGHBORINFO_APP' | etc.
ride_id       INTEGER            — affiliated ride (optional)
observer_role TEXT               — 'server' | 'observer' | 'wardriver'
```

### grid_cells
300m aggregated coverage cells:
```
cell_x, cell_y, cell_size — grid coordinates + resolution
status         INTEGER — COV_* enum
first_ts, last_ts — first/last observation timestamps
sample_count   INTEGER
miss_streak    INTEGER — consecutive DROPs for hysteresis
last_proven_ts INTEGER — last time confirmed (RX/BIDIR seen)
region_id      INTEGER — owning region
```

### nodes
Mesh node identity + position lite cache:
```
node_num    INTEGER UNIQUE
long_name, short_name TEXT
last_lat, last_lon, last_alt REAL
last_seen   INTEGER  — unix ms, monotonic (MAX on upsert)
```

### rides, regions, app_clients, invites
Supporting tables for session tracking, geographic scoping, per-device auth, and invite-based registration.

## 9. Authentication Model

- **Admin key** = `WARD_SECRET` (lives only in systemd unit, outside git). Controls `/api/clients`, `/api/admin/*`.
- **Client keys** = rows in `app_clients`. Each key is revocable independently. Used for `/api/report`, `/api/rides`, `/api/sim/run`, `/api/traceroute`.
- **Self-serve registration** = `POST /api/register` (rate-limited, open). Optional `invite` code can be supplied but is not required. Issued secret auto-saves to localStorage.
- **Read endpoints**: open by default on tailnet; `WARD_AUTH_READ=1` closes them for public deployments.
- **Rate limiting**: per-key+IP token bucket, `WARD_RATE_LIMIT_PER_MIN` (default 1200) + `WARD_RATE_BURST` (default 100).

## 10. PWA Client

- **Map**: MapLibre GL JS 3.6.2
- **Basemap**: Raster tiles (4 sets: OSM, streets-light, streets-dark, satellite), theme-aware auto-switch
- **Grid overlay**: GeoJSON fill + line, never destroyed on theme/tile swap (uses `setTiles`, not `setStyle`)
- **Node markers**: Android-style per-node colored discs (golden-angle hue) + short-ID label, online/offline (2h threshold), tap→popup with traceroute button
- **Session track**: Hollow blue dots + dashed route line (client-side only, not persisted)
- **Themes**: Light/dark/system with localStorage persistence, `prefers-color-scheme` listener
- **History slider**: Timeline scrubber replays `/api/grid?at=<timestamp>` into the map
- **Rides panel**: Create/end named rides, per-ride stats on tap
- **Radio panel**: Web Serial + Web BLE connect buttons, segmented transport selector
- **Self-serve key**: In-panel "Get key" with auto-save to localStorage
- **PWA**: Service worker (network-first app cache), manifest, iOS meta tags, PNG icons (192/512)

### Known client pitfalls
- MapLibre 3.6.2 does NOT parse `hsl()` inside data-driven `["get","color"]` — use hex `#rrggbb`
- MapLibre 3.6.2 has NO `text-background` / `text-radius` (v4 feature) — use circle plate + symbol label for badges
- A symbol layer with `text-field` REQUIRES `glyphs` URL in the style
- Boolean `match` branch labels fail validation — use 0/1 numbers
- `map.setStyle()` wipes all custom sources/layers — swap tiles via `source.setTiles()` instead
- Stale service worker cache serves old JS — bump `CACHE` version in `sw.js` on every client change
- Auto-fit to raw min/max envelope makes coverage invisible (continental outliers) — fit to 2–98 percentile band
- Absolute `/api/...` fetches break behind reverse proxy — derive path-aware APP_BASE from `location.pathname`

## 11. Radio Integration (radio.js)

- **Transport**: Web Serial (desktop Chromium) + Web BLE (mobile/desktop, adaptive)
- **Protocol**: Meshtastic wire format — `0x94 0xC3` + 2-byte BE length + protobuf payload
- **Decode**: Self-contained protobuf reader (varint/fixed32/length-delimited), no external deps
- **Path**: FromRadio → MeshPacket → Data → Position/NodeInfo
- **Tests**: 9 unit tests (Node.js, independent fixture encoding), all passing
- **Hardware status**: Protocol decode verified ✓. Web Serial `requestPort()` requires live user gesture — functional in real browser but not in headless automation. BLE unreliable on this Linux desktop (2.4 GHz congestion).

## 12. Node Presence & Traceroute

- **Online/offline**: Meshtastic threshold = `now - last_seen < NUM_ONLINE_SECS` (2h). Exposed as `WARD_NODE_ONLINE_SECS`.
- **Privacy**: Nodes without a GPS position are omitted from `/api/nodes` (no doxxing).
- **Traceroute**: Server node originates `TRACEROUTE_APP` via `iface.sendTraceRoute` (allowed in CLIENT_MUTE — only relay is forbidden). Firmware rate-limiter applied faithfully (30s cooldown, single in-flight, invalid/self rejection). Routes parsed from RouteDiscovery protobuf via `meshtastic.protobuf.mesh_pb2`.

## 13. Urban Simulator

Deterministic, seeded simulator of wardrivers driving Buffalo street routes through coverage pockets:
- Real Buffalo-area listener coordinates (from live mesh)
- Coverage dead-zones with RSSI −119…−40 dBm, SNR −5…+12 dB
- Hop-1 direct / hop-2 relay
- Feeds through the SAME `RecordingSink` as live ingest (writes DB + fans out WebSocket)
- Accessible via `POST /api/sim/run` (client-auth) and `WARD_INGEST_MODE=sim-urban`

## 14. Operations

- **systemd**: `wardriving.service` (user unit, auto-restart, graceful SIGTERM with WAL checkpoint)
- **Backups**: systemd timer daily 04:30, Python `.backup` API, 14-day retention, integrity-verified snapshots
- **Watchdog**: cron job (every 10 min, no_agent), Telegram alerts on state change, silent when healthy
- **Logging**: rotating log file + journal, request logging middleware
- **Secrets**: `WARD_SECRET` lives ONLY in `~/.config/systemd/user/wardriving.service` (untracked). If it appears in git history, rotate immediately.
- **Deploy**: `deploy/deploy.sh` (checkout + restart + health gate), `deploy/rollback.sh` (restore last-good snapshot)
- **Serial auto-reconnect**: exponential backoff (2s→60s cap), device-absence probe, interface liveness probe

## 15. Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `WARD_DB` | `./wardriving.db` | SQLite database path |
| `WARD_PORT` | `8000` | HTTP/REST port |
| `WARD_WS_PORT` | `8001` | WebSocket live-push port |
| `WARD_INGEST_MODE` | `sim` | `sim`, `sim-urban`, or `serial` |
| `WARD_INGEST_PORT` | `/dev/ttyUSB0` | Serial port of server node |
| `WARD_SECRET` | auto-generated | Admin API auth secret |
| `WARD_AUTH_READ` | off | `1` to require keys on reads |
| `WARD_NODE_ONLINE_SECS` | `7200` | Meshtastic node online window (2h) |
| `WARD_RETENTION_HOURS` | `24` | Unproven cell retention |
| `WARD_PROVEN_RETENTION_HOURS` | `7× retention` | Proven cell retention |
| `WARD_HYSTERESIS` | `3` | Misses before proven cell degrades |
| `WARD_PRUNE_INTERVAL_S` | `300` | Stale-cell sweep interval |
| `WARD_TRACEROUTE_COOLDOWN_MS` | `30000` | Meshtastic traceroute cooldown |
| `WARD_RATE_LIMIT_PER_MIN` | `1200` | Write budget per key/minute |
| `WARD_RATE_BURST` | `100` | Write burst allowance |

## 16. License & Attribution

- **GPL-3.0-or-later**. Compatible with Meshtastic ecosystem (GPL-3.0 firmware, meshtastic-python, meshtastic.js).

## 17. Known Limitations

- `refLat=43°` hardcoded in client cell projection — correct for Buffalo, skewed for other regions
- Web Serial `/dev/ttyACM0` path must match the actual test node; hardcoded port in serial transport
- BLE testing unreliable on this Linux desktop (2.4 GHz Wi-Fi congestion)
- iOS stays internet-report-only for v1 — Web Serial/Web BLE not available on iOS Safari
- Auto-fit uses 2–98 percentile — a single-cell cluster may still fit too wide
- Network-first service worker caches `app.js` — stale clients need cache-clear + SW update
- `observer_role` only populated for new observations after 2026-08-13 fix; historical data remains null