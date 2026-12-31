# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Load smoke test: a burst of report writers + several WS clients.

Usage (against a throwaway DB or the live server):
    .venv/bin/python tests/load/smoke_burst.py --key <ADMIN> [--n-writers 3] [--n-clients 3] [--n-obs 300]

Verifies: no 5xx from writers, all WS clients receive events within a
reasonable latency, and the server stays responsive (health 200 at the end).
"""
import argparse
import asyncio
import json
import random
import threading
import time
import urllib.request

BASE = "http://127.0.0.1:8000"
WS = "ws://127.0.0.1:8001/ws"


def post(key, payload):
    req = urllib.request.Request(
        f"{BASE}/api/report",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json", "X-API-Key": key},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status


def writer(key, n, results, idx):
    ok = errs = throttled = 0
    lat = 43.0 + 0.1 * idx
    for _i in range(n):
        try:
            code = post(key, {
                "lat": lat + random.uniform(-0.05, 0.05),
                "lon": -78.8 + random.uniform(-0.05, 0.05),
                "rssi": random.uniform(-110, -40),
                "snr": random.uniform(-5, 12),
                "src": "loadtest",
                "actor_node": 0x9000 + idx,
                "listener_node": 0x0001,
                "observer_role": "observer",
            })
            if code == 429:
                throttled += 1       # rate limiter doing its job — not a failure
            elif code < 500:
                ok += 1
            else:
                errs += 1
        except urllib.error.HTTPError as e:
            if e.code == 429:
                throttled += 1
            else:
                errs += 1
        except Exception:
            errs += 1
    results[idx] = (ok, errs, throttled)


async def client(tag, results):
    import websockets

    got = 0
    try:
        async with websockets.connect(WS, ping_interval=None) as ws:
            deadline = time.time() + 45
            while time.time() < deadline:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=30)
                    ev = json.loads(raw)
                    if ev.get("type") in ("heard", "node", "heartbeat"):
                        got += 1
                except TimeoutError:
                    break
    except Exception as e:
        results[tag] = f"ERR {e}"
        return
    results[tag] = got


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--key", default="")
    ap.add_argument("--n-writers", type=int, default=3)
    ap.add_argument("--n-clients", type=int, default=3)
    ap.add_argument("--n-obs", type=int, default=300)
    args = ap.parse_args()

    # Each writer uses its OWN registered client key so the burst is spread
    # across rate-limit budgets (the test measures server throughput, not the
    # limiter). Fall back to --key if the admin register fails.
    writer_keys = []
    for i in range(args.n_writers):
        try:
            req = urllib.request.Request(
                f"{BASE}/api/clients",
                data=json.dumps({"name": f"loadtest-{i}"}).encode(),
                headers={"Content-Type": "application/json", "X-API-Key": args.key},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as r:
                writer_keys.append(json.loads(r.read())["secret"])
        except Exception:
            writer_keys.append(args.key)
    writer_keys = writer_keys or [args.key]

    t0 = time.time()

    # writers in threads (one key each)
    wres = {}
    threads = []
    per = max(1, args.n_obs // max(1, args.n_writers))
    for i in range(args.n_writers):
        t = threading.Thread(target=writer, args=(writer_keys[i % len(writer_keys)], per, wres, i))
        threads.append(t)
        t.start()
    for t in threads:
        t.join()
    total_ok = sum(v[0] for v in wres.values())
    total_throttled = sum(v[2] for v in wres.values())
    total_err = sum(v[1] for v in wres.values())
    wsec = time.time() - t0
    print(f"writers: {total_ok} ok / {total_throttled} throttled / {total_err} 5xx errors "
          f"in {wsec:.1f}s ({total_ok/max(wsec,0.001):.0f} req/s)")
    # the server must never 5xx on a well-formed report; throttling is fine
    assert total_err == 0, f"writers reported {total_err} >=500 errors"

    # WS clients
    cresults = {}
    asyncio.run(_ws_clients(args.n_clients, cresults, timeout=20))
    print("ws clients:", cresults)
    assert all(isinstance(v, int) and v > 0 for v in cresults.values()), \
        "some WS client received zero live events"

    # health still responsive
    import urllib.request as u
    with u.urlopen(f"{BASE}/api/health", timeout=10) as r:
        assert r.status == 200
    print(f"LOAD SMOKE OK in {time.time()-t0:.1f}s")


async def _ws_clients(n, results, timeout=20):
    import websockets

    async def one(tag):
        got = 0
        try:
            async with websockets.connect(WS, ping_interval=None) as ws:
                deadline = time.time() + timeout
                while time.time() < deadline:
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                        if json.loads(raw).get("type") in ("heard", "node", "heartbeat"):
                            got += 1
                    except TimeoutError:
                        break
        except Exception as e:
            results[tag] = f"ERR {e}"
            return
        results[tag] = got

    await asyncio.gather(*[one(f"c{i}") for i in range(n)])


if __name__ == "__main__":
    main()
