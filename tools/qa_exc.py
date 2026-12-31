# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
import asyncio
import json
import os
import sys
import urllib.request

port = sys.argv[1] if len(sys.argv) > 1 else "9224"

def page():
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json") as r:
        for t in json.load(r):
            if t["type"] == "page":
                return t
    raise RuntimeError("no page")

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages"))
import websockets


async def main():
    p = page()
    async with websockets.connect(p["webSocketDebuggerUrl"], max_size=200_000_000) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Runtime.enable"}))
        await ws.send(json.dumps({"id": 2, "method": "Page.enable"}))
        await ws.send(json.dumps({"id": 3, "method": "Page.reload", "params": {"ignoreCache": True}}))
        start = asyncio.get_event_loop().time()
        while asyncio.get_event_loop().time() - start < 8:
            try:
                m = json.loads(await asyncio.wait_for(ws.recv(), timeout=1))
            except Exception:
                continue
            if m.get("method") == "Runtime.exceptionThrown":
                ed = m.get("params", {}).get("exceptionDetails", {})
                print("=== stack ===")
                for fr in ed.get("stackTrace", {}).get("callFrames", []):
                    print(" ", fr.get("url"), "line", fr.get("lineNumber"), "col", fr.get("columnNumber"))
                print("exc:", (ed.get("text") or "")[:200])
                print("desc:", (ed.get("exception", {}).get("description") or "")[:400])
asyncio.run(main())
