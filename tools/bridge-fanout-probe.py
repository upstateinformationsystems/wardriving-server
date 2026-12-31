#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# SPDX-License-Identifier: GPL-3.0-or-later
"""Multi-client bake-off probe for the shared TCP mesh bridge.

Proves the bridge (skrashevich/go-meshtastic-serial2tcp) fans ONE radio
session out to N concurrent TCP clients: each client is an independent
meshtastic ``TCPInterface`` — the exact stack the wardriving server uses for
``WARD_INGEST_MODE=tcp`` — subscribes to ``meshtastic.receive`` and records
every packet it sees. The compare phase asserts the clients received the
identical packet stream from the same node.

Usage (orchestrated bake-off):
  tools/bridge-fanout-probe.py --host 127.0.0.1 --port 4403 \\
      --clients 2 --seconds 180 --out /tmp/bridge-bakeoff.json
  Exit 0 = PASS, 1 = FAIL/INCONCLUSIVE.

Usage (single long-lived client, e.g. as a second consumer during a
failover drill):
  tools/bridge-fanout-probe.py --client-id drill --seconds 600 \\
      --out-jsonl /tmp/drill.json 2>&1 | tee /tmp/drill.log

Failover caveat (drill-proven 2026-12-21): meshtastic-python auto-reconnects
on a CLEAN socket close, but if its 1s re-attempt hits a bridge that is still
fully down (ECONNREFUSED) the reader thread dies and the client goes deaf
while the process lives. This tool therefore SUPERVISES: it watches the
reader thread and rebuilds the interface when it dies — the same pattern the
wardriving server's MeshIngest uses. A raw, unsupervised TCPInterface client
does NOT survive a full bridge outage on its own.
"""
import argparse
import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

#: grace added to the shared comparison window — a packet in flight while the
#: later client finishes its handshake may be attributed to one side only.
READY_GRACE_S = 2.0


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _my_node_num(iface):
    """Best-effort identification of the node this session landed on."""
    for getter in (lambda: iface.myNodeInfo.num,
                   lambda: iface.myNodeInfo.my_node_num,
                   lambda: iface.myInfo.my_node_num):
        try:
            v = getter()
            if v:
                return int(v)
        except Exception:
            pass
    return None


def run_client(client_id, host, port, seconds, out_path):
    """One independent TCP consumer: handshake, then record packets for `seconds`."""
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    from pubsub import pub
    from meshtastic.tcp_interface import TCPInterface

    seen = []

    def on_packet(packet=None, interface=None):
        if not packet:
            return
        try:
            seen.append({
                "id": packet.get("id"),
                "from": packet.get("from"),
                "to": packet.get("to"),
                "rx_time": packet.get("rx_time"),
                "local_ts": round(time.time(), 3),
            })
        except Exception:
            pass

    print(f"[{client_id}] connecting tcp://{host}:{port} ...", flush=True)
    iface = TCPInterface(host, portNumber=port, timeout=30)
    ready_ts = time.time()
    my_node = _my_node_num(iface)
    pub.subscribe(on_packet, "meshtastic.receive")
    print(f"[{client_id}] READY my_node={my_node} packets_so_far=0 t={_now_iso()}",
          flush=True)

    deadline = time.time() + seconds
    try:
        while time.time() < deadline:
            time.sleep(2)
            # Supervision: a full bridge outage can kill the library's reader
            # thread (ECONNREFUSED on the 1s re-connect attempt). Rebuild the
            # interface ourselves — see module docstring.
            rx = getattr(iface, "_rxThread", None)
            if rx is not None and not rx.is_alive():
                print(f"[{client_id}] reader thread dead — rebuilding interface",
                      flush=True)
                try:
                    pub.unsubscribe(on_packet, "meshtastic.receive")
                    iface.close()
                except Exception:
                    pass
                while time.time() < deadline:
                    try:
                        iface = TCPInterface(host, portNumber=port, timeout=30)
                        pub.subscribe(on_packet, "meshtastic.receive")
                        my_node = _my_node_num(iface)
                        print(f"[{client_id}] REBUILT my_node={my_node} "
                              f"packets_so_far={len(seen)}", flush=True)
                        break
                    except Exception as exc:
                        print(f"[{client_id}] rebuild failed ({exc}); retry in 5s",
                              flush=True)
                        time.sleep(5)
                else:
                    break
    except KeyboardInterrupt:
        pass
    finally:
        with open(out_path, "w") as fh:
            json.dump({"client_id": client_id, "host": host, "port": port,
                       "my_node": my_node, "ready_ts": ready_ts,
                       "started_at": _now_iso(), "packets": seen}, fh)
        print(f"[{client_id}] DONE packets={len(seen)} -> {out_path}", flush=True)
        try:
            iface.close()
        except Exception:
            pass


