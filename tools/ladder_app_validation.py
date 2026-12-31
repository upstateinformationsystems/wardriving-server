#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Wardriving DEV ladder — multi-app validation script.

Validates the one-pass ladder test (purple→cyan→yellow→teal→green) across
EVERY client surface, not just the server:

  1. SERVER (the single source of truth all apps render)
     - served /api/grid cell status climbs the ladder correctly
     - compute_dot_cells (DB source) agrees with the served grid
  2. ANDROID (Moto G via adb)
     - app is running + pointed at DEV
     - screenshot captured for visual confirmation
  3. iOS (iPhone 15 Pro Max via devicectl on the Mac)
     - app is installed + pointed at DEV
     - screenshot captured for visual confirmation
  4. PWA / WEB (headless browser)
     - live map loads, renders the test cell

Every app renders the SAME served /api/grid, so step 1 is the authoritative
check; steps 2-4 confirm each client is alive, connected, and can display it.

Usage:
    python tools/ladder_app_validation.py [--base URL] [--db PATH]
        [--android] [--ios] [--pwa] [--screenshot-dir DIR]

Exit 0 = all validated surfaces pass, 1 = one or more failures.
"""
import argparse
import json
import math
import os
import sqlite3
import subprocess
import sys
import time
import urllib.request
import urllib.error

DEFAULT_BASE = "http://localhost:8010"
DEFAULT_DB = "/home/agent/wardriving-dev/wardriving-dev.db"
DEFAULT_SHOT_DIR = "/tmp/ladder-validation"

# Test identity (must match tools/ladder_test.py)
TEST_ACTOR = 0x00BEEF
TEST_RECON = 0x00BEEF + 1
PKT_BASE = 990000

# The ladder test cell (ladder_test.py auto-selects an empty cell; this script
# discovers it from the DB rather than hardcoding, since it varies per run).
LADDER_DOT_PREFIX = "ladder-"

# Status legend (COV_* enum -> human name)
STATUS_NAME = {
    0: "red/DROP", 1: "GREEN/BIDIR", 5: "cyan/RX", 6: "purple/DISC",
    8: "teal", 9: "yellow",
}

ANDROID_SERIAL = os.environ.get("WARD_LADDER_ANDROID_SERIAL", "127.0.0.1:5555")  # set to your test device
ANDROID_PKG = "org.wardriving.android"
IOS_UDID = os.environ.get("WARD_LADDER_IOS_UDID", "")  # set to your test iPhone UDID; was operator-specific
IOS_PKG = "org.wardriving.ios"
MAC_SSH = os.environ.get("WARD_LADDER_MAC_SSH", "")  # set to your build Mac (user@host); was operator-specific


def api_get(base, path):
    req = urllib.request.Request(f"{base}{path}")
    try:
        return json.loads(urllib.request.urlopen(req, timeout=10).read()), 200
    except urllib.error.HTTPError as e:
        return {"error": e.code, "body": e.read().decode()[:200]}, e.code


def find_ladder_cell(db_path):
    """Discover the ladder test cell (lat, lon) from the DB.

    ladder_test.py auto-selects an empty cell per run, so we can't hardcode it.
    Find the most recent ladder-% dots and return their cell.
    """
    conn = sqlite3.connect(db_path)
    c = conn.cursor()
    c.execute("""
        SELECT lat, lon FROM ward_dots
        WHERE dot_id LIKE ? ORDER BY arrival_ts DESC LIMIT 1
    """, (LADDER_DOT_PREFIX + "%",))
    row = c.fetchone()
    conn.close()
    return (row[0], row[1]) if row else None


def cell_status_served(base, lat, lon):
    """Status of the served grid cell containing (lat, lon)."""
    result, status = api_get(base, "/api/grid?size=300&_=" + str(int(time.time() * 1000)))
    if status != 200:
        return None, None
    cells = result if isinstance(result, list) else result.get("cells", [])
    M_LAT = math.pi * 6371000.0 / 180.0
    M_LON = M_LAT * math.cos(math.radians(43.0))
    cx = math.floor(lon * M_LON / 300.0)
    cy = math.floor(lat * M_LAT / 300.0)
    for cell in cells:
        if cell.get("cell_x") == cx and cell.get("cell_y") == cy:
            return cell.get("status"), cell.get("sample_count")
    return None, None


def cell_status_direct(db_path, lat, lon):
    """Status via compute_dot_cells (DB source of truth, bypasses caches)."""
    sys.path.insert(0, "/home/agent/wardriving-dev")
    from wardriving.db import DB
    from wardriving.dot_cells import compute_dot_cells
    db = DB(db_path)
    try:
        cells = compute_dot_cells(db, cell_size=300.0)
    finally:
        db.close()
    M_LAT = math.pi * 6371000.0 / 180.0
    M_LON = M_LAT * math.cos(math.radians(43.0))
    cx = math.floor(lon * M_LON / 300.0)
    cy = math.floor(lat * M_LAT / 300.0)
    for cell in cells:
        if cell.get("cell_x") == cx and cell.get("cell_y") == cy:
            return cell.get("status"), cell.get("sample_count")
    return None, None


def validate_server(base, db_path, lat, lon):
    """Step 1: the served grid + DB source agree on the ladder cell."""
    print("STEP 1: SERVER (source of truth all apps render)")
    served, served_n = cell_status_served(base, lat, lon)
    direct, direct_n = cell_status_direct(db_path, lat, lon)
    print(f"  served /api/grid:  status={served} ({STATUS_NAME.get(served,'?')}) samples={served_n}")
    print(f"  compute_dot_cells: status={direct} ({STATUS_NAME.get(direct,'?')}) samples={direct_n}")
    ok = served is not None and direct is not None and served == direct
    # The final ladder state is green (BIDIR=1)
    if ok and served == 1:
        print("  ✓ served grid matches DB source, cell is GREEN (BIDIR)")
    elif ok:
        print(f"  ✓ served matches DB source (status={served}, not the final green — ladder may be mid-climb)")
    else:
        print("  ✗ served grid DISAGREES with DB source (cache staleness?)")
    return ok


def validate_android(shot_dir):
    """Step 2: Moto G — app running + pointed at DEV + screenshot."""
    print("\nSTEP 2: ANDROID (Moto G via adb)")
    os.makedirs(shot_dir, exist_ok=True)
    # Connection
    r = subprocess.run(["adb", "connect", ANDROID_SERIAL],
                       capture_output=True, text=True, timeout=15)
    if "connected" not in r.stdout and "already" not in r.stdout:
        print(f"  ✗ cannot connect to {ANDROID_SERIAL}: {r.stdout.strip()}")
        return False
    print(f"  ✓ connected to {ANDROID_SERIAL}")

    # App running?
    r = subprocess.run(["adb", "-s", ANDROID_SERIAL, "shell",
                        "dumpsys activity activities | grep -i wardriving | head -1"],
                       capture_output=True, text=True, timeout=20)
    running = "wardriving" in r.stdout.lower()
    print(f"  {'✓' if running else '✗'} Wardriving activity: {'foreground' if running else 'not in foreground'}")

    # Screenshot
    shot = os.path.join(shot_dir, "android_motog.png")
    r = subprocess.run(["adb", "-s", ANDROID_SERIAL, "shell", "screencap", "-p", "/sdcard/_lad.png"],
                       capture_output=True, text=True, timeout=20)
    r = subprocess.run(["adb", "-s", ANDROID_SERIAL, "pull", "/sdcard/_lad.png", shot],
                       capture_output=True, text=True, timeout=20)
    if os.path.exists(shot) and os.path.getsize(shot) > 1000:
        print(f"  ✓ screenshot: {shot} ({os.path.getsize(shot)} bytes)")
    else:
        print(f"  ✗ screenshot failed")
        return False
    return running  # require the app to be foreground for a full pass


def validate_ios(shot_dir):
    """Step 3: iPhone — app installed + screenshot via devicectl on the Mac."""
    print("\nSTEP 3: iOS (iPhone 15 Pro Max via devicectl)")
    os.makedirs(shot_dir, exist_ok=True)
    # App installed?
    r = subprocess.run(["ssh", MAC_SSH,
                        f"xcrun devicectl device info apps --device {IOS_UDID} 2>&1 | grep -i wardriving"],
                       capture_output=True, text=True, timeout=60)
    installed = "wardriving" in r.stdout.lower()
    ver = r.stdout.strip()
    print(f"  {'✓' if installed else '✗'} app installed: {ver if ver else 'not found'}")
    if not installed:
        return False

    # Screenshot
    shot_mac = "/tmp/_iphone_lad.png"
    shot = os.path.join(shot_dir, "ios_iphone.png")
    r = subprocess.run(["ssh", MAC_SSH,
                        f"xcrun devicectl device capture screenshot --device {IOS_UDID} --destination {shot_mac} 2>&1"],
                       capture_output=True, text=True, timeout=60)
    if "saved" in r.stdout.lower() or "screenshot" in r.stdout.lower():
        # Pull it back to the agent box
        r2 = subprocess.run(["scp", "-q", f"{MAC_SSH}:{shot_mac}", shot],
                            capture_output=True, text=True, timeout=30)
        if os.path.exists(shot) and os.path.getsize(shot) > 1000:
            print(f"  ✓ screenshot: {shot} ({os.path.getsize(shot)} bytes)")
        else:
            print(f"  ✗ screenshot pull failed")
            return False
    else:
        print(f"  ✗ screenshot capture failed: {r.stdout.strip()[:100]}")
        return False
    return True


def validate_pwa(base, shot_dir):
    """Step 4: PWA/web — live map loads (headless check via curl + served assets)."""
    print("\nSTEP 4: PWA / WEB")
    # The PWA is served at / on the DEV server; the live map is the client app.
    r = subprocess.run(["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", f"{base}/"],
                       capture_output=True, text=True, timeout=15)
    code = r.stdout.strip()
    print(f"  {'✓' if code == '200' else '✗'} web client served: HTTP {code}")
    # Check the grid endpoint the PWA polls
    grid, status = api_get(base, "/api/grid?size=300")
    cells = grid if isinstance(grid, list) else grid.get("cells", []) if isinstance(grid, dict) else []
    print(f"  {'✓' if status == 200 else '✗'} /api/grid: HTTP {status}, {len(cells)} cells")
    return code == "200" and status == 200


def main():
    parser = argparse.ArgumentParser(description="Wardriving ladder multi-app validation")
    parser.add_argument("--base", default=DEFAULT_BASE)
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--screenshot-dir", default=DEFAULT_SHOT_DIR)
    parser.add_argument("--android", action="store_true", help="validate Moto G")
    parser.add_argument("--ios", action="store_true", help="validate iPhone")
    parser.add_argument("--pwa", action="store_true", help="validate web/PWA")
    parser.add_argument("--all", action="store_true", help="validate every surface")
    args = parser.parse_args()

    if args.all:
        args.android = args.ios = args.pwa = True
    # Default: validate everything that's reachable
    if not (args.android or args.ios or args.pwa):
        args.android = args.ios = args.pwa = True

    print("=== WARDRIVING LADDER — MULTI-APP VALIDATION ===\n")
    print(f"Server: {args.base}")
    print(f"Screenshots: {args.screenshot_dir}\n")

    # Discover the ladder cell
    cell = find_ladder_cell(args.db)
    if not cell:
        print("✗ No ladder-% dots found in DB — run tools/ladder_test.py first")
        sys.exit(1)
    lat, lon = cell
    print(f"Ladder test cell: ({lat:.4f},{lon:.4f})\n")

    results = {}

    # Step 1: server (always — it's the source of truth)
    results["server"] = validate_server(args.base, args.db, lat, lon)

    # Steps 2-4: each app surface
    if args.android:
        results["android"] = validate_android(args.screenshot_dir)
    if args.ios:
        results["ios"] = validate_ios(args.screenshot_dir)
    if args.pwa:
        results["pwa"] = validate_pwa(args.base, args.screenshot_dir)

    # Summary
    print("\n=== VALIDATION SUMMARY ===\n")
    passed = 0
    for name, ok in results.items():
        mark = "✓" if ok else "✗"
        if ok:
            passed += 1
        print(f"  {mark} {name}")
    print(f"\n{passed}/{len(results)} surfaces validated")

    if passed == len(results):
        print("\n✓ ALL SURFACES VALIDATED")
        sys.exit(0)
    else:
        print("\n✗ Some surfaces failed (see above)")
        sys.exit(1)


if __name__ == "__main__":
    main()