#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Minimal CDP console-capture for the A16's Chrome.

Usage: python3 cdp_console.py [targetId] [seconds]
Connects to the page target WebSocket, enables Log + Network, prints
console entries / request failures, then optionally runs JS expressions.
"""
import asyncio
import json
import sys

import requests
import websockets

PORT = "9222"
target = sys.argv[1] if len(sys.argv) > 1 else ""
seconds = int(sys.argv[2]) if len(sys.argv) > 2 else 10

def pick_target():
    r = requests.get(f"http://127.0.0.1:{PORT}/json", timeout=5)
    pages = [t for t in r.json() if t.get("type") == "page"]
    if target:
        return target
    # prefer a live client/wardriving https page
    for p in pages:
        u = p.get("url", "")
        if "client" in u or "wardriving" in u:
            return p["id"]
    for p in pages:
        if p.get("url", "").startswith("https"):
            return p["id"]
    return pages[0]["id"] if pages else None

async def run(ws):
    counter = {"mid": 0}
    def nxt():
        counter["mid"] += 1
        return counter["mid"]
    # enable domains
    for m in ("Log.enable", "Network.enable"):
        await ws.send(json.dumps({"id": nxt(), "method": m, "params": {}}))
    # run a quick JS to surface current state
    expr = ("JSON.stringify({hasBt: !!navigator.bluetooth, "
            "radCk: window.__radCk, "
            "readyState: document.readyState})")
    await ws.send(json.dumps({"id": nxt(), "method": "Runtime.evaluate",
                              "params": {"expression": expr, "returnByValue": True,
                                         "awaitPromise": True}}))
    print(f"CONNECTED capturing {seconds}s (target {target or 'auto'})...", flush=True)
    try:
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            method = msg.get("method", "")
            params = msg.get("params", {})
            if method == "Log.entryAdded":
                e = params.get("entry", {})
                print(f"[console {e.get('level','?')}] {e.get('text','')}", flush=True)
            elif method == "Network.requestFailed":
                req = params.get("request", {})
                print(f"[req-FAILED] {req.get('url','')} err={params.get('errorText','')}", flush=True)
            elif method == "Network.loadingFailed":
                print(f"[load-FAILED] {params.get('url','')} err={params.get('errorText','')}", flush=True)
            elif method.startswith("Log."):
                pass
            elif "id" in msg and msg.get("id") == 1:
                # result of our Runtime.evaluate
                result = msg.get("result", {})
                val = result.get("result", {}).get("value") if "result" in result else msg.get("result")
                print(f"[evaluate] {val}", flush=True)
    except Exception as e:
        print("stream end:", e)

async def main():
    tid = pick_target()
    if not tid:
        print("NO PAGE TARGET")
        return
    url = f"ws://127.0.0.1:{PORT}/devtools/page/{tid}"
    async with websockets.connect(url, max_size=16*1024*1024) as ws:
        task = asyncio.create_task(run(ws))
        await asyncio.sleep(seconds)
        task.cancel()
        # drain briefly
        await asyncio.sleep(0.2)

asyncio.run(main())
