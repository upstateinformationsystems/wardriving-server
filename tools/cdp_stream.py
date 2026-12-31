#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Stream console + network events from A16 Chrome until stdin closes or timeout."""
import asyncio
import json
import sys
import time

import requests
import websockets

PORT = "9222"
target = "auto"
duration = float(sys.argv[1]) if len(sys.argv) > 1 else 25

def pick_target():
    r = requests.get(f"http://127.0.0.1:{PORT}/json", timeout=5)
    pages = [t for t in r.json() if t.get("type") == "page"]
    for p in pages:
        u = p.get("url", "")
        if "client" in u or "wardriving" in u:
            return p["id"]
    return pages[0]["id"] if pages else None

async def main():
    tid = pick_target()
    if not tid:
        print("NO TARGET"); return
    url = f"ws://127.0.0.1:{PORT}/devtools/page/{tid}"
    mid = {"n": 0}
    async with websockets.connect(url, max_size=16*1024*1024) as ws:
        for m in ("Log.enable", "Network.enable"):
            mid["n"] += 1
            await ws.send(json.dumps({"id": mid["n"], "method": m, "params": {}}))
        # Enable the client's console: also pre-emptively wire a promise to dump
        # any 'clientLog' style entries. We'll just stream everything.
        print(f"[streaming console from {url} for {duration}s]", flush=True)
        start = time.time()
        seen = set()
        try:
            async for raw in ws:
                if time.time() - start > duration:
                    break
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                method = msg.get("method", "")
                params = msg.get("params", {})
                key = f"{method}:{json.dumps(params, sort_keys=True)[:120]}"
                if key in seen:
                    continue
                seen.add(key)
                if method == "Log.entryAdded":
                    e = params.get("entry", {})
                    print(f"[LOG] {e.get('text','')}", flush=True)
                elif method in ("Network.requestFailed", "Network.loadingFailed"):
                    req = params.get("request", {})
                    print(f"[NET-ERR] {params.get('errorText','')} {req.get('url','')}", flush=True)
                elif method == "Network.webSocketCreated":
                    print(f"[WS+] {params.get('url','')}", flush=True)
        except Exception as e:
            print("stream end:", repr(e), flush=True)
    print("[stream done]", flush=True)

asyncio.run(main())
