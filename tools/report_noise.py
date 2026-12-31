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
        # 1. Click the Report button to submit my position from the dev-node session
        r = await evl(ws, '(function(){var b=document.getElementById("report");if(!b)return "no-report-btn";b.click();return "report-clicked";})()')
        print("report:", r)
        await asyncio.sleep(2)
        # 2. Read noise floor + any report/sim message
        r = await evl(ws, 'JSON.stringify({noiseInfo:document.getElementById("noiseInfo")?document.getElementById("noiseInfo").textContent:null,noiseLabel:document.getElementById("noiseLabel")?document.getElementById("noiseLabel").textContent:null,simMsg:document.getElementById("simMsg")?document.getElementById("simMsg").textContent:null,srv:document.getElementById("srv")?document.getElementById("srv").textContent:null})')
        print("after report:", r)

asyncio.run(main())
