#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Call /api/admin/grid/clear using the live service's WARD_SECRET (X-API-Key).
Prints result without echoing the key."""
import json
import subprocess
import urllib.request

# read WARD_SECRET from the running user service env
out = subprocess.run(["systemctl", "--user", "show", "wardriving", "-p", "Environment"],
                     capture_output=True, text=True).stdout
key = None
for tok in out.replace("\\x20", "\n").split():
    if tok.startswith("WARD_SECRET="):
        key = tok.split("=", 1)[1]
        break
if not key:
    print("NO WARD_SECRET in service env")
    raise SystemExit(1)

# before count
with urllib.request.urlopen("http://localhost:8000/api/grid") as r:
    before = len(json.load(r))

req = urllib.request.Request("http://localhost:8000/api/admin/grid/clear",
                             method="POST",
                             headers={"X-API-Key": key})
with urllib.request.urlopen(req) as r:
    res = json.load(r)

print("cells before:", before)
print("cleared:", res.get("cleared"))
print("backup:", res.get("backup"))
print("ok:", res.get("ok"))
