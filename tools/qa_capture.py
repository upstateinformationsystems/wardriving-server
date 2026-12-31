# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
import asyncio
import base64
import json
import os
import sys
import urllib.request


def page():
    with urllib.request.urlopen("http://127.0.0.1:9222/json") as r:
        for t in json.load(r):
            if t["type"] == "page" and "8000/client" in t["url"]:
                return t
    raise RuntimeError("no client page")

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages"))
import websockets


async def evl(ws, expr):
    await ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                              "params": {"expression": expr, "returnByValue": True}}))
    while True:
        m = json.loads(await ws.recv())
        if m.get("id") == 1:
            return m.get("result", {}).get("result", {}).get("value")

async def shot(ws, path):
    await ws.send(json.dumps({"id": 2, "method": "Page.captureScreenshot",
                              "params": {"format": "png"}}))
    while True:
        m = json.loads(await ws.recv())
        if m.get("id") == 2:
            with open(path, "wb") as fh:
                fh.write(base64.b64decode(m["result"]["data"]))
            print("saved", path)
            return

async def main():
    p = page()
    async with websockets.connect(p["webSocketDebuggerUrl"], max_size=200_000_000) as ws:
        # mobile metrics (Galaxy A16-ish)
        await ws.send(json.dumps({"id": 3, "method": "Emulation.setDeviceMetricsOverride",
                                  "params": {"width": 412, "height": 915, "deviceScaleFactor": 2.75, "mobile": True}}))
        await asyncio.sleep(0.5)
        tabs = ["map", "drive", "explore", "settings"]
        for t in tabs:
            await evl(ws, f'document.querySelector(".mobile-nav [data-tab={t}]").click()')
            await asyncio.sleep(0.5)
            # collapse drawer off for non-map tabs so controls are visible; map stays full-bleed
            if t != "map":
                await evl(ws, 'document.querySelector(".panel").classList.remove("collapsed");document.body.classList.remove("panels-hidden")')
                await asyncio.sleep(0.3)
            await shot(ws, f"{os.path.expanduser('~')}/.hermes/screenshots/qa_mobile_{t}.png")
        # desktop metrics
        await ws.send(json.dumps({"id": 4, "method": "Emulation.setDeviceMetricsOverride",
                                  "params": {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False}}))
        await asyncio.sleep(0.6)
        await evl(ws, 'document.querySelector(".panel").classList.remove("collapsed");document.body.classList.remove("panels-hidden")')
        await shot(ws, os.path.expanduser("~/.hermes/screenshots/qa_desktop.png"))

asyncio.run(main())
