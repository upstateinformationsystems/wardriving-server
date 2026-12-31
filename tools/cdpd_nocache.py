#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Disable HTTP+SW cache via CDP Network, then reload, then re-enable (or leave disabled for the page)."""
import asyncio
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages"))
import websockets

CDP = "localhost:9222"

def targets():
    req = urllib.request.urlopen(f"http://{CDP}/json/list")
    for p in json.load(req):
        if p["type"] == "page" and not p["url"].startswith("chrome://"):
            yield p

async def _rpc(ws, method, params=None, mid=1):
    await ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
    while True:
        m = json.loads(await ws.recv())
        if m.get("id") == mid:
            if "error" in m:
                raise RuntimeError(m["error"])
            return m.get("result", {})

async def main():
    t = next(targets())
    async with websockets.connect(t["webSocketDebuggerUrl"], max_size=200_000_000) as ws:
        await _rpc(ws, "Network.enable")
        await _rpc(ws, "Network.setCacheDisabled", {"cacheDisabled": True})
        # bounce through the service worker controller slot by reloading
        async def ev(expr):
            return (await _rpc(ws, "Runtime.evaluate", {"expression": expr, "returnByValue": True}))["result"].get("value")
        import time
        time.sleep(0.3)
        # force-reload bypassing caches; then clear SW
        await _rpc(ws, "Page.reload", {"ignoreCache": True})
        await asyncio.sleep(3)
        # try unregistering any SW from the fresh context
        try:
            r = await ev("(async ()=>{ const regs=await navigator.serviceWorker.getRegistrations(); for(const r of regs) await r.unregister(); return 'unregistered:'+regs.length; })()")
            # ev() doesn't await; do manual await via Runtime.evaluate awaitPromise
            r = await _rpc(ws, "Runtime.evaluate", {"expression": "(async ()=>{ const regs=await navigator.serviceWorker.getRegistrations(); for(const r of regs) await r.unregister(); return 'unregistered:'+regs.length; })()", "returnByValue": True, "awaitPromise": True})
            print("SW:", r["result"].get("value"))
        except Exception as e:
            print("SW note:", e)
        # now force-reload again so it runs WITHOUT the SW
        await _rpc(ws, "Page.reload", {"ignoreCache": True})

asyncio.run(main())
