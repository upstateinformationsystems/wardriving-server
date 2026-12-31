#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Evaluate one or more JS expressions in the A16 Chrome target and print results."""
import asyncio
import json
import sys

import requests
import websockets

PORT = "9222"
target = sys.argv[1] if len(sys.argv) > 1 else "auto"
exprs = sys.argv[2:] or ["JSON.stringify({hasBt: !!navigator.bluetooth, standby: document.readyState})"]

def pick_target():
    r = requests.get(f"http://127.0.0.1:{PORT}/json", timeout=5)
    pages = [t for t in r.json() if t.get("type") == "page"]
    if target != "auto":
        return target
    for p in pages:
        u = p.get("url", "")
        if "client" in u or "wardriving" in u:
            return p["id"]
    return pages[0]["id"] if pages else None

async def main():
    tid = pick_target()
    if not tid:
        print("NO TARGET"); return
    url = f"ws://127.0.0.1:{PORT}/devtools/page/{tid}"
    mid = {"n": 0}
    async with websockets.connect(url, max_size=16*1024*1024) as ws:
        for expr in exprs:
            mid["n"] += 1
            m = mid["n"]
            await ws.send(json.dumps({"id": m, "method": "Runtime.evaluate",
                                      "params": {"expression": expr,
                                                 "returnByValue": True,
                                                 "awaitPromise": True}}))
        done = set()
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if "id" in msg and 1 <= msg["id"] <= len(exprs):
                done.add(msg["id"])
                r = msg.get("result", {})
                val = r.get("result", {}).get("value") if "result" in r else r.get("value")
                if msg.get("error"):
                    print(msg["error"])
                else:
                    print(val)
                if len(done) >= len(exprs):
                    break

asyncio.run(main())
