#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Capture a full-viewport screenshot of the first CDP page on a given port."""
import asyncio
import base64
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages"))
import websockets


async def main():
    port = sys.argv[1]
    out = sys.argv[2] if len(sys.argv) > 2 else "/tmp/shot.png"
    ws_url = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list"))[0]["webSocketDebuggerUrl"]
    async with websockets.connect(ws_url) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Page.captureScreenshot", "params": {"format": "png"}}))
        while True:
            msg = json.loads(await ws.recv())
            if msg.get("id") == 1:
                data = msg["result"]["data"]
                with open(out, "wb") as fh:
                    fh.write(base64.b64decode(data))
                print(out)
                return

asyncio.run(main())
