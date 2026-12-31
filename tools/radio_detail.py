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


async def main():
    async with websockets.connect(ws_url, max_size=200_000_000) as ws:
        await ws.send(json.dumps({"id": 2, "method": "Runtime.evaluate",
                                  "params": {"expression":
                                    """JSON.stringify({
  radio: document.getElementById('radio')?document.getElementById('radio').textContent:null,
  noise: document.getElementById('noiseInfo')?document.getElementById('noiseInfo').textContent:null,
  srv: document.getElementById('srv')?document.getElementById('srv').textContent:null,
  radioTransport: (function(){var el=document.getElementById('radioTransport');return el?el.textContent.trim():null})(),
  provBtn: (function(){var b=document.getElementsByTagName('button');return null})()
})""",
                                    "returnByValue": True}}))
        while True:
            m = json.loads(await ws.recv())
            if m.get("id") == 2:
                print("detail:", m.get("result", {}).get("result", {}).get("value"))
                break

asyncio.run(main())
