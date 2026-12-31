#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Navigate + read grid feature props on an explicit CDP port (for fresh-profile verify)."""
import asyncio
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages"))
import websockets

PORT = sys.argv[1] if len(sys.argv) > 1 else "9223"
URL = sys.argv[2] if len(sys.argv) > 2 else "http://localhost:8000/client/?v58"
EXPR = sys.argv[3] if len(sys.argv) > 3 else None

def pages():
    p = json.load(urllib.request.urlopen(f"http://localhost:{PORT}/json/list"))
    return [x for x in p if x["type"] == "page"]

async def _call(ws, mid, method, params=None):
    await ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
    while True:
        m = json.loads(await ws.recv())
        if m.get("id") == mid:
            return m

async def main():
    ws = await websockets.connect(pages()[0]["webSocketDebuggerUrl"], max_size=200_000_000)
    if EXPR:
        r = await _call(ws, 7, "Runtime.evaluate", {"expression": EXPR, "returnByValue": True})
        print("RESULT:", r["result"]["result"].get("value"))
    else:
        await _call(ws, 1, "Page.navigate", {"url": URL})
        print("nav ok")
        await asyncio.sleep(4)
        expr = "(()=>{const s=window.__wardMap&&window.__wardMap.getSource('grid');const f=(s&&s._data&&s._data.features)||[];const p=f[0]?f[0].properties:{};return JSON.stringify({ver:document.getElementById('clientVer').textContent,n:f.length,keys:Object.keys(p),color:p.color,rssi:p.rssi});})()"
        r = await _call(ws, 2, "Runtime.evaluate", {"expression": expr, "returnByValue": True})
        print("RESULT:", r["result"]["result"].get("value"))
    await ws.close()

asyncio.run(main())
