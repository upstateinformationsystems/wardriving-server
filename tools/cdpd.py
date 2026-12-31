#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Standalone CDP driver for the wardriving live noise-floor pass.
Usage:
  cdpd nav <url>         navigate first page to <url>
  cdpd eval '<js>'       evaluate JS (return by value)
  cdpd shot <out.png>    screenshot first page
  cdpd version           browser version
  cdpd targets           list page targets
"""
import asyncio
import base64
import json
import os
import sys
import urllib.request

CDP = "http://127.0.0.1:9222"

def _targets():
    with urllib.request.urlopen(f"{CDP}/json") as r:
        return json.load(r)

def _first_page():
    for t in _targets():
        if t["type"] == "page" and not t["url"].startswith("chrome://"):
            return t
    raise RuntimeError("no page target")

def _conn():
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages"))
    import websockets
    return websockets.connect(_first_page()["webSocketDebuggerUrl"], max_size=200_000_000)

async def _rpc(ws, method, params=None):
    await ws.send(json.dumps({"id": 1, "method": method, "params": params or {}}))
    while True:
        m = json.loads(await ws.recv())
        if m.get("id") == 1:
            if "error" in m:
                raise RuntimeError(m["error"])
            return m.get("result", {})

async def nav(url):
    async with _conn() as ws:
        res = await _rpc(ws, "Page.navigate", {"url": url})
        print("nav ok, loaderId", res.get("loaderId"))

async def evl(expr):
    async with _conn() as ws:
        res = await _rpc(ws, "Runtime.evaluate",
                         {"expression": expr, "returnByValue": True})
        return res.get("result", {}).get("value")

async def shot(path):
    async with _conn() as ws:
        res = await _rpc(ws, "Page.captureScreenshot", {"format": "png"})
        with open(path, "wb") as fh:
            fh.write(base64.b64decode(res["data"]))
        print(path)

async def version():
    with urllib.request.urlopen(f"{CDP}/json/version") as r:
        print(json.load(r).get("Browser"))

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    async def main():
        if cmd == "nav": await nav(sys.argv[2])
        elif cmd == "eval": print(await evl(sys.argv[2]))
        elif cmd == "shot": await shot(sys.argv[2])
        elif cmd == "version": await version()
        elif cmd == "targets":
            for t in _targets():
                if t["type"] == "page":
                    print(t["url"])
        else: print(__doc__)
    asyncio.run(main())
