# Deployment Guide

How to install, configure, and run the wardriving server on a Linux box
(self-hosted; Tailscale for HTTPS hand-testing). Written for a fresh checkout.

## 0. How comparable projects deploy (and what this project does)

Three well-known self-hosted Meshtastic services solve a similar problem: one
long-running process bound to **one radio**, config via a file or env, kept
alive by a service manager. It is worth copying that shape.

| Project | What it is | Recommended deploy | Radio link |
|---|---|---|---|
| **MeshMonitor** (Yeraze) | web dashboard for a mesh (React/Node) | **Docker Compose** (`ghcr.io/yeraze/meshmonitor`), also Helm/K8s, Proxmox LXC, bare-metal Node 20+ | TCP `:4403`; a **serial-bridge sidecar** (`ghcr.io/yeraze/meshtastic-serial-bridge`) exposes a USB radio as TCP; `meshtasticd` virtual node for testing |
| **meshing-around** (SpudGunMan) | feature-rich mesh BBS / bot (Python) | **`install.sh`** (builds the venv + systemd automation); a Docker image is also provided | serial, TCP or BLE — set in `config.ini` |
| **TC2-BBS-mesh** (TheCommsChannel) | BBS bulletins / mail (Python) | venv + `config.ini`, run by a **systemd service** (`mesh-bbs.service`, `User=pi`); Docker image on Docker Hub | serial (`/dev/ttyUSB0`) or TCP; radio role Client / Router_Client |

Common thread: **one process ⇄ one radio**, a **service manager** keeps it
running, and the **interface is configurable** (serial vs TCP). Container images
are popular, but every project still documents a bare/systemd path, because the
radio is usually a USB device on the same host.

**What this project does** — the same shape, tuned for a host with the radio on USB:

- **Python + pinned lock** (`requirements.lock`) in a local `.venv` — no Docker
  required (a serial device plus a SQLite file are simpler to run directly). A
  container image is also provided for those who prefer isolation — see §2b.
- **Per-user systemd unit** — no root needed.
- **Config via `WARD_*` env** (never a tracked secret): `WARD_INGEST_MODE`
  (`serial` | `tcp` | `ble` | `sim`), `WARD_INGEST_PORT` (a device such as
  `/dev/ttyUSB0`, or a TCP target `host` / `host:4403`), `WARD_PORT`,
  `WARD_WS_PORT`, `WARD_SECRET`.
- **One-shot installer**: `deploy/setup.sh` (see §2). It clones/updates, builds
  the venv, generates `WARD_SECRET`, writes the unit and waits for health; it is
  idempotent, and `--no-service` / `--dry-run` make it safe to rehearse.
- **`sim` mode** runs with no radio at all (`--ingest-mode sim`) — handy for a
  first look or CI.

### Running alongside MeshMonitor (one radio, two services)

Two processes cannot open the same serial device. To share one radio with
MeshMonitor, use its **serial-bridge** (or a `meshtasticd` virtual node), which
exposes the device on TCP `:4403`, and point this server at that socket:

```bash
deploy/setup.sh --ingest-mode tcp --ingest-port 127.0.0.1:4403
```

The `Wardriving` channel is provisioned once across the mesh (enable
`WARD_AUTO_PROVISION=1`, or add the channel from the app) — the same provisioning
model the BBS projects document.

## 1. Prerequisites

- Linux with `systemd` (user units) and `python3.11+`
- The login user must be in the `dialout` group for serial access:
  `sudo usermod -aG dialout $USER` then re-login
- (Optional but recommended) Tailscale for HTTPS: `tailscale serve`

## 2. Install

### Quick install (recommended)

```bash
unset PYTHONPATH
deploy/setup.sh                                  # serial on /dev/ttyUSB0, ports 8000/8001
deploy/setup.sh --ingest-mode sim --dry-run      # rehearse with no radio, then drop --dry-run
deploy/setup.sh --ingest-mode tcp --ingest-port 127.0.0.1:4403   # node reachable over TCP
```

`deploy/setup.sh` is idempotent and reuses an existing checkout, venv, database
and `WARD_SECRET`. Its end-to-end behaviour is covered by `deploy/test-setup.sh`
(sandboxed: high ports, `sim` mode, touches no real service).

