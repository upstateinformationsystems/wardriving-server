#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""wardriving-cli — quick terminal view of the wardriving server.

Subcommands:
  health   — server health + ingest mode + ws/rssi up?
  stats    — observations, grid cells, drivers, drops, hops, avg rssi/snr, rides
  rides    — list rides (actor, start/end, obs count)
  obs      — recent observations (compact)
  grid     — grid cell summary
Any command defaults to `stats`.

Usage:
  wardriving-cli [--base URL] [--key KEY] <command>
  python wardriving-cli.py stats --base http://127.0.0.1:8000
"""
import argparse
import json
import sys
import urllib.error
import urllib.request

DEFAULT_BASE = "http://127.0.0.1:8000"


def get(base, path, key=""):
    req = urllib.request.Request(f"{base}{path}", headers={"X-API-Key": key} if key else {})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def cmd_health(base, key):
    h = get(base, "/api/health", key)
    print(f"wardriving server: OK  ingest={h['ingest_mode']}  db={h['db']}")


def cmd_stats(base, key):
    try:
        s = get(base, "/api/stats", key)
    except Exception as e:
        print(f"error: could not reach {base} ({e})")
        return 1
    print("Wardriving stats")
    print(f"  observations      : {s['observations']}")
    print(f"  grid cells        : {s['grid_cells']}")
    print(f"  distinct drivers  : {s['distinct_drivers']}")
    print(f"  drops (no signal) : {s['drops']}")
    hops = s.get("hop_counts") or {}
    print(f"  hop counts        : {hops if hops else 'none'}")
    print(f"  avg rssi / snr    : {s.get('avg_rssi')} / {s.get('avg_snr')} dB")
    print(f"  rides             : {s.get('rides')}")
    return 0


def cmd_rides(base, key):
    try:
        rides = get(base, "/api/rides", key)
    except Exception as e:
        print(f"error: {e}")
        return 1
    print(f"{len(rides)} ride(s):")
    for r in rides[:20]:
        import datetime
        st = datetime.datetime.fromtimestamp(r["start_ts"] / 1000).strftime("%H:%M:%S")
        en = datetime.datetime.fromtimestamp(r["end_ts"] / 1000).strftime("%H:%M:%S")
        print(f"  {r['id']}  actor={r['actor_node']}  {st}-{en}  {r['count']} obs")
    return 0


def cmd_obs(base, key, limit=8):
    obs = get(base, f"/api/observations?limit={limit}", key)
    print(f"recent {len(obs)} observation(s) (newest first):")
    for o in obs:
        rssi = f"{o.get('rssi'):.0f}" if o.get("rssi") is not None else "DROP"
        snr = f"{o.get('snr'):.1f}" if o.get("snr") is not None else "-"
        print(f"  {o.get('ts')}  actor={o.get('actor_node')}  ({o.get('lat')},{o.get('lon')})  "
              f"rssi={rssi} snr={snr} hop={o.get('hops')} src={o.get('src')}")
    return 0


def cmd_grid(base, key):
    cells = get(base, "/api/grid", key)
    from collections import Counter
    statuses = Counter(c.get("status") for c in cells)
    print(f"{len(cells)} grid cell(s):")
    names = {5: "RX", 1: "BIDIR", 2: "TX", 3: "DEAD", 0: "DROP", 6: "DISC", 7: "TRACE"}
    for st, n in statuses.most_common():
        print(f"  {names.get(st, st)}: {n}")
    return 0


def cmd_register(base, admin_key, name):
    """Register a new app client (returns its secret once — store it)."""
    req = urllib.request.Request(
        f"{base}/api/clients",
        data=json.dumps({"name": name}).encode(),
        headers={"Content-Type": "application/json", "X-API-Key": admin_key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.loads(r.read())
    except urllib.error.HTTPError as e:
        print(f"register failed: HTTP {e.code} (admin key required)", file=sys.stderr)
        return 1
    print(f"client_id : {d['client_id']}")
    print(f"secret    : {d['secret']}")
    print("Save the secret now — it is shown only once. Use it as X-API-Key header.")
    return 0


def cmd_invite(base, admin_key, note, uses, action="mint"):
    """Mint or list invite codes (admin key). Mint -> one-time code to hand out."""
    if action == "list":
        req = urllib.request.Request(f"{base}/api/admin/invites", headers={"X-API-Key": admin_key})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                invs = json.loads(r.read())
        except urllib.error.HTTPError as e:
            print(f"invite list failed: HTTP {e.code} (admin key required)", file=sys.stderr)
            return 1
        for inv in invs:
            state = "active" if inv["active"] else "revoked"
            print(f"  {inv['code']}  {'#'+str(inv['used_count'])+'/'+str(inv['max_uses']) if inv.get('max_uses') else '∞'}  {state}  {inv.get('note') or ''}")
        return 0
    # mint
    body = json.dumps({"note": note, "max_uses": uses}).encode()
    req = urllib.request.Request(
        f"{base}/api/admin/invites",
        data=body,
        headers={"Content-Type": "application/json", "X-API-Key": admin_key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.loads(r.read())
    except urllib.error.HTTPError as e:
        print(f"invite mint failed: HTTP {e.code} (admin key required)", file=sys.stderr)
        return 1
    inv = d["invite"]
    print(f"invite code : {inv['code']}")
    print(f"max uses    : {inv['max_uses']}")
    print(f"note        : {inv.get('note') or ''}")
    print("Give this code to the new user. They redeem it in the app's 'Get a key' panel.")
    print("Revoke anytime:  wardriving-cli --key <ADMIN> invite --revoke <code>  ")
    return 0


def cmd_invite_revoke(base, admin_key, code):
    req = urllib.request.Request(
        f"{base}/api/admin/invites/{code}",
        headers={"X-API-Key": admin_key},
        method="DELETE",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.loads(r.read())
    except urllib.error.HTTPError as e:
        print(f"revoke failed: HTTP {e.code}", file=sys.stderr)
        return 1
    print(f"revoked invite {code}" if d.get("ok") else f"not found: {code}")
    return 0


def main():
    ap = argparse.ArgumentParser(description="Wardriving server CLI")
    ap.add_argument("--base", default=DEFAULT_BASE)
    ap.add_argument("--key", default="")
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("health")
    sub.add_parser("stats")
    sub.add_parser("rides")
    p = sub.add_parser("obs"); p.add_argument("--limit", type=int, default=8)
    sub.add_parser("grid")
    pr = sub.add_parser("register"); pr.add_argument("--name", default="wardriver-client")
    pi = sub.add_parser("invite"); pi.add_argument("--note", default=""); pi.add_argument("--uses", type=int, default=1)
    pir = sub.add_parser("invite-revoke"); pir.add_argument("code")
    args = ap.parse_args()
    cmd = args.cmd or "stats"
    if cmd == "health":
        return cmd_health(args.base, args.key)
    if cmd == "rides":
        return cmd_rides(args.base, args.key)
    if cmd == "obs":
        return cmd_obs(args.base, args.key, args.limit)
    if cmd == "grid":
        return cmd_grid(args.base, args.key)
    if cmd == "register":
        return cmd_register(args.base, args.key, args.name)
    if cmd == "invite":
        return cmd_invite(args.base, args.key, args.note, args.uses)
    if cmd == "invite-revoke":
        return cmd_invite_revoke(args.base, args.key, args.code)
    return cmd_stats(args.base, args.key)


if __name__ == "__main__":
    sys.exit(main())
