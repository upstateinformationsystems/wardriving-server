#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Wardriving DEV server regression test suite.

Tests all client data-flow paths against a running server. Designed to be
run after each build to verify the server is healthy and data flows correctly.

Usage:
    python tools/dev_regression_test.py [--base URL] [--keep-data]

Exit code: 0 = all tests passed, 1 = one or more failures.
"""
import argparse
import json
import sqlite3
import sys
import time
import urllib.request
import urllib.error
from collections import Counter

# Default to DEV server
DEFAULT_BASE = "http://localhost:8010"
DEFAULT_DB = "/home/agent/wardriving-dev/wardriving-dev.db"

# Test client (registered on first run, reused after)
TEST_CLIENT_NAME = "regression-test-client"

# Status legend (for reporting)
STATUS_LEGEND = {
    0: "red/DROP",
    1: "GREEN/BIDIR",
    5: "cyan/RX",
    6: "purple/DISC",
    8: "teal",
    9: "yellow",
}


def api_get(base, path, key=None):
    """GET from the API."""
    headers = {}
    if key:
        headers["X-API-Key"] = key
    req = urllib.request.Request(f"{base}{path}", headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=10)
        return json.loads(resp.read()), resp.status
    except urllib.error.HTTPError as e:
        return {"error": e.code, "body": e.read().decode()[:200]}, e.code


def api_post(base, path, data, key=None):
    """POST to the API."""
    body = json.dumps(data).encode()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["X-API-Key"] = key
    req = urllib.request.Request(f"{base}{path}", data=body, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=10)
        return json.loads(resp.read()), resp.status
    except urllib.error.HTTPError as e:
        return {"error": e.code, "body": e.read().decode()[:200]}, e.code


def clear_data(db_path):
    """Clear all test data for a clean slate."""
    conn = sqlite3.connect(db_path)
    c = conn.cursor()
    c.execute("DELETE FROM ward_dots")
    c.execute("DELETE FROM observations")
    c.execute("DELETE FROM ward_guids")
    conn.commit()
    conn.close()


def get_or_register_client(base, db_path):
    """Get the test client's secret, or register it if missing."""
    conn = sqlite3.connect(db_path)
    c = conn.cursor()
    # Try to find an existing regression test client
    c.execute("SELECT client_id, secret FROM app_clients WHERE name=?", (TEST_CLIENT_NAME,))
    row = c.fetchone()
    conn.close()
    
    if row:
        return row[0], row[1]
    
    # Register a new one
    result, status = api_post(base, "/api/register", {"name": TEST_CLIENT_NAME})
    if status == 200 and result.get("client_id"):
        return result["client_id"], result["secret"]
    
    raise RuntimeError(f"Failed to register test client: {result}")


def get_moto_g_secret(db_path):
    """Get the moto-g trusted client secret (DEV-only green path)."""
    conn = sqlite3.connect(db_path)
    c = conn.cursor()
    c.execute("SELECT secret FROM app_clients WHERE client_id='e35e572a'")
    row = c.fetchone()
    conn.close()
    return row[0] if row else None


def test_health(base):
    """T0: Server health check."""
    result, status = api_get(base, "/api/health")
    if status != 200:
        return False, f"Health check failed: {status}"
    
    version = result.get("version", "?")
    ingest_mode = result.get("ingest_mode", "?")
    watchdog = result.get("watchdog", {}).get("connected", False)
    
    if not watchdog:
        return False, "Watchdog not connected"
    
    return True, f"v{version}, ingest={ingest_mode}, watchdog=OK"


def test_app_report(base, client_id, client_secret):
    """T1: App position report (iOS/Android/web)."""
    now_ms = int(time.time() * 1000)
    report = {
        "lat": 43.0652, "lon": -78.8782,
        "alt": 200, "rssi": -45.0, "snr": 8.5, "hops": 0,
        "ts": now_ms
    }
    result, status = api_post(base, "/api/report", report, client_secret)
    
    if status != 200 or not result.get("ok"):
        return False, f"App report failed: {status} {result}"
    
    return True, "src='app' report accepted"


