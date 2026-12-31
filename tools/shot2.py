# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
import base64
import json
import os
import sys
import urllib.request

port = sys.argv[1] if len(sys.argv) > 1 else "9224"
out = sys.argv[2] if len(sys.argv) > 2 else os.path.expanduser("~/.hermes/screenshots/regression_fixed.png")
def page():
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/json") as r:
        for t in json.load(r):
            if t["type"] == "page" and "8000" in t["url"]:
                return t
path = page()["webSocketDebuggerUrl"]
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages"))
import asyncio

import websockets


async def main():
    async with websockets.connect(path, max_size=200_000_000) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Page.captureScreenshot", "params": {"format": "png"}}))
        while True:
            m = json.loads(await ws.recv())
            if m.get("id") == 1:
                with open(out, "wb") as fh:
                    fh.write(base64.b64decode(m["result"]["data"]))
                print("saved", out)
                return
asyncio.run(main())
