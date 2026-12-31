#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Disconnect/read the radio (Web Serial) in the host wardriving client tab.
Usage: python3 tools/radio_release.py [port]
Cycles the connectRadio control so the Meshtastic serial hold is released
(BLE on the A16 and Web Serial on the laptop are mutually exclusive)."""
import asyncio
import json
import os
import sys
import urllib.request

PORT = sys.argv[1] if len(sys.argv) > 1 else "9222"

def pages():
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json", timeout=15) as r:
        return [t for t in json.load(r) if t["type"] == "page"]

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages"))
import websockets


async def main():
    tabs = pages()
    client = next((t for t in tabs if "localhost:8000/client" in t.get("url","")), tabs[0] if tabs else None)
    if not client:
        print("NO-TAB"); return
    async with websockets.connect(client["webSocketDebuggerUrl"], max_size=300_000_000) as ws:
        mid = 0
        async def cmd(method, params=None):
            nonlocal mid; mid += 1
            await ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
            while True:
                m = json.loads(await ws.recv())
                if m.get("id") == mid:
                    rr = m.get("result", {})
                    return rr.get("result", {}).get("value") if "result" in rr else rr
        async def ev(expr):
            return await cmd("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
        await cmd("Runtime.enable")
        # read the connect radio button label
        label = await ev("(() => {const b=document.getElementById('connectRadio');return b?(b.textContent||'').trim():'NO-BTN';})()")
        print("connectRadio label:", label)
        # if it says Disconnect, click to release serial; if 'Connect', nothing to release
        act = await ev("""(() => {
          const b=document.getElementById('connectRadio');
          if(!b) return 'no-btn';
          const l=(b.textContent||'').toLowerCase();
          if(l.includes('disconnect')) { b.click(); return 'clicking-disconnect'; }
          return 'already-disconnected';
        })()""")
        print("action:", act)
        await asyncio.sleep(2)
        label2 = await ev("(() => {const b=document.getElementById('connectRadio');return b?(b.textContent||'').trim():'NO-BTN';})()")
        radio = await ev("(() => (document.getElementById('radio')||{}).textContent||null)()")
        print("after label:", label2, "| radio:", radio)
asyncio.run(main())
