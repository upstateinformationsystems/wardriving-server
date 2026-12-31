#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Robust single-evaluate: send one Runtime.evaluate, wait for its reply."""
import asyncio
import json
import sys

import requests
import websockets

PORT = "9222"
tid = sys.argv[1] if len(sys.argv) > 1 else ""
expr = sys.argv[2] if len(sys.argv) > 2 else "1"
timeout_s = float(sys.argv[3]) if len(sys.argv) > 3 else 15

def pick():
    r = requests.get(f"http://127.0.0.1:{PORT}/json", timeout=5)
    pages = [t for t in r.json() if t.get("type") == "page"]
    if tid:
        return tid
    for p in pages:
        u = p.get("url", "")
        if "client" in u or "wardriving" in u:
            return p["id"]
    return pages[0]["id"] if pages else None

async def main():
    t = pick()
    if not t:
        print("NO TARGET"); return
    url = f"ws://127.0.0.1:{PORT}/devtools/page/{t}"
    async with websockets.connect(url, max_size=16*1024*1024) as ws:
        await ws.send(json.dumps({"id": 1001, "method": "Runtime.evaluate",
                                  "params": {"expression": expr, "returnByValue": True,
                                             "awaitPromise": True}}))
        while True:
            raw = await asyncio.wait_for(ws.recv(), timeout=timeout_s)
            msg = json.loads(raw)
            if msg.get("id") == 1001:
                if msg.get("error"):
                    print("ERROR:", msg["error"])
                else:
                    res = msg.get("result", {}).get("result", {})
                    v = res.get("value")
                    print(v if v is not None else "null")
                return

asyncio.run(main())
