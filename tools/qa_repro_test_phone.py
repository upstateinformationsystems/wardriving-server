#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Repro A16 black-page: inject in-page error hooks, navigate, read state + captured errors.
Usage: python3 tools/qa_repro_test_phone.py [port] [url] [mobile=0|1]"""
import asyncio
import json
import os
import sys
import urllib.request

PORT = sys.argv[1] if len(sys.argv) > 1 else "9222"
URL = sys.argv[2] if len(sys.argv) > 2 else "http://localhost:8000/client/?v76"
MOBILE = (sys.argv[3] if len(sys.argv) > 3 else "1") == "1"

def pages():
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json", timeout=15) as r:
        return [t for t in json.load(r) if t["type"] == "page"]

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages"))
import websockets


async def main():
    p = pages()[0]
    async with websockets.connect(p["webSocketDebuggerUrl"], max_size=300_000_000) as ws:
        mid = 0
        async def cmd(method, params=None):
            nonlocal mid; mid += 1
            await ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
            while True:
                m = json.loads(await ws.recv())
                if m.get("id") == mid: return m
        async def ev(expr):
            m = await cmd("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
            r = m.get("result", {})
            if "exceptionDetails" in r: return "EVEXC:"+r["exceptionDetails"].get("text","?")[:140]
            return r.get("result", {}).get("value")
        await cmd("Runtime.enable"); await cmd("Page.enable")
        if MOBILE:
            await cmd("Emulation.setDeviceMetricsOverride", {"width":412,"height":915,"deviceScaleFactor":3,"mobile":True})
            await cmd("Emulation.setTouchEmulationEnabled", {"enabled":True,"maxTouchPoints":1})
        # inject error hooks BEFORE navigation (persist across navigate)
        await cmd("Page.addScriptToEvaluateOnNewDocument", {"source":
          "window.__errs=[];"
          "window.addEventListener('error',e=>window.__errs.push('error:'+(e.message||e.type)+' @'+(e.filename?e.filename.split('/').pop():'')+':'+(e.lineno||'')));"
          "window.addEventListener('unhandledrejection',e=>window.__errs.push('rejection:'+(e.reason&&e.reason.message?e.reason.message:String(e.reason))));"
          'console.log("HOOKED");'})
        await cmd("Page.navigate", {"url": URL})
        await asyncio.sleep(10)
        state = await ev("JSON.stringify({mapId:!!document.getElementById('map'),canvasCnt:document.querySelectorAll('#map canvas').length,srv:(document.getElementById('srv')||{}).textContent||null,ver:(document.getElementById('clientVer')||{}).textContent||null,obs:(document.getElementById('obsCount')||{}).textContent||null,bodyH:document.body?document.body.scrollHeight:0,readyState:document.readyState,errs:window.__errs||[]})")
        print("RESULT:", str(state)[:600])
asyncio.run(main())
