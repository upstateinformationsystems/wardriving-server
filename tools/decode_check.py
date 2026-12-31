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
        # probe inside module scope via a hook: app.js stores nothing global, but
        # radioClient is module-local. Try the window.__wardMap debug and radio text.
        await ws.send(json.dumps({"id": 2, "method": "Runtime.evaluate",
                                  "params": {"expression":
                                    """(function(){
  var out = {};
  out.radioText = document.getElementById('radio')?document.getElementById('radio').textContent:null;
  // look for myNodeNum depiction anywhere in the page body
  var bodyTxt = document.body.innerText || '';
  out.hasDEADBEEF = bodyTxt.includes('0xDEADBEEF');
  out.hasB7DCC02 = bodyTxt.includes('b7dcc02') || bodyTxt.includes('B7DCC02');
  // Node count / obs may hint decode health
  out.nodeCount = document.getElementById('nodeCount')?document.getElementById('nodeCount').textContent:null;
  out.obs = document.getElementById('obsCount')?document.getElementById('obsCount').textContent:null;
  return JSON.stringify(out);
})()""",
                                    "returnByValue": True}}))
        while True:
            m = json.loads(await ws.recv())
            if m.get("id") == 2:
                print("decode:", m.get("result", {}).get("result", {}).get("value"))
                break

asyncio.run(main())
