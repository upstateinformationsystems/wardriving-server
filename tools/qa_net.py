#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Capture network requests+responses while loading a URL in CDP Chrome.
Usage: python3 tools/qa_net.py [port] [url]"""
import asyncio
import json
import os
import sys
import urllib.request

PORT = sys.argv[1] if len(sys.argv) > 1 else "9222"
URL = sys.argv[2] if len(sys.argv) > 2 else "http://localhost:8000/client/?v76"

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
        await cmd("Runtime.enable"); await cmd("Page.enable"); await cmd("Network.enable")
        order = []
        async def collect():
            for _ in range(4000):
                try: m = json.loads(await ws.recv())
                except Exception: return
                mm = m.get("method")
                if mm == "Network.requestWillBeSent":
                    e = m["params"]; req=e["request"]
                    order.append(("REQ", e["requestId"],
                        (req.get("url") or "")[:100], req.get("method"), req.get("url","").split("?")[0].rsplit("/",1)[-1]))
                elif mm == "Network.responseReceived":
                    e=m["params"]; resp=e.get("response",{})
                    order.append(("RESP", e["requestId"], str(resp.get("status")),
                        resp.get("mimeType","")[:30], resp.get("fromServiceWorker"), str(resp.get("url","")[:90])))
                elif mm == "Network.loadingFailed":
                    e=m["params"]; order.append(("FAIL", e["requestId"], e.get("errorText",""), str(e.get("blockedReason",""))[:40],""))
        t = asyncio.ensure_future(collect())
        await cmd("Page.navigate", {"url": URL})
        await asyncio.sleep(9)
        t.cancel()
        # dedupe chronological print, focus on script/doc/ws/fetch
        key = {}
        for kind, rid, a, b, c in order:
            key.setdefault(rid, (kind, a, b, c))
        print(f"--- {len(key)} unique resource events ---")
        for _rid,(kind,a,b,c) in key.items():
            # only show relevant
            if any(k in str(a) for k in ("client","app.js","version","sw.js","static","api/","/ws","manifest","key")) or kind=="RESP":
                print(f"{kind:5} {str(a)[:58]:58} {str(b)[:32]:32} {('sw='+str(c)) if c not in (None,'Null') else ''}")
asyncio.run(main())
