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


async def main():
    p = page()
    async with websockets.connect(p["webSocketDebuggerUrl"], max_size=200_000_000) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Runtime.enable"}))
        await ws.send(json.dumps({"id": 2, "method": "Log.enable"}))
        await ws.send(json.dumps({"id": 3, "method": "Page.enable"}))
        await ws.send(json.dumps({"id": 4, "method": "Page.reload", "params": {"ignoreCache": True}}))

        pending = {}
        msgs = []
        start = asyncio.get_event_loop().time()
        while asyncio.get_event_loop().time() - start < 8:
            try:
                m = json.loads(await asyncio.wait_for(ws.recv(), timeout=1))
            except (TimeoutError, Exception):
                continue
            meth = m.get("method")
            if meth in ("Runtime.exceptionThrown", "Runtime.consoleAPICalled", "Log.entryAdded"):
                msgs.append(m)
            elif m.get("id") in (1,2,3,4,5):
                pending[m["id"]] = m
        print("=== captured messages ===")
        for m in msgs[:25]:
            if m.get("method") == "Runtime.exceptionThrown":
                e = m.get("params", {}).get("exceptionDetails", {})
                print("EXC:", (e.get("exception", {}).get("description") or str(e)).replace("\\n"," | ")[:600])
            elif m.get("method") == "Log.entryAdded":
                e = m.get("params", {}).get("entry", {})
                print("LOG:", e.get("level"), ":", (e.get("text") or "").replace("\\n"," | ")[:400])
            elif m.get("method") == "Runtime.consoleAPICalled":
                t = m.get("params", {}).get("type")
                args = m.get("params", {}).get("args", [])
                txt = " ".join(str(a.get("value") or a.get("description") or "") for a in args)[:300]
                print("CONSOLE", t, ":", txt)
asyncio.run(main())
