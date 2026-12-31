#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Clear origin storage (SW, caches, cachestorage) + reload via CDP Storage domain."""
import asyncio
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages"))
import websockets

CDP = "localhost:9222"

def first_page():
    req = urllib.request.urlopen(f"http://{CDP}/json/list")
    for p in json.load(req):
        if p["type"] == "page" and not p["url"].startswith("chrome://"):
            return p["webSocketDebuggerUrl"]
    raise RuntimeError("no page")

async def _rpc(ws, method, params=None):
    await ws.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
    while True:
        m = json.loads(await ws.recv())
        if m.get("id") == 1:
            return m.get("result", {})

async def main():
    async with websockets.connect(first_page(), max_size=200_000_000) as ws:
        await _rpc(ws, "Storage.clearDataForOrigin",
                   {"origin": "http://localhost:8000",
                    "storageTypes": "service_workers,cache_storage,indexdb,local_storage"})
        # hard reload without caches
        await _rpc(ws, "Page.enable")
        await _rpc(ws, "Network.enable")
        await _rpc(ws, "Network.setCacheDisabled", {"cacheDisabled": True})
        await _rpc(ws, "Page.reload", {"ignoreCache": True})
        print("cleared + reloaded")

asyncio.run(main())
