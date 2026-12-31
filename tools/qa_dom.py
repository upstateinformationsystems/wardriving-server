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
        for t in ["map", "drive", "explore", "settings"]:
            await evl(ws, f'document.querySelector(".mobile-nav [data-tab={t}]").click()')
            await asyncio.sleep(0.4)
            if t != "map":
                await evl(ws, 'document.querySelector(".panel").classList.remove("collapsed");document.body.classList.remove("panels-hidden")')
                await asyncio.sleep(0.2)
            r = await evl(ws, '(function(){var panel=document.querySelector(".panel");var pane=document.querySelector(".panel .pane.active");var nav=document.getElementById("mobileNav");var pb=panel.getBoundingClientRect();var mapEl=document.getElementById("map");var mb=mapEl.getBoundingClientRect();var vis=function(sel){var e=document.querySelector(sel);return e?getComputedStyle(e).display!=="none":false};return JSON.stringify({activePane:pane?pane.dataset.pane:null,panelDisplay:getComputedStyle(panel).display,panelBottom:Math.round(pb.bottom),panelHeight:Math.round(pb.height),mapHeight:Math.round(mb.height),navVisible:getComputedStyle(nav).display!=="none",connectVis:vis("#connectRadio"),reportVis:vis("#report"),tileVis:vis("#tileSelect"),noiseVis:vis("#noiseCanvas"),themeVis:vis("#themeSeg"),filtersVis:vis("#filterChips")});})()')
            print(t, r)
asyncio.run(main())
