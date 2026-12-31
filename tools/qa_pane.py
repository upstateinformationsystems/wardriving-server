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
        for t in ["drive", "explore", "settings"]:
            await evl(ws, f'document.querySelector(".mobile-nav [data-tab={t}]").click()')
            await asyncio.sleep(0.4)
            r = await evl(ws, '(function(){var pane=document.querySelector(".panel .pane.active");var panel=document.querySelector(".panel");var cs=pane?getComputedStyle(pane):null;return JSON.stringify({pane:pane?pane.dataset.pane:null,paneInline:pane?pane.getAttribute("style"):null,paneComputed:cs?cs.display:null,panelClientH:panel?panel.clientHeight:null,panelScrollH:panel?panel.scrollHeight:null,panelIsScrollable:panel?(panel.scrollHeight>panel.clientHeight):null});})()')
            print(t, r)
asyncio.run(main())
