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

async def main():
    p = page()
    async with websockets.connect(p["webSocketDebuggerUrl"], max_size=200_000_000) as ws:
        await ws.send(json.dumps({"id": 3, "method": "Emulation.setDeviceMetricsOverride",
                                  "params": {"width": 412, "height": 915, "deviceScaleFactor": 2.75, "mobile": True}}))
        await asyncio.sleep(0.5)
        await evl(ws, 'document.querySelector(".mobile-nav [data-tab=drive]").click()')
        await asyncio.sleep(0.4)
        # Positions: connect button + tab bar within viewport (915 tall)
        r = await evl(ws, '(function(){var c=document.getElementById("connectRadio").getBoundingClientRect();var repEl=document.getElementById("report");var rep=repEl?repEl.getBoundingClientRect():null;var nav=document.getElementById("mobileNav").getBoundingClientRect();var panel=document.querySelector(".panel").getBoundingClientRect();return JSON.stringify({vh:innerHeight,connectTop:Math.round(panel.top),connectY:Math.round(c.top),connectBottom:Math.round(c.bottom),reportY:rep?Math.round(rep.top):null,reportBottom:rep?Math.round(rep.bottom):null,navTop:Math.round(nav.top),navBottom:Math.round(nav.bottom),panelTop:Math.round(panel.top),panelBottom:Math.round(panel.bottom)});})()')
        print("drive positions:", r)
        # Desktop: verify nav hidden + panel left
        await ws.send(json.dumps({"id": 4, "method": "Emulation.setDeviceMetricsOverride",
                                  "params": {"width": 1280, "height": 800, "deviceScaleFactor": 1, "mobile": False}}))
        await asyncio.sleep(0.6)
        r = await evl(ws, '(function(){var panel=document.querySelector(".panel").getBoundingClientRect();var nav=getComputedStyle(document.getElementById("mobileNav")).display;var panes=[...document.querySelectorAll(".panel .pane")].map(p=>getComputedStyle(p).display);return JSON.stringify({navDisplay:nav,panelLeft:Math.round(panel.left),panelTop:Math.round(panel.top),panelWidth:Math.round(panel.width),panes:[...new Set(panes)]});})()')
        print("desktop:", r)
asyncio.run(main())