def test_dot_sync(base, client_secret, dot_id, kind, lat, lon):
    """T2-T4: Dot sync (gray/cyan/purple)."""
    now_ms = int(time.time() * 1000)
    dots = [{
        "dot_id": dot_id,
        "kind": kind,
        "ts": now_ms,
        "lat": lat, "lon": lon,
        "count": 1
    }]
    result, status = api_post(base, "/api/dots", {"dots": dots}, client_secret)
    
    if status != 200 or not result.get("ok"):
        return False, f"Dot sync failed: {status} {result}"
    
    return True, f"kind={kind} accepted"


def test_moto_g_rf(base, moto_g_secret):
    """T5: moto-g trusted RF report (DEV-only green path)."""
    if not moto_g_secret:
        return None, "moto-g client not found (skipped)"
    
    now_ms = int(time.time() * 1000)
    report = {
        "lat": 43.0655, "lon": -78.8785,
        "rssi": -30.0, "snr": 10.0, "hops": 0,
        "ts": now_ms
    }
    result, status = api_post(base, "/api/report", report, moto_g_secret)
    
    if status != 200 or not result.get("ok"):
        return False, f"moto-g report failed: {status} {result}"
    
    return True, "src promoted to 'rf' (DEV trust)"


def test_guid_registration(base, client_secret, guid):
    """T6: v2 guid registration dot."""
    now_ms = int(time.time() * 1000)
    dots = [{
        "dot_id": f"guid:{guid}",
        "kind": "guid",
        "ts": now_ms,
        "lat": 43.0656, "lon": -78.8786,
        "guid": guid,
        "count": 1
    }]
    result, status = api_post(base, "/api/dots", {"dots": dots}, client_secret)
    
    if status != 200 or not result.get("ok"):
        return False, f"Guid registration failed: {status} {result}"
    
    return True, f"guid={guid} registered"


def test_guid_grading(db_path, guid):
    """T7: Guid-join grading (simulated RF hearing)."""
    try:
        # Import from the same package the server runs (works when invoked
        # via the repo venv, or with the repo on sys.path).
        import os
        repo = os.environ.get("WARD_REPO", "/home/agent/wardriving-dev")
        if repo not in sys.path:
            sys.path.insert(0, repo)
        from wardriving.db import DB
        from wardriving.dot_cells import grade_dot_by_guid, guid_is_heard, GRADE_GREEN
        
        db = DB(db_path)
        
        # Check if heard (should be False — no RF hearing yet)
        heard = guid_is_heard(db, guid)
        if heard:
            return False, "guid already heard (unexpected)"
        
        # Grade it (simulate the ear hearing it)
        changed = grade_dot_by_guid(db, guid, GRADE_GREEN)
        if not changed:
            return False, "grading did not change the dot"
        
        # Verify
        with db.conn() as c:
            row = c.execute("SELECT kind, graded_ts FROM ward_dots WHERE survey_guid=?", (guid,)).fetchone()
            if row["kind"] != "#1e7e34":
                return False, f"kind is {row['kind']}, expected #1e7e34"
            if row["graded_ts"] is None:
                return False, "graded_ts not stamped"
        
        # Revert for clean state
        with db.conn() as c:
            c.execute("UPDATE ward_dots SET kind='guid', graded_ts=NULL WHERE survey_guid=?", (guid,))
        
        db.close()
        return True, "guid-join grading works"
    
    except Exception as e:
        return False, f"Grading test error: {e}"


def test_served_grid(base):
    """T8: Verify the served grid summarizes dots correctly."""
    result, status = api_get(base, "/api/grid?size=300")
    
    if status != 200:
        return False, f"Grid fetch failed: {status}"
    
    cells = result if isinstance(result, list) else result.get("cells", [])
    
    if not cells:
        return False, "Grid is empty (expected at least one cell)"
    
    # Count statuses
    status_counts = Counter(c.get("status") for c in cells)
    
    # Should have at least one cyan cell (from the cyan dot test)
    if status_counts.get(5, 0) == 0:
        return False, f"No cyan cells found (statuses: {dict(status_counts)})"
    
    return True, f"{len(cells)} cells, {dict(status_counts)}"


