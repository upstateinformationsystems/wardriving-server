# Shared TCP mesh bridge — one node, many ears

Status: **DEV-proven 2026-12-21** (kanban t_336c3bb4). PROD still runs
direct-USB; the prod switchover below is written up but **NOT executed** —
it waits for Gregory's explicit go-ahead.

## What this is

The Meshtastic firmware supports **one PhoneAPI session per node**
(meshtastic/firmware#12169, maintainer-confirmed Oct 2026: "Phone api
supports one device"). Two processes opening the same radio — or the same
dumb serial relay — fight each other; the second connection kicks the first.
A **broker** is the only supported way to share one node: it owns the single
radio session and fans the stream out over TCP to any number of clients.

We use [`skrashevich/go-meshtastic-serial2tcp`][bridge] (image pinned by
digest in `compose.yaml`, service `mesh-bridge`; label says 0.3.0, rev
`163a12a`). It holds the radio session, serves `want_config` handshakes
from cache, absorbs `FromRadio.rebooted` so clients never tear down, drops
stalled clients instead of stalling the fan-out, and promotes a secondary
client to primary when the primary disconnects.

[bridge]: https://github.com/skrashevich/go-meshtastic-serial2tcp

```
                 ┌──────────────────────────────────────────────┐
 [USB node] ───► │ mesh-bridge-dev (sole owner of the serial)   │
 a29a /dev/ttyACM1│ TCP :4403 on 127.0.0.1 only                  │
                 └───────┬──────────────────────┬───────────────┘
                         │ TCP (primary)       │ TCP (secondary)
                 ┌───────▼───────┐      ┌──────▼────────┐
                 │ wardriving DEV │      │ wardriving PROD│   ← future, see
                 │ :8010/:8774    │      │ :8000/:8764    │     "Prod switchover"
                 └───────────────┘      └───────────────┘
```

Current DEV wiring (2026-12-21):

- Bridge container `mesh-bridge-dev` holds the DEV node **a29a on
  `/dev/ttyACM1`** (the task card says ttyACM0; the device re-enumerated to
  ACM1 — the unit file and compose default reflect reality).
- `wardriving-dev.service` consumes the feed over TCP via drop-in
  `~/.config/systemd/user/wardriving-dev.service.d/ingest-tcp.conf`
  (`WARD_INGEST_MODE=tcp`, `WARD_INGEST_PORT=127.0.0.1:4403`). The base unit
  still says `serial /dev/ttyACM1` — the drop-in overrides it.
- PROD is untouched: `wardriving.service` still runs
  `WARD_INGEST_MODE=serial`, `WARD_INGEST_PORT=/dev/ttyUSB0` (Heltec V3).

## Starting / stopping (DEV)

```sh
cd /home/agent/wardriving-dev
docker compose --profile bridge up -d mesh-bridge     # start (restart: unless-stopped)
docker compose --profile bridge stop mesh-bridge      # stop (releases the USB device)
docker logs -f mesh-bridge-dev                        # session/promotion/healthcheck traffic
```

Env knobs (`.env` or shell, all optional — defaults in `compose.yaml`):

| Variable | Default | Meaning |
|---|---|---|
| `WARD_BRIDGE_SERIAL_DEVICE` | `/dev/ttyACM1` | host USB node the bridge owns |
| `WARD_BRIDGE_TCP_PORT` | `4403` | host loopback port (binds 127.0.0.1 only) |
| `WARD_BRIDGE_BAUD` | `115200` | serial baud |
| `WARD_BRIDGE_CONTAINER_NAME` | `mesh-bridge-dev` | container name |

Consumer side (any wardriving instance): `WARD_INGEST_MODE=tcp` +
`WARD_INGEST_PORT=127.0.0.1:4403`. The server's `TCPIngest` +
`MeshIngest` supervision handle connect, gap-then-resume and backoff
(see Failover matrix).

Known harmless quirks (observed 2026-12-21): the container healthcheck
(`--healthcheck`, every 10 s) connects and disconnects as a TCP client and
shows up in the logs; the internal web UI starts on container port 9080 even
with `WEB_UI=false` (not published to the host — no external exposure);
mDNS registration is on by default (host-local only).

## Bake-off evidence (2026-12-21, live a29a node)

Two independent `meshtastic.TCPInterface` clients (the exact stack the server
uses for TCP ingest) connected simultaneously via
`tools/bridge-fanout-probe.py`:

- Both handshook to the **same node** (`my_node=2216030517`); client0 became
  primary, client1 secondary.
- 180 s window: **6 packets seen by each client, identical sets, zero
  divergence** (`only_a=[] only_b=[]`, verdict PASS —
  `.hermes/.../t_336c3bb4/bakeoff-results.json`, 2026-12-21T00:06Z).
- Bridge promotion on primary disconnect observed live (twice during the
  failover drill).

## Failover matrix

Drill performed 2026-12-21 ~00:12 UTC: the bridge container's process was
killed (`kill <container PID 1>`) while the DEV server and a raw probe client
were connected.

| Failure | What the bridge does | What each consumer does | Recovery |
|---|---|---|---|
| **Bridge process/container dies** | Docker `restart: unless-stopped` revives it (drill: killed 00:12:33, container running again 00:12:34 — ~1 s outage). On restart it re-opens serial (HUPCL disabled → node does NOT reboot on port open/close) and serves handshakes from cache. | **Wardriving server (DEV/PROD):** detects `reader thread exited`, logs `link lost ... reconnecting`, reconnects with backoff (2 s base → 60 s cap). Drill: fully reconnected 00:12:38, `reconnects=1`, no service restart. **Raw TCPInterface clients:** auto-reconnect on clean close ONLY; if the 1 s re-attempt hits a still-down bridge (ECONNREFUSED) the reader thread dies and the client goes deaf while the process lives (drill-proven). Wrap raw clients in supervision (see `tools/bridge-fanout-probe.py --client-id`, which does exactly this). | Automatic. Packets received during the gap are lost (no replay) — same gap semantics as a radio outage; ingest dedup handles overlaps. |
| **Bridge deleted / left stopped** | — | Consumers retry forever with backoff; `/api/health` watchdog shows `connected=false`, `last_rx_ago_s` grows. | Manual: `docker compose --profile bridge up -d mesh-bridge`. Consumers resume on the next backoff tick, no restart needed. |
| **Radio dies / is unplugged** | Serial side errors → `RECONNECT_DELAY=5s` loop waits for the device node to return, then resumes (re-disables HUPCL). | Silent feed: no packets arrive, watchdog `last_rx_ago_s` grows; the server's RF-silence tripwire (45 min) parks the link as CRITICAL. Sessions are NOT torn down by the bridge. | Plug the node back in → bridge re-acquires within ~5 s → feed resumes; consumers need no action. |
| **Radio reboots** | Absorbs `FromRadio.rebooted=true` (never forwards it — client libs treat it as teardown). | No teardown; re-handshake is cache-served. | Automatic. |
| **One consumer disconnects / stalls** | Other clients unaffected; a stalled client is dropped (bounded per-client buffer) instead of stalling the fan-out. If the **primary** disconnects, the next client is promoted automatically (observed live). | The disconnected consumer just reconnects whenever it likes. | Automatic. Read-only ingest means promotion is harmless. |
| **Both consumers down, bridge up** | Holds the radio session idle; serial stays open. | — | Consumers reconnect at will. |

### Direct-USB fallback (manual, by design)

There is deliberately **no script** for the fallback — it touches live
ingest config, so it is a documented two-step (order matters: the bridge must
release the USB device before a direct-serial server can open it):

```sh
# DEV example — roll the dev server back to direct serial:
cd /home/agent/wardriving-dev
docker compose --profile bridge stop mesh-bridge        # 1. free /dev/ttyACM1
rm ~/.config/systemd/user/wardriving-dev.service.d/ingest-tcp.conf
systemctl --user daemon-reload && systemctl --user restart wardriving-dev
curl -s localhost:8010/api/health | python3 -m json.tool | grep -E 'ingest_mode|connected'
# expect: "ingest_mode": "serial", watchdog "connected": true
```

The same pattern applies to PROD (stop the bridge holding the prod node, then
remove the prod drop-in — see below). The server's serial ingest auto-detects
the device and reconnects with backoff if the radio is briefly absent.

## Prod switchover — REVERSIBLE, **NOT EXECUTED** (awaits Gregory)

Preconditions: this card's bake-off (done), Gregory's explicit approval.
Topology choice at switchover time:

- **Option A (shared prod node — Gregory's failover ask):** the bridge owns
  the PROD node (Heltec V3, `/dev/ttyUSB0`); PROD *and* DEV both consume it
  over TCP. DEV's own a29a ear (and its bridge) can stay as-is on ACM1 —
  two bridges, one per node, each sole owner of its own device.
- **Option B (single node, two bridges → one bridge):** same as A but DEV
  drops its a29a ear and points at the prod node's feed.

Procedure (Option A; every step reversible):

1. **Prepare the bridge for the prod node** (second container, next port —
   the dev bridge keeps ACM1 on 4403):

   ```sh
   docker run -d --name mesh-bridge-prod --restart unless-stopped \
     -p 127.0.0.1:4404:4403 \
     -e SERIAL_DEVICE=/dev/ttyUSB0 -e BAUD_RATE=115200 -e TCP_PORT=4403 -e WEB_UI=false \
     --device /dev/ttyUSB0:/dev/ttyUSB0 \
     ghcr.io/skrashevich/go-meshtastic-serial2tcp@sha256:fa9ece61f742ca4c9d0cc7e0b3c43eb2bccad87cfd17d673187f64fdd972dc50
   ```

2. **Stop PROD, hand the device over** (the bridge must be the sole owner):

   ```sh
   systemctl --user stop wardriving.service
   docker start mesh-bridge-prod   # (or it was started in step 1 AFTER the stop)
   docker logs mesh-bridge-prod    # expect "Connected to: /dev/ttyUSB0"
   ```

   Correct order in practice: stop the unit FIRST, then start the container —
   the container cannot open a device the prod server still holds.

3. **Point PROD at the bridge** (drop-in, exactly like DEV's):

   ```sh
   cat > ~/.config/systemd/user/wardriving.service.d/ingest-tcp.conf <<'EOF'
   # Shared TCP mesh bridge ingest (prod switchover, date/approval here).
   # Rollback: rm this file + daemon-reload + restart (bridge must be stopped first).
   [Service]
   Environment=WARD_INGEST_MODE=tcp
   Environment=WARD_INGEST_PORT=127.0.0.1:4404
   EOF
   systemctl --user daemon-reload && systemctl --user restart wardriving.service
   ```

4. **Verify:** `curl -s localhost:8000/api/health` →
   `"ingest_mode": "tcp"`, watchdog `connected: true`, `rx_pkts` advancing;
   bridge logs show the prod server connected (and any DEV consumer as
   secondary). Watch ~15 min before declaring success.

5. **(Optional) share with DEV:** change DEV's drop-in
   `WARD_INGEST_PORT` to `127.0.0.1:4404` and restart `wardriving-dev.service`
   — DEV then hears the same mesh as PROD. (Or leave DEV on its own a29a
   bridge — both are valid; this is Gregory's call.)

### Rollback (prod, one block, restores exact pre-switchover state)

```sh
docker stop mesh-bridge-prod && docker rm mesh-bridge-prod   # free /dev/ttyUSB0
rm ~/.config/systemd/user/wardriving.service.d/ingest-tcp.conf
systemctl --user daemon-reload && systemctl --user restart wardriving.service
curl -s localhost:8000/api/health | python3 -m json.tool | grep -E 'ingest_mode|connected'
# expect: "ingest_mode": "serial", watchdog "connected": true  (direct-USB restored)
```

Notes:

- PROD tapback is currently OFF (`wardriving.service.d/tapback.conf`), so PROD
  never transmits; `READ_ONLY_CLIENTS` stays at the bridge default (false) so
  tapback/say-once keep working if re-enabled — with the bridge, a secondary
  client MAY transmit; only the primary's TX matters for mesh etiquette.
- The prod web tier (`wardriving-web`, gunicorn) and HTTPS proxy are
  unaffected — they read the DB/WS, not the radio.
- Prod keep-the-ear-alive behavior is identical to today: gaps are lost,
  dedup handles overlap, the silence tripwire is unchanged.

## Testing tooling

`tools/bridge-fanout-probe.py` (DEV tree):

- **Bake-off:** `--clients 2 --seconds N` — spawns N independent TCP clients,
  records every packet, asserts identical streams in the shared window
  (exit 0 = PASS). Used for the evidence above.
- **Second consumer / drill:** `--client-id X --seconds N` — one supervised
  long-lived client (rebuilds the interface if the reader thread dies —
  required for raw clients across a full outage; see Failover matrix).

Ledger: `GATES.mesh-bridge.md` (repo root) — bake-off + failover evidence.