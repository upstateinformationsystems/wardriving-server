# Wardriving Server for Meshtastic

A self-hosted, web-first coverage/wardriving server for Meshtastic meshes.
A passive server-node "ear" ingest RF position traffic, wardriver/observer apps report over the internet,
and a live map shows coverage cells, node presence, and route traces.

**Status: production-ready MVP.** 479 pytest tests, admin page, backups,
watchdog, graceful shutdown, per-client auth.

## License

GPL-3.0-or-later. See [LICENSE](./LICENSE).

The `wardriving-native-*.apk` binaries served under `/client/` are built from
the separate **wardriving-native** repository; they are likewise
GPL-3.0-or-later.

**Source offer (GPLv3 §6).** Wardriving is free software licensed
GPL-3.0-or-later. The complete corresponding source for every build we
distribute — including all dependencies and modifications — is available at
no charge to anyone, in this repository and at the project's open-source
page, **https://buffalora.org/opensource/**, which links every Wardriving
repository. This paragraph is the written offer accompanying those
distributions.

## Attribution / NOTICE

This project depends on the **Meshtastic** Python SDK, which is
GPL-3.0-licensed; hence this project is also GPL-3.0 to remain compatible.

## Security & contributing

See [SECURITY.md](./SECURITY.md) for supported versions, the private/tailnet
deployment assumptions (open registration, read-auth, reverse-proxy headers),
and how to report a vulnerability. See [CONTRIBUTING.md](./CONTRIBUTING.md) to
build, test, and contribute, and the [docs index](./docs/README.md) for
deployment, operations and design notes. This project follows the
[Code of Conduct](./CODE_OF_CONDUCT.md).

## Quick start (no radio — simulator mode)

```bash
python3 -m venv .venv
unset PYTHONPATH && .venv/bin/pip install -r requirements.txt   # or requirements.lock (pinned)
WARD_INGEST_MODE=sim WARD_INGEST_PORT=/dev/null python -m wardriving
# REST on :8000, WS live-push on :8001; open http://127.0.0.1:8000/client/
```

## With a real node (server node, CLIENT_MUTE)

Plug a Meshtastic radio in via USB/serial, then:

```bash
WARD_INGEST_MODE=serial WARD_INGEST_PORT=/dev/ttyUSB0 python -m wardriving
```

The server node should be configured as **CLIENT_MUTE** role: it ingests from
RF and never *relays* others' packets (it may still originate its own directed
messages, e.g. traceroute probes).

## Serving model

Two long-lived listeners in one process, sharing one Hub + DB so live events
are exactly the observations written by ingest/app:

- **REST/HTTP** — `waitress` (Flask), port `WARD_PORT` (default 8000)
- **WebSocket live-push** — the `websockets` (asyncio) library, port
  `WARD_WS_PORT` (default 8001), path `/ws` (30s app-level heartbeat)

No MQTT anywhere; `#wardriving` is RF-only per DESIGN.md.

## Pages & endpoints

- `GET /` — status page
- `GET /client/` — PWA coverage map (MapLibre: grid, nodes, rides, history)
- `GET /admin/` — admin page (needs admin key): stats, clients, backup, sim
- `GET /api/health` — liveness + counts + obs time range
- `GET /api/nodes` — positioned nodes, online/offline (Meshtastic 2h logic)
- `GET /api/grid[?region=&at=]` — coverage cells (+ region/history scoping)
- `GET /api/regions`, `GET /api/rides`, `GET /api/rides/<id>/stats`
- `GET /api/observations[?limit=&actor=]`, `GET /api/observations.csv`
- `GET /api/stats` — aggregates incl. retention carve-out
- `GET /api/auth/check` — validate a key (no side effects)
- `POST /api/report` (auth) — wardriver/observer reports a hearing
- `POST /api/clients` (admin auth) — register a device key
- `POST /api/rides`, `POST /api/rides/<id>/end` (auth) — named rides
- `POST /api/sim/run` (auth) — run the urban simulator in-process
- `GET /api/traceroute?node=…` (auth) — Meshtastic route trace
- `GET|POST|DELETE /api/admin/*` (admin key only) — clients, backup, health

## Authentication

- **Admin key** = `WARD_SECRET`. Required for `/api/admin/*`, `/api/clients`.
- **Client keys** = rows in `app_clients`. Register via
  `python wardriving-cli.py --key <ADMIN_SECRET> register --name <device>`.
  Used for report/rides/sim/traceroute writes. Revocable independently.
- Read endpoints are open by default; set `WARD_AUTH_READ=1` to require a key
  for reads too (public deployments).
- Rate limiting on write endpoints: `WARD_RATE_LIMIT_PER_MIN` (default 1200),
  `WARD_RATE_BURST` (default 100).

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `WARD_INGEST_PORT` | `/dev/ttyUSB0` | Serial port of the server node |
| `WARD_INGEST_MODE` | `sim` | `sim`, `sim-urban`, or `serial` |
| `WARD_DB` | `./wardriving.db` | SQLite database path (WAL mode) |
| `WARD_PORT` | `8000` | HTTP/REST port (waitress) |
| `WARD_WS_PORT` | `8001` | WebSocket live-push port |
| `WARD_SECRET` | auto | Admin API auth secret |
| `WARD_AUTH_READ` | off | `1` to require keys on reads |
| `WARD_NODE_ONLINE_SECS` | `7200` | Meshtastic node online window (2h) |
| `WARD_RETENTION_HOURS` | `24` | Unproven cell retention (prod: 720) |
| `WARD_PROVEN_RETENTION_HOURS` | `7×` | Proven-cell retention (prod: 5040) |
| `WARD_HYSTERESIS` | `3` | Misses before a proven cell degrades |
| `WARD_PRUNE_INTERVAL_S` | `300` | Stale-cell sweep interval (prod: 600) |
| `WARD_TRACEROUTE_COOLDOWN_MS` | `30000` | Meshtastic traceroute cooldown |
| `WARD_RATE_LIMIT_PER_MIN` | `1200` | Write budget per key/minute |
| `WARD_RATE_BURST` | `100` | Write burst allowance |
| `WARD_STATE_DIR` | `~/.local/state/wardriving` | Rotating log location |

## CLI

```bash
python wardriving-cli.py health          # server health
python wardriving-cli.py stats           # aggregates
python wardriving-cli.py rides           # ride buckets
python wardriving-cli.py obs             # recent observations
python wardriving-cli.py grid            # grid status summary
python wardriving-cli.py --key <ADMIN> register --name <device>   # device key
```

## Testing

```bash
make test      # full pytest suite (needs venv)
make lint      # ruff (if installed)
```

For a reproducible dev/test environment, install `requirements-dev.lock` (this
is what CI installs): `.venv/bin/pip install -r requirements-dev.lock`.

See `docs/DEPLOYMENT.md` for systemd + Tailscale install, `docs/RUNBOOK.md`
for day-2 operations (backup/restore, watchdog, common failures).
