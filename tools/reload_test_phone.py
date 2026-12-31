# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
import asyncio
import json
import os
import sys
import urllib.request


def page():
    with urllib.request.urlopen("http://127.0.0.1:9222/json") as r:
        for t in json.load(r):
            if t["type"] == "page" and "8444" in t["url"]:
                return t
    raise RuntimeError("no 8444 page")

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages"))
import websockets


async def evl(ws, expr):
    await ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                              "params": {"expression": expr, "returnByValue": True}}))
    while True:
        m = json.loads(await ws.recv())
        if m.get("id") == 1:
            return m.get("result", {}).get("result", {}).get("value")

async def main():
    p = page()
    async with websockets.connect(p["webSocketDebuggerUrl"], max_size=200_000_000) as ws:
        # reload with cache-bust to pick up v73
        await ws.send(json.dumps({"id": 2, "method": "Page.reload"}))
        await asyncio.sleep(3.5)
        r = await evl(ws, 'JSON.stringify({url:location.href.split("?")[0],mapReady:!!window.__wardMap,canvas:!!document.querySelector("#map canvas"),ver:(document.getElementById("clientVer")||{}).textContent})')
        print("after reload:", r)
asyncio.run(main())
