#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Read what the page actually is (URL, title, body text) after loading — detect cert interstitial.
Usage: python3 tools/qa_whatpage.py [port] [url]"""
import asyncio
import json
import os
import sys
import urllib.request

PORT=sys.argv[1]; URL=sys.argv[2]
def pages():
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json",timeout=15) as r:
        return [t for t in json.load(r) if t["type"]=="page"]
sys.path.insert(0,os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages"))
import websockets


async def main():
    p=pages()[0]
    async with websockets.connect(p["webSocketDebuggerUrl"],max_size=300_000_000) as ws:
        mid=0
        async def cmd(method,params=None):
            nonlocal mid; mid+=1
            await ws.send(json.dumps({"id":mid,"method":method,"params":params or {}}))
            while True:
                m=json.loads(await ws.recv())
                if m.get("id")==mid: return m
        await cmd("Runtime.enable"); await cmd("Page.enable")
        await cmd("Page.navigate",{"url":URL}); await asyncio.sleep(7)
        r=await cmd("Runtime.evaluate",{"expression":
          "JSON.stringify({href:location.href, url:document.URL, title:document.title, bodyText:(document.body.innerText||'').slice(0,300), origin:String(location.origin)})",
          "returnByValue":True})
        print("PAGE:", str(r.get("result",{}).get("result",{}).get("value"))[:500])
asyncio.run(main())