def main():
    parser = argparse.ArgumentParser(description="Wardriving DEV regression test")
    parser.add_argument("--base", default=DEFAULT_BASE, help="Server base URL")
    parser.add_argument("--db", default=DEFAULT_DB, help="SQLite DB path")
    parser.add_argument("--keep-data", action="store_true", help="Don't clear data before test")
    args = parser.parse_args()
    
    print("=== WARDRIVING DEV REGRESSION TEST ===\n")
    print(f"Server: {args.base}")
    print(f"DB: {args.db}\n")
    
    # Step 0: Health check
    print("T0: Server health ...")
    ok, msg = test_health(args.base)
    print(f"  {'✓' if ok else '✗'} {msg}")
    if not ok:
        sys.exit(1)
    
    # Step 1: Clear data (unless --keep-data)
    if not args.keep_data:
        print("\nClearing existing data ...")
        clear_data(args.db)
        print("  ✓ Cleared ward_dots, observations, ward_guids")
    
    # Step 2: Get/register test client
    print("\nSetting up test client ...")
    client_id, client_secret = get_or_register_client(args.base, args.db)
    print(f"  ✓ Client {client_id}")
    
    moto_g_secret = get_moto_g_secret(args.db)
    
    # Step 3: Run tests
    now = int(time.time() * 1000)
    results = []
    
    print("\n=== DATA-FLOW TESTS ===\n")
    
    print("T1: App position report (iOS/Android/web) ...")
    ok, msg = test_app_report(args.base, client_id, client_secret)
    results.append(("T1 app report", ok, msg))
    print(f"  {'✓' if ok else '✗'} {msg}")
    time.sleep(0.3)
    
    print("T2: Dot sync (gray pending) ...")
    ok, msg = test_dot_sync(args.base, client_secret, f"test-gray-{now}", "#9aa0a6", 43.0652, -78.8782)
    results.append(("T2 gray dot", ok, msg))
    print(f"  {'✓' if ok else '✗'} {msg}")
    time.sleep(0.3)
    
    print("T3: Dot sync (cyan acked) ...")
    ok, msg = test_dot_sync(args.base, client_secret, f"test-cyan-{now}", "#17a2b8", 43.0653, -78.8783)
    results.append(("T3 cyan dot", ok, msg))
    print(f"  {'✓' if ok else '✗'} {msg}")
    time.sleep(0.3)
    
    print("T4: Dot sync (purple incidental) ...")
    ok, msg = test_dot_sync(args.base, client_secret, f"test-purple-{now}", "#b388ff", 43.0654, -78.8784)
    results.append(("T4 purple dot", ok, msg))
    print(f"  {'✓' if ok else '✗'} {msg}")
    time.sleep(0.3)
    
    print("T5: moto-g trusted RF (DEV green path) ...")
    ok, msg = test_moto_g_rf(args.base, moto_g_secret)
    if ok is None:
        results.append(("T5 moto-g RF", None, msg))
        print(f"  ⊘ {msg}")
    else:
        results.append(("T5 moto-g RF", ok, msg))
        print(f"  {'✓' if ok else '✗'} {msg}")
    time.sleep(0.3)
    
    print("T6: v2 guid registration ...")
    test_guid = "abcdef1234567890"
    ok, msg = test_guid_registration(args.base, client_secret, test_guid)
    results.append(("T6 guid reg", ok, msg))
    print(f"  {'✓' if ok else '✗'} {msg}")
    time.sleep(0.3)
    
    print("T7: Guid-join grading ...")
    ok, msg = test_guid_grading(args.db, test_guid)
    results.append(("T7 guid grading", ok, msg))
    print(f"  {'✓' if ok else '✗'} {msg}")
    
    print("T8: Served grid ...")
    ok, msg = test_served_grid(args.base)
    results.append(("T8 served grid", ok, msg))
    print(f"  {'✓' if ok else '✗'} {msg}")
    
    # Summary
    print("\n=== SUMMARY ===\n")
    passed = sum(1 for _, ok, _ in results if ok is True)
    failed = sum(1 for _, ok, _ in results if ok is False)
    skipped = sum(1 for _, ok, _ in results if ok is None)
    
    print(f"Passed: {passed}")
    print(f"Failed: {failed}")
    print(f"Skipped: {skipped}")
    
    if failed > 0:
        print("\nFailed tests:")
        for name, ok, msg in results:
            if ok is False:
                print(f"  ✗ {name}: {msg}")
        sys.exit(1)
    else:
        print("\n✓ All tests passed")
        sys.exit(0)


if __name__ == "__main__":
    main()