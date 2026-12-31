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
            if t["type"] == "page":
                return t
    raise RuntimeError("no page")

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
        r = await evl(ws, 'JSON.stringify({url:location.href,title:document.title,mapEl:!!document.getElementById("map"),mapRect:(function(){var m=document.getElementById("map");if(!m)return null;var b=m.getBoundingClientRect();return {w:Math.round(b.width),h:Math.round(b.height),top:Math.round(b.top)}})()})')
        print("page:", r)
        # map canvas / tiles present?
        r = await evl(ws, '(function(){var c=document.querySelector("#map canvas");return JSON.stringify({canvas:!!c,canvasW:c?c.width:null,iz:window.__wardMap?window.__wardMap.getZoom():null,panelHidden:document.body.classList.contains("panels-hidden"),mobileNav:!!document.getElementById("mobileNav")})})()')
        print("map:", r)
        # BLE connect button state
        r = await evl(ws, '(function(){var b=document.getElementById("connectRadio");return JSON.stringify({label:b?b.textContent:null,disabled:b?b.disabled:null})})()')
        print("connectRadio:", r)
        # any runtime errors? check srv status + try to grab console via window
        r = await evl(ws, 'JSON.stringify({srv:document.getElementById("srv")?document.getElementById("srv").textContent:null,hasBluetooth:!!navigator.bluetooth})')
        print("srv:", r)
asyncio.run(main())