### Manual install

```bash
git clone <repo> ~/wardriving-server
cd ~/wardriving-server
python3 -m venv .venv
unset PYTHONPATH   # this shell may export a parent PYTHONPATH that breaks pip
.venv/bin/pip install -r requirements.lock   # reproducible, fully pinned
```

> If the project dir has spaces, create a space-free symlink for systemd:
> `ln -s "/path/with spaces/wardriving-server" ~/wardriving-server`

## 2b. Docker / Compose (alternative to systemd)

Prefer containers? The image runs the **same process** (`python -m wardriving`)
with config entirely from `WARD_*` env — a one-container deploy in the same style
as MeshMonitor.

```bash
cp .env.example .env      # edit it; .env is gitignored
docker compose up -d
docker compose logs -f
curl -s localhost:8000/api/health     # {"ok":true,...}
```

- **No radio yet?** The default `WARD_INGEST_MODE=sim` starts and serves with no
  hardware — good for a first look or CI.
- **Radio on this host's USB:** set `WARD_INGEST_MODE=serial`, then uncomment the
  `devices:` + `group_add: [dialout]` lines in `compose.yaml`.
- **Radio elsewhere / shared with MeshMonitor:** run MeshMonitor's serial-bridge
  (or `meshtasticd`), set `WARD_INGEST_MODE=tcp` and
  `WARD_INGEST_PORT=host.docker.internal:4403`, and uncomment the `extra_hosts`
  `host-gateway` line.
- **Set `WARD_SECRET`** in production — otherwise a random secret is generated on
  each start and clients must re-key.
- Host ports default to 8000/8001; change `WARD_HTTP_PORT` / `WARD_WS_HOST_PORT`
  to run beside other services. **Live convention (this box):** prod
  `:8000`/`:8764`, dev `:8010`/`:8774`. The WS host port is **not** 8001 on this
  box (the live prod unit sets `WARD_WS_PORT=8764`; host port 8001 is occupied
  by an unrelated process) — always set `WARD_WS_HOST_PORT` explicitly when
  running a container beside the live services.

Sandboxed self-test: `deploy/test-docker.sh` builds the image, runs it in `sim`
mode on high ports (8300/8301), asserts health, and tears down — it never touches
a running service.

> systemd vs Docker: the unit is lighter on a host that owns the radio (direct
> `/dev` access, no daemon); the container is easier to isolate and run beside
> other services. Both run the identical code path.

## 2c. Container run mode (close-out, t_52f503a4)

The container runs the same `python -m wardriving` process. Config is entirely
`WARD_*` env (see `.env.example`). The container listens internally on
8000 (REST) / 8001 (WebSocket); host ports come from `WARD_HTTP_PORT` /
`WARD_WS_HOST_PORT` (compose maps them to the internal ports).

**DB storage — two layouts:**

| Layout | DB path | Who writes it | Backup |
|---|---|---|---|
| Named volume (default, compose) | `/data/wardriving.db` in the `wardriving-data` volume | container only | `backup.py --db /data/wardriving.db` from a second container mounting the volume (see §4) |
| Bind-mount (optional) | host dir mounted at `/data`, e.g. `${WARD_DATA_DIR:-./data}:/data` via a compose override | container writes the host dir | in-tree `backup.py` sees the file directly (set `WARD_DB`/`WARD_BACKUP_DB` to the host path) |

Named volume is the recommended default: the DB survives `docker compose down`
(volume kept) and is only removed by `down -v`. WAL (`-wal`/`-shm`) lives in
the volume alongside the main file — never bind-mount a single `.db` file
alone, or the WAL sidecars are lost on container removal.

**Ingest modes in the container:**

