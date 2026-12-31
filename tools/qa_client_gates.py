#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""CDP gate runner for wardriving desktop client — gates C1..C8 (TEST_SUITE.md §3).
Usage: python3 tools/qa_client_gates.py [port] [url]
Connects to a Chrome DevTools page, loads the client, and reports each gate.
"""
import asyncio
import json
import os
import sys
import urllib.request

PORT = sys.argv[1] if len(sys.argv) > 1 else "9222"
URL = sys.argv[2] if len(sys.argv) > 2 else "http://localhost:8000/client/?v76"

def pages():
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/json", timeout=15) as r:
        return [t for t in json.load(r) if t["type"] == "page"]

def find_client_tab():
    for t in pages():
        if "80" in t.get("url", ""):  # any localhost:8000 client tab
            return t
    return pages()[0] if pages() else None

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages"))
import websockets


async def main():
    p = find_client_tab()
    if not p:
        print("NO-TAB"); return
    ws_url = p["webSocketDebuggerUrl"]
    async with websockets.connect(ws_url, max_size=300_000_000) as ws:
        mid = 0
        async def cmd(method, params=None):
            nonlocal mid; mid += 1
            await ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
            while True:
                m = json.loads(await ws.recv())
                if m.get("id") == mid:
                    return m
        async def ev(expr):
            m = await cmd("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True})
            r = m.get("result", {})
            if "exceptionDetails" in r:
                return "EXC:" + r["exceptionDetails"].get("text", "?")[:120]
            return r.get("result", {}).get("value")
        await cmd("Runtime.enable"); await cmd("Page.enable")
        await cmd("Log.enable")
        logs = []
        async def log_later():
            pass
        # collect console errors
        async def _collect():
            while True:
                try:
                    m = json.loads(await asyncio.wait_for(ws.recv(), timeout=0.5))
                except Exception:
                    return
                if m.get("method") == "Log.entryAdded" and m.get("params",{}).get("entry",{}).get("level") in ("error","warning"):
                    logs.append(m["params"]["entry"].get("text",""))
        coll = asyncio.create_task(_collect())
        # navigate
        await cmd("Page.navigate", {"url": URL})
        await asyncio.sleep(8)
        gates = {}
        gates["C1_version"] = await ev("JSON.stringify({ver:self.CLIENT_VERSION, body:(document.getElementById('clientVer')||{textContent:'?'}).textContent})")
        gates["C2_mapready"] = await ev("JSON.stringify({mapReady:!!window.__wardMap, canvas:!!document.querySelector('#map canvas')})")
        gates["C3_srv"] = await ev("JSON.stringify({srv:(document.getElementById('srv')||{textContent:'?'}).textContent, cls:(document.getElementById('srv')||{className:'?'}).className})")
        gates["C4_cells"] = await ev("JSON.stringify({obs:(document.getElementById('obsCount')||{textContent:'?'}).textContent})")
        gates["C5_survey_ui"] = await ev("JSON.stringify({toggle:!!document.getElementById('surveyToggle'), ping:!!document.getElementById('surveyPing'), status:(document.getElementById('surveyStatus')||{textContent:'?'}).textContent})")
        # C6 mode switch via the real toggle (flips Active<->Passive each click)
        gates["C6_preswitch"] = await ev("(document.getElementById('surveyStatus')||{textContent:'?'}).textContent")
        await ev("document.getElementById('surveyToggle').click(); 'x'")
        await asyncio.sleep(1.5)
        gates["C6_switched"] = await ev("JSON.stringify({ui:(document.getElementById('surveyStatus')||{textContent:'?'}).textContent, on:document.getElementById('surveyToggle')?.classList.contains('on'), stored:localStorage.getItem('wardriving-surveymode')})")
        await ev("document.getElementById('surveyToggle').click(); 'x'")
        await asyncio.sleep(1.5)
        gates["C6_back"] = await ev("JSON.stringify({ui:(document.getElementById('surveyStatus')||{textContent:'?'}).textContent, on:document.getElementById('surveyToggle')?.classList.contains('on'), stored:localStorage.getItem('wardriving-surveymode')})")
        gates["C6_ping"] = await ev("try{document.getElementById('surveyPing').click(); 'no-throw'}catch(e){'THREW:'+e.message}")
        # C7 errors
        await asyncio.sleep(1)
        coll.cancel()
        gates["C7_logs"] = json.dumps(logs[-8:])
        for k, v in gates.items():
            print(f"## {k}: {str(v)[:160]}")
asyncio.run(main())
