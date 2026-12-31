#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Public-serving probe: verify the funnel routes from the REAL internet.

Never verify public serving from the funnel host itself (MagicDNS resolves the
ts.net name to the tailnet IP locally, and direct TLS to the edge hairpin-fails
even when public serving is healthy). This uses check-host.net's HTTP checker:
each URL is fetched by a selected set of external nodes worldwide; we count
nodes that returned HTTP 200.

Free-tier courtesy: 6 selected nodes (US-heavy), 1.5s between requests,
backoff retry on 'limit_exceeded' (per-target cooldown after bursts).

Usage: scripts/public_probe.py [--expect N] [--timeout S] [--paths p1,p2]
Exit 0 iff every probe path is confirmed by >= N external nodes.
"""
import argparse
import json
import sys
import time
import urllib.request

BASE = "https://agent.tail9b7a54.ts.net"
PATHS = [
    "/api/hello",
    "/client/",
    "/directory",
    "/api/grid?size=300",
    "/api/servers",
]
NODES = ["us1", "us3", "us5", "uk1", "de1", "jp1"]


def _get(url: str) -> dict:
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "User-Agent": "wardriving-public-probe/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _start(path: str, retries: int = 3) -> str:
    sel = "".join(f"&nodes[]={n}" for n in NODES)
    url = f"https://check-host.net/check-http?host={BASE}{path}&maxsize=200{sel}"
    for attempt in range(retries):
        d = _get(url)
        rid = d.get("request_id") or d.get("result", {}).get("request_ID")
        if rid:
            return rid
        if d.get("error") == "limit_exceeded" and attempt < retries - 1:
            time.sleep(60)
            continue
        raise RuntimeError(f"{path}: {str(d)[:200]}")
    raise RuntimeError(f"{path}: retries exhausted")


def _done(rid: str) -> dict | None:
    d = _get(f"https://check-host.net/check-result/{rid}")
    if any(v is None for v in d.values()):
        return None
    return d


def _confirm(d: dict) -> int:
    """Count distinct external nodes that got HTTP 200.

    Row shape from check-host.net: [success(1), seconds, statusText, httpCode, ip]
    """
    ok = 0
    for results in d.values():
        if not results:
            continue
        row = results[0]
        if row is None or len(row) < 4:
            continue
        if row[0] == 1 and str(row[3]) == "200":
            ok += 1
    return ok


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--expect", type=int, default=3)
    ap.add_argument("--timeout", type=int, default=90)
    ap.add_argument("--paths", default=None, help="comma-separated subset")
    args = ap.parse_args()
    paths = args.paths.split(",") if args.paths else PATHS

    jobs = {}
    for path in paths:
        jobs[path] = (_start(path), None)
        time.sleep(1.5)

    deadline = time.time() + args.timeout
    failed = []
    while time.time() < deadline:
        all_done = True
        for path, (rid, res) in jobs.items():
            if res is None:
                r = _done(rid)
                if r is None:
                    all_done = False
                else:
                    jobs[path] = (rid, r)
        if all_done:
            break
        time.sleep(4)

    for path, (rid, res) in jobs.items():
        if res is None:
            print(f"FAIL {path}: timed out")
            failed.append(path)
            continue
        n = _confirm(res)
        status = "OK" if n >= args.expect else "FAIL"
        print(f"{status} {path}: {n} external nodes confirmed")
        if n < args.expect:
            failed.append(path)

    print(f"public_probe: {len(paths) - len(failed)}/{len(paths)} paths confirmed by >= {args.expect} nodes")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