def _pkt_key(p):
    return (p.get("id"), p.get("from"), p.get("to"))


def compare(paths, min_packets):
    """Assert the captured clients saw the identical packet stream."""
    sides = []
    for path in paths:
        with open(path) as fh:
            sides.append(json.load(fh))
    if len(sides) < 2:
        return {"verdict": "FAIL", "reason": "need >= 2 client captures"}
    a, b = sides[0], sides[1]
    # Shared window: packets a client CANNOT have missed because they predate
    # its own handshake (the bridge serves cached config, never packet history).
    t0 = max(a["ready_ts"], b["ready_ts"]) + READY_GRACE_S
    sa = {_pkt_key(p) for p in a["packets"] if p.get("local_ts", 0) >= t0}
    sb = {_pkt_key(p) for p in b["packets"] if p.get("local_ts", 0) >= t0}
    common, only_a, only_b = sa & sb, sorted(sa - sb), sorted(sb - sa)
    result = {
        "verdict": None,
        "started_at": a.get("started_at"), "ended_at": _now_iso(),
        "clients": [{"client_id": s["client_id"], "my_node": s.get("my_node"),
                     "ready_ts": s.get("ready_ts"),
                     "packets_total": len(s["packets"])} for s in sides],
        "same_node": a.get("my_node") is not None and a.get("my_node") == b.get("my_node"),
        "window_start_ts": t0,
        "packets_a": len(sa), "packets_b": len(sb),
        "common": len(common),
        "only_a": [list(map(str, k)) for k in only_a][:20],
        "only_b": [list(map(str, k)) for k in only_b][:20],
        "min_packets": min_packets,
    }
    if len(sa) < min_packets or len(sb) < min_packets:
        result["verdict"] = "INCONCLUSIVE"
        result["reason"] = (f"too few packets in shared window "
                            f"(a={len(sa)} b={len(sb)} < {min_packets}); "
                            f"extend --seconds")
    elif not result["same_node"]:
        result["verdict"] = "FAIL"
        result["reason"] = "clients landed on different nodes"
    elif only_a or only_b:
        result["verdict"] = "FAIL"
        result["reason"] = "packet sets diverge after both sessions ready"
    else:
        result["verdict"] = "PASS"
        result["reason"] = (f"both clients received the identical packet stream "
                            f"({len(common)} packets in shared window)")
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="Multi-client fan-out bake-off probe for a Meshtastic TCP bridge.")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=4403)
    ap.add_argument("--clients", type=int, default=2,
                    help="number of independent TCP clients (default 2)")
    ap.add_argument("--seconds", type=int, default=180,
                    help="capture window (default 180)")
    ap.add_argument("--min-packets", type=int, default=5,
                    help="minimum packets per client in the shared window "
                         "for a meaningful PASS (default 5)")
    ap.add_argument("--out", default="bridge-bakeoff.json",
                    help="orchestrated: verdict JSON path; single-client: capture path")
    ap.add_argument("--client-id",
                    help="internal: run ONE client capture (spawned by orchestrator)")
    ap.add_argument("--out-jsonl", default=None, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    if args.client_id:  # single-client capture
        run_client(args.client_id, args.host, args.port, args.seconds,
                   args.out_jsonl or args.out)
        return 0

    if args.clients < 2:  # single capture, no comparison possible
        print(f"note: --clients {args.clients} < 2 — capturing only, no fan-out "
              f"comparison (use --clients 2 for the bake-off)", flush=True)
        run_client("client0", args.host, args.port, args.seconds, args.out)
        return 0

    here = os.path.abspath(__file__)
    tmpdir = os.path.dirname(os.path.abspath(args.out))
    procs, paths = [], []
    for i in range(args.clients):
        cid = f"client{i}"
        path = os.path.join(tmpdir, f".{cid}.capture.json")
        paths.append(path)
        procs.append(subprocess.Popen(
            [sys.executable, here, "--client-id", cid, "--host", args.host,
             "--port", str(args.port), "--seconds", str(args.seconds),
             "--out-jsonl", path]))
        time.sleep(1.0)  # stagger: client0 becomes the bridge's primary session
    print(f"orchestrator: {args.clients} clients capturing {args.seconds}s ...",
          flush=True)
    for p in procs:
        p.wait()
    result = compare(paths, args.min_packets)
    with open(args.out, "w") as fh:
        json.dump(result, fh, indent=1)
    print(json.dumps(result, indent=1))
    for path in paths:
        try:
            os.remove(path)
        except OSError:
            pass
    return 0 if result["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())