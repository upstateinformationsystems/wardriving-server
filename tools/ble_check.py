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
        r = await evl(ws, '''JSON.stringify({
  hasBluetooth: !!navigator.bluetooth,
  connectLabel: document.getElementById("connectRadio").textContent,
  connectDisabled: document.getElementById("connectRadio").disabled
})''')
        print("BLE capability on A16 (secure):", r)
asyncio.run(main())
