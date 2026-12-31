# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
import asyncio
import json
import os
import sys

page_id = sys.argv[1] if len(sys.argv) > 1 else "13"
ws_url = f"ws://localhost:9222/devtools/page/{page_id}"

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages"))
import websockets


async def evl(ws, expr):
    await ws.send(json.dumps({"id": 1, "method": "Runtime.evaluate",
                              "params": {"expression": expr, "returnByValue": True}}))
    while True:
        m = json.loads(await ws.recv())
        if m.get("id") == 1:
            return m.get("result", {}).get("result", {}).get("value")

async def main():
    async with websockets.connect(ws_url, max_size=200_000_000) as ws:
        # click disconnect if the button says 'Disconnect radio'
        r = await evl(ws, '(function(){var b=document.getElementById("connectRadio");if(!b)return "no-btn";var label=(b.textContent||"").toLowerCase();if(label.includes("disconnect")){b.click();return "disconnecting";}return "label: "+b.textContent.trim();})()')
        print("disconnect:", r)
        await asyncio.sleep(1.5)
        r2 = await evl(ws, 'JSON.stringify({radio:document.getElementById("radio")?document.getElementById("radio").textContent:null,label:document.getElementById("connectRadio")?document.getElementById("connectRadio").textContent:null})')
        print("after:", r2)

asyncio.run(main())