- `sim` — no radio; default. Good for first look / CI.
- `tcp` — a node/bridge elsewhere (MeshMonitor serial-bridge, `meshtasticd`,
  or this project's shared TCP mesh bridge, `docs/MESH-BRIDGE.md`). Set
  `WARD_INGEST_MODE=tcp`, `WARD_INGEST_PORT=host.docker.internal:4403`
  (or `127.0.0.1:4403` from the host network), and uncomment the
  `extra_hosts: host-gateway` block in `compose.yaml`.
- `serial` — radio on this host's USB: set `WARD_INGEST_MODE=serial`, then
  uncomment the `devices:` + `group_add: [dialout]` block in `compose.yaml`
  (host device from `WARD_SERIAL_DEVICE`, default `/dev/ttyACM0`, mapped to
  `/dev/ttyUSB0` inside). Verify with
  `docker compose exec wardriving ls -l /dev/ttyUSB0`.
- Shared TCP mesh bridge (dev + prod ears on one node): the `mesh-bridge`
  compose profile (`--profile bridge up -d mesh-bridge`) owns the USB node
  and fans the stream out on `127.0.0.1:4403`; consumers use
  `WARD_INGEST_MODE=tcp` + `WARD_INGEST_PORT=127.0.0.1:4403`. Full topology,
  bake-off evidence and failover matrix: `docs/MESH-BRIDGE.md`.

**Tailscale port notes:** Tailscale Funnel / `tailscale serve` proxies host
ports, so a container deploy must publish the **same host ports** as the
systemd deploy it replaces: prod `:8000` (REST) and `:8764` (WS), dev
`:8010` and `:8774`. Do not move the container to the compose defaults
(8000/8001) on this box — 8001 is occupied and the funnel/proxy paths point
at 8764/8774. The container's internal ports stay 8000/8001; only the host
mapping changes.

## 3. systemd user service

Copy the unit template and edit it:

```bash
mkdir -p ~/.config/systemd/user
cp systemd/wardriving.service ~/.config/systemd/user/
# EDIT: set WARD_SECRET to a strong random value (e.g. openssl rand -hex 24)
systemctl --user daemon-reload
systemctl --user enable --now wardriving.service
```

Verify: `systemctl --user status wardriving.service` → active;
`curl -s localhost:8000/api/health` → `{"ok":true,"db_ok":true,...}`.

The unit template intentionally does NOT contain a real secret — the live
secret lives only in `~/.config/systemd/user/wardriving.service` (untracked).

## 4. Backups (automatic)

```bash
cp ~/wardriving-server/backup.sh /dev/null  # (script lives in the repo)
systemctl --user daemon-reload
systemctl --user enable --now wardriving-backup.timer
# manual: systemctl --user start wardriving-backup.service
# snapshots: ls ~/wardriving-backups/
```

Daily 04:30 backups, integrity-verified, 14-day retention.

**Container (volume) DBs:** `backup.py` takes a configurable source —
`--db` > `$WARD_BACKUP_DB` > `$WARD_DB` > in-tree `wardriving.db`. For a
container on the named volume, run the backup from a second container that
mounts the volume (read-WRITE — a WAL db opened `mode=ro` still needs a
writable `-shm` file, so a `:ro` mount fails with "unable to open database
file"):

```bash
docker run --rm --user 0 -v wardriving_wardriving-data:/data -v "$HOME/wardriving-backups":/backup \
  wardriving:latest python /app/backup.py --db /data/wardriving.db --dest /backup
```

The image ships `backup.py` (see `Dockerfile`). Snapshots land in
`~/wardriving-backups` — the same directory the nightly NAS backup
(`~/hermes-nas-backup.sh`) rsyncs to the Dell NAS, so container DBs are
covered by the offsite backup without any change to the NAS script's
layout. Proven end-to-end by `deploy/test-container-backup.sh`
(`BACKUP-VOLUME-OK`): marker seeded in a volume DB → snapshot carries the
marker, `integrity_check=ok`.

## 5. HTTPS via Tailscale (hand-testing)

```bash
tailscale serve --bg --https=443 --set-path /ward http://127.0.0.1:8000
tailscale serve --bg --https=443 --set-path /ward/ws http://127.0.0.1:8764
```

> Live convention on this box: prod WS is host port **8764** (the live unit
> sets `WARD_WS_PORT=8764`); dev is **8774**. The 8001 in older examples is
> the *container-internal* WS port / a fresh-box default — on this box 8001
> is occupied by an unrelated process. A container deploy must publish
> `WARD_WS_HOST_PORT=8764` (prod) / `8774` (dev) so the funnel paths keep
> working (see §2c).

Client URL: `https://<host>.<tailnet>.ts.net/ward/client/`
Admin URL: `https://<host>.<tailnet>.ts.net/ward/admin/`

> The WS proxy path must be set for live updates through the proxy; the client
> auto-detects it (APP_BASE logic). Keep the root path for something else.

## 6. Deploying updates

```bash
deploy/deploy.sh            # deploy main, restart, wait for health
deploy/deploy.sh v1.1.0     # deploy a tag
deploy/rollback.sh          # restore the last-good snapshot
```

Snapshots: `~/.local/share/wardriving/releases/`.

## 7. Client cache busting

The PWA service worker caches `app.js`/`theme.js`/`sw.js`. After any client
change, **bump `CACHE` in `wardriving/static/client/sw.js`** (e.g.
`wardriving-v8` → `wardriving-v9`). Forgetting this causes stale-client
"grid error" style mysteries that a hard refresh fixes.

## 8. Fresh-install checklist

- [ ] `dialout` group membership for the service user
- [ ] `WARD_SECRET` set to a fresh random value in the user unit
- [ ] `wardriving-backup.timer` enabled
- [ ] Tailscale `/ward` + `/ward/ws` paths configured
- [ ] `WARD_AUTH_READ` decided (off for tailnet, on for public)
- [ ] Client URL tested with `?key=<secret>` once (persists to localStorage)

## 9. Rollback: container → systemd (one command)

`deploy/rollback-to-systemd.sh` stops the compose project (named volume
**kept** — the container DB stays recoverable), starts the systemd user
service, and waits for `/api/health`:

```bash
# DEV (proven by deploy/test-container-rollback.sh, ROLLBACK-OK):
deploy/rollback-to-systemd.sh --project wardriving-rollbacktest \
    --service wardriving-dev.service --health http://127.0.0.1:8010/api/health
# Prod shape (same script, prod unit/ports):
deploy/rollback-to-systemd.sh --project wardriving \
    --service wardriving.service --health http://127.0.0.1:8000/api/health
```

Semantics: the systemd service reads its own in-tree DB (`WARD_DB` in the
unit: `~/wardriving-server/wardriving.db` prod, `~/wardriving-dev/wardriving-dev.db`
dev) in WAL mode — unchanged by the container. The container's volume DB is
a *separate* database; if the container accumulated data you need, back it
up first (§4) before rolling back. Tested on DEV: container served
`:8010/:8774` in `sim` mode, rollback restored the systemd service with
`ingest_mode=tcp` (mesh bridge) and `journal_mode=wal` on
`wardriving-dev.db`, no container left running.

## 10. Prod container cutover — HUMAN-GATED, NOT EXECUTED

Do **not** flip prod to the container until Gregory confirms. Exact future
cutover commands (run only on approval; backup the in-tree DB first):

```bash
cd /home/agent/wardriving-server
# 1. Snapshot the in-tree DB (WAL-safe) and confirm it is intact:
./.venv/bin/python backup.py --db "$HOME/wardriving-server/wardriving.db"
# 2. Stop the systemd service (frees :8000/:8764 and the radio):
systemctl --user stop wardriving.service
# 3. Start the container on the PROD host ports, TCP ingest via the bridge:
WARD_HTTP_PORT=8000 WARD_WS_HOST_PORT=8764 WARD_INGEST_MODE=tcp \
  WARD_INGEST_PORT=host.docker.internal:4403 WARD_SECRET="$(grep '^WARD_SECRET' ~/.config/systemd/user/wardriving.service | cut -d= -f2-)" \
  docker compose up -d
# 4. Verify: health on :8000, ingest_mode=tcp, watchdog connected; watch ~15 min.
curl -s http://127.0.0.1:8000/api/health
```

Rollback from that cutover is §9 with `--project wardriving --service
wardriving.service --health http://127.0.0.1:8000/api/health`. The
`wardriving.service` unit is left installed (not disabled) until the
container has proven itself in prod, so rollback is always available.
