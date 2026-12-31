# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
import asyncio
import json
import os
import sys

page_id = "11"  # the Wardriving — Client page
ws_url = f"ws://localhost:9222/devtools/page/{page_id}"

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages"))
import websockets


async def main():
    async with websockets.connect(ws_url, max_size=200_000_000) as ws:
        # reload the page
        await ws.send(json.dumps({"id": 1, "method": "Page.reload"}))
        # read a few responses
        await asyncio.sleep(3.5)
        await ws.send(json.dumps({"id": 2, "method": "Runtime.evaluate",
                                  "params": {"expression":
                                    "JSON.stringify({mapReady:!!window.__wardMap,canvas:!!document.querySelector('#map canvas'),ver:(document.getElementById('clientVer')||{textContent:'?'}).textContent})",
                                    "returnByValue": True}}))
        while True:
            m = json.loads(await ws.recv())
            if m.get("id") == 2:
                print("reloaded state:", m.get("result", {}).get("result", {}).get("value"))
                break

asyncio.run(main())
