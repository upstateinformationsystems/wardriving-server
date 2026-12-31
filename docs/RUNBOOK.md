# Runbook — day-2 operations

Quick reference for the common operations and failure modes of the wardriving
server. Assume `~/wardriving-server` is the checkout.

## Health checks

```bash
systemctl --user is-active wardriving.service      # active = up
curl -s localhost:8000/api/health                  # ok, db_ok, counts
curl -s localhost:8000/api/stats | head            # aggregates
journalctl --user -u wardriving.service -n 50      # recent logs
tail -50 ~/.local/state/wardriving/wardriving.log  # rotating log file
```

## Watchdog

A cron watchdog (`wardriving_watchdog.py`, every 10 min, no_agent) pings
Telegram **only on state change**: service down / health unhealthy / WS port
gone / ingest stalled 4h+. Silent when healthy. Recovery is announced too.

## Backup & restore

```bash
# backup (automatic daily at 04:30, manual trigger):
systemctl --user start wardriving-backup.service
ls -lt ~/wardriving-backups/                        # snapshots + integrity

# restore:
#   1. stop the service:            systemctl --user stop wardriving.service
#   2. pick a snapshot:             SNAP=$(ls -t ~/wardriving-backups/*.db | head -1)
#   3. copy it over the live DB:    cp "$SNAP" ~/wardriving-server/wardriving.db
#   4. remove stale WAL/shm:        rm -f ~/wardriving-server/wardriving.db-wal
#                                   rm -f ~/wardriving-server/wardriving.db-shm
#   5. start:                       systemctl --user start wardriving.service
```

## Common failures

### "grid error" in the Server row of the client
Stale service worker cached an old `app.js`. Fix: bump `CACHE` in
`static/client/sw.js`, restart, and hard-refresh the client once.

### Grid disappears after theme switch
Should not happen since the `setTiles` fix (overlays are never rebuilt). If it
does, you're on an old cached client — refresh.

### 🔑 needs key message (sim/rides buttons)
Write endpoints require a key. Paste a device secret in the client's **API key**
field (or use `?key=<secret>` once). Create one:
`python wardriving-cli.py --key <ADMIN> register --name <device>`.

### No RF observations / stale map
- Check the device node exists: `ls -l /dev/ttyUSB0`
- The ingest now auto-reconnects with backoff (up to 60s), so an unplug
  self-heals. Give it a minute.
- `journalctl --user -u wardriving.service | grep -i serial` for connect logs.
- **If the device was replugged / reassigned while the service was long-running**
  (ingest up for hours, `NRestarts=0`), the interface can wedge: RF goes stale
  but the noise sampler stays fresh and `_waitConnected` times out. `systemctl
  --user restart wardriving.service` re-resolves the port and reconnects
  immediately — prefer a restart over waiting when the device visibly returned.

### Node rebooted after a config write → serial port gone, no auto-reattach
Any `meshtastic --set`/`--ch-set`/`writeChannel` (incl. Bluetooth mode / fixed
PIN) reboots the node — the official docs state the device reboots after each
CLI write. On VirtualBox USB passthrough the device then drops off the guest
until the host re-attaches (or a USB filter auto-reattaches it on replug).
Plan for the drop: chain `--set` flags into one command (one reboot), and set
VirtualBox USB filters for `239a:4405` (HT-n5262G) and `10c4:ea60` (V3 CP210x)
to make re-attach automatic. See the fuller reference in the Obsidian vault:
`Meshtastic Node Config Reboot Behaviour.md`.

### Database errors ("database is locked")
WAL + busy timeout + graceful shutdown make this rare. If seen: check for two
service instances (`systemctl --user list-units | grep wardriving`) and stop
the extra one.

### WebSocket shows "reconnecting…" forever
- Check WS port: `ss -ltnp | grep 8001`
- Check the Tailscale proxy path `/ward/ws` if behind Tailscale serve.
- Client reconnects with backoff+jitter automatically; server heartbeats every
  30s so a silently dead socket force-reconnects.

## Maintenance

```bash
# vacuum the DB (compact):   sqlite3 wardriving.db 'VACUUM;'
# check integrity:           sqlite3 wardriving.db 'PRAGMA integrity_check;'
# rotate secret:  edit the unit, restart, re-register client keys
# register a device:         python wardriving-cli.py --key <ADMIN> register --name <d>
# revoke a device:           admin page (client row -> revoke), or DELETE /api/admin/clients/<id>
```

## Radio notes

- Server node role **CLIENT_MUTE**: receives RF, does not relay others'
  packets (may originate directed messages like traceroutes).
- `#wardriving` private secondary channel, custom 16-byte PSK,
  `position_precision=32` (full precision) — needs firmware 2.7.1+ and
  location OFF on the primary channel.
- Traceroute is rate-limited 30s server-side (Meshtastic cooldown) and can
  time out (~23s) for far nodes — that's expected LoRa behavior, not a bug.

## Secrets

- `WARD_SECRET` lives ONLY in `~/.config/systemd/user/wardriving.service`
  (outside git). If it ever appears in a tracked file or public history,
  rotate it immediately (change in unit → restart → re-register clients).
