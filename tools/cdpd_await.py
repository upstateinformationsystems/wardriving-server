#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""One-off CDP eval that awaits promise results (for live client verification)."""
import asyncio
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages"))
import websockets

CDP = "localhost:9222"

async def _target_ws():
    req = urllib.request.urlopen(f"http://{CDP}/json/list")
    pages = json.load(req)
    # prefer the wardriving client page
    for p in pages:
        if "client" in p.get("url", ""):
            return p["webSocketDebuggerUrl"]
    return pages[0]["webSocketDebuggerUrl"]

async def _rpc(ws, method, params):
    fut = asyncio.get_event_loop().create_future()
    mid = id(fut)
    def on_msg(msg):
        if msg.get("id") == mid:
            fut.set_result(msg)
    await ws.send(json.dumps({"id": mid, "method": method, "params": params}))
    while not fut.done():
        msg = json.loads(await ws.recv())
        on_msg(msg)
    return fut.result()

async def main(expr):
    ws_url = await _target_ws()
    async with websockets.connect(ws_url, max_size=1 << 24) as ws:
        res = await _rpc(ws, "Runtime.evaluate",
                         {"expression": expr, "returnByValue": True, "awaitPromise": True})
        r = res.get("result", {})
        if r.get("exceptionDetails"):
            print("EXCEPTION:", json.dumps(r["exceptionDetails"]))
            return
        print(json.dumps(r.get("result", {}).get("value")))

asyncio.run(main(sys.argv[1]))
