#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Sim feed: streams urban-simulated wardriving data into a RUNNING server.

Runs the UrbanSimulator and POSTs each observation to the live server's
authenticated /api/report endpoint, so the grid/WebSocket/PWA map show
simulated wardrivers (alongside whatever real RF serial data is arriving).

Usage:
  WARD_SIM_SEED=42 python wardriving-simfeed.py  \
      --base http://127.0.0.1:8000  --key <API_KEY>  \
      --drivers 7  --minutes 30  --interval 0.3
"""
import argparse
import json
import os
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from wardriving.simulator import UrbanSimulator


class Poster:
    """ObservationSink that HTTP-POSTs each obs to the server (with API key)."""

    def __init__(self, base, key):
        self.base = base.rstrip("/")
        self.key = key
        self.sent = 0
        self.failed = 0

    def on_observation(self, obs):
        body = json.dumps(obs).encode()
        req = urllib.request.Request(
            f"{self.base}/api/report", data=body,
            headers={"Content-Type": "application/json", "X-API-Key": self.key},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5):
                self.sent += 1
        except Exception:
            self.failed += 1


def main():
    ap = argparse.ArgumentParser(description="Stream urban-sim wardriving data into a running server")
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--key", default="")
    ap.add_argument("--drivers", type=int, default=7)
    ap.add_argument("--minutes", type=float, default=30.0)
    ap.add_argument("--seconds", type=float, default=None, help="override minutes with explicit seconds")
    ap.add_argument("--interval", type=float, default=0.4, help="wall-time seconds per simulated update")
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()

    sim_seconds = args.seconds if args.seconds is not None else args.minutes * 60
    poster = Poster(args.base, args.key)

    sim = UrbanSimulator(poster, n_drivers=args.drivers, seed=args.seed,
                         tick_s=2.0, emit_interval_s=5.0)
    print(f"Streaming {args.drivers} wardrivers for {sim_seconds:.0f} sim-seconds to {args.base} "
          f"(key={'set' if poster.key else 'NONE'}) — Ctrl-C to stop", flush=True)

    s0 = time.time()
    try:
        sim.run(sim_seconds, tick_s=2.0)
    except KeyboardInterrupt:
        print("\ninterrupted", flush=True)
    elapsed = time.time() - s0
    print(f"done: {poster.sent} posted, {poster.failed} failed "
          f"in {elapsed:.1f}s wall ({sim_seconds:.0f} sim-seconds)", flush=True)
    return 0 if poster.failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
