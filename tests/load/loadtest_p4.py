#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""P4 load test: GET a target path with N concurrent keep-alive threads,
print req/s + p50/p95. stdlib only (urllib). Usage:
  .venv/bin/python tests/load/loadtest_p4.py --target http://127.0.0.1:8000 --path /api/grid --conc 8 --secs 12
"""
import argparse
import concurrent.futures as cf
import statistics
import time
import urllib.request


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--target", required=True)
    ap.add_argument("--path", default="/api/grid")
    ap.add_argument("--conc", type=int, default=8)
    ap.add_argument("--secs", type=float, default=12)
    a = ap.parse_args()
    url = a.target + a.path
    lat = []
    errors = []

    def worker(deadline):
        while time.monotonic() < deadline:
            t0 = time.monotonic()
            try:
                req = urllib.request.Request(url, headers={"Accept-Encoding": "identity"})
                with urllib.request.urlopen(req, timeout=10) as r:
                    r.read()
                lat.append(time.monotonic() - t0)
            except Exception as e:
                errors.append(repr(e))

    deadline = time.monotonic() + a.secs
    t_start = time.monotonic()
    with cf.ThreadPoolExecutor(max_workers=a.conc) as ex:
        list(ex.map(worker, [deadline] * a.conc))
    wall = time.monotonic() - t_start
    n = len(lat)
    rps = n / wall
    if lat:
        p50 = statistics.median(lat) * 1000
        p95 = sorted(lat)[max(0, int(len(lat) * 0.95) - 1)] * 1000
    else:
        p50 = p95 = float("nan")
    print(f"BASELINE: target={url} conc={a.conc} n={n} wall={wall:.1f}s "
          f"req/s={rps:.1f} p50={p50:.0f}ms p95={p95:.0f}ms errors={len(errors)}")
    if errors:
        print("sample errors:", *errors[:3], sep="\n  ")

if __name__ == "__main__":
    main()
