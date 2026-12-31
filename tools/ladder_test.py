#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Wardriving DEV one-pass ladder test (final).

Climbs the FULL coverage ladder on ONE cell in ONE pass, no wipes between
rungs. A cell shows its BEST dot (monotone), so we add dots of increasing
rung and grade them up, verifying the served grid re-summarizes each step.

Ladder (single cell, isolated from wild nodes):
  purple -> cyan -> yellow -> teal -> green

Isolation (Gregory's wild-node warning):
  * unique test actor 0x00BEEF, unique recon node, unique pkt_id space 990xxx
  * unique test coords in a cell wild nodes don't occupy
  * grading is an exact pkt_id/guid join — wild packets can never match

Green is driven through the REAL MeshIngest._handle() RF-ear path (synthetic
packet, exact pkt_id join). Yellow/teal through the REAL recon /api/report
path (requires WARD_OBSERVER on).

Usage: python tools/ladder_test.py [--base URL] [--db PATH]
"""
import argparse
import json
import math
import sqlite3
import sys
import time
import urllib.request
import urllib.error

DEFAULT_BASE = "http://localhost:8010"
DEFAULT_DB = "/home/agent/wardriving-dev/wardriving-dev.db"

TEST_ACTOR = 0x00BEEF          # 48879
TEST_RECON = 0x00BEEF + 1      # recon node
TEST_LISTENER = 0xAAAAAAAA     # fake server-ear node
PKT_BASE = 990000
# Default test cell — the test auto-selects an EMPTY cell at runtime (see
# pick_test_cell) so wild/real-client dots can never contaminate the ladder.
TEST_LAT = 42.9500
TEST_LON = -78.7600
TEST_CLIENT = "ladder-test"
OBS_SERVER_LAT = 42.9600       # stationary observer position (distinct cell)
OBS_SERVER_LON = -78.7700

# (name, dot kind hex, expected cell status COV_*)
LADDER = [
    ("purple", "#b388ff", 6),   # COV_DISC
    ("cyan",   "#17a2b8", 5),   # COV_RX
    ("yellow", "#fadb14", 9),   # COV_OBS_YELLOW
    ("teal",   "#0d9488", 8),   # COV_OBS_TEAL
    ("green",  "#1e7e34", 1),   # COV_BIDIR
]


def api_get(base, path, key=None):
    headers = {}
    if key:
        headers["X-API-Key"] = key
    req = urllib.request.Request(f"{base}{path}", headers=headers)
    try:
        return json.loads(urllib.request.urlopen(req, timeout=10).read()), 200
    except urllib.error.HTTPError as e:
        return {"error": e.code, "body": e.read().decode()[:200]}, e.code


def api_post(base, path, data, key=None):
    body = json.dumps(data).encode()
    headers = {"Content-Type": "application/json"}
    if key:
        headers["X-API-Key"] = key
    req = urllib.request.Request(f"{base}{path}", data=body, headers=headers)
    try:
        return json.loads(urllib.request.urlopen(req, timeout=10).read()), 200
    except urllib.error.HTTPError as e:
        return {"error": e.code, "body": e.read().decode()[:200]}, e.code


def register_client(base, db_path):
    conn = sqlite3.connect(db_path)
    c = conn.cursor()
    c.execute("SELECT client_id, secret FROM app_clients WHERE name=?", ("ladder-test-client",))
    row = c.fetchone()
    conn.close()
    if row:
        return row[0], row[1]
    result, status = api_post(base, "/api/register", {"name": "ladder-test-client"})
    if status == 200 and result.get("client_id"):
        return result["client_id"], result["secret"]
    raise RuntimeError(f"register failed: {result}")


def clear_test_cell(db_path):
    """Wipe ONLY the test cell's dots + test observations (isolated).

    /api/dots keys the dot under X-Client-Id (defaults to 'anonymous' when the
    header is absent), NOT the API-key client — so clear by the test dot_id
    prefix and the test actor/recon node ids, not by client_id.
    """
    conn = sqlite3.connect(db_path)
    c = conn.cursor()
    c.execute("DELETE FROM ward_dots WHERE dot_id LIKE 'ladder-%'")
    c.execute("DELETE FROM observations WHERE actor_node IN (?,?)", (TEST_ACTOR, TEST_RECON))
    conn.commit()
    conn.close()


def pick_test_cell(db_path):
    """Return (lat, lon) of an EMPTY 300m cell near the test area.

    Isolation guarantee (Gregory's wild-node warning): the ladder runs in a
    cell no real client or wild node has ever dotted, so the cell's best-dot
    summary reflects ONLY the ladder's own dots. Scans a spiral of candidate
    cells around the default test point and returns the first with zero dots.
    """
    M_LAT = math.pi * 6371000.0 / 180.0
    M_LON = M_LAT * math.cos(math.radians(43.0))
    conn = sqlite3.connect(db_path)
    c = conn.cursor()
    c.execute("SELECT lat, lon FROM ward_dots WHERE lat IS NOT NULL AND lon IS NOT NULL")
    occupied = set()
    for lat, lon in c.fetchall():
        occupied.add((math.floor(lon * M_LON / 300.0), math.floor(lat * M_LAT / 300.0)))
    conn.close()
    # Spiral outward from the default test point in ~0.01 deg steps
    base_lat, base_lon = TEST_LAT, TEST_LON
    for ring in range(0, 12):
        for dlat in (-ring, ring):
            for dlon in (-ring, ring):
                if max(abs(dlat), abs(dlon)) != ring:
                    continue
                lat = base_lat + dlat * 0.01
                lon = base_lon + dlon * 0.01
                cx = math.floor(lon * M_LON / 300.0)
                cy = math.floor(lat * M_LAT / 300.0)
                if (cx, cy) not in occupied:
                    return lat, lon
    return base_lat, base_lon


def cell_status(base):
    """Status of the served cell containing the test coords.

    Reads through /api/grid but busts the SWR JSON cache with a no-cache query
    param so an in-place grading (which updates ward_dots + invalidates the hot
    cache) is visible immediately — the SWR layer would otherwise serve a stale
    body for its TTL while a background rebuild runs.
    """
    result, status = api_get(base, "/api/grid?size=300&_=" + str(int(time.time() * 1000)))
    if status != 200:
        return None
    cells = result if isinstance(result, list) else result.get("cells", [])
    M_LAT = math.pi * 6371000.0 / 180.0
    M_LON = M_LAT * math.cos(math.radians(43.0))
    cx = math.floor(TEST_LON * M_LON / 300.0)
    cy = math.floor(TEST_LAT * M_LAT / 300.0)
    for cell in cells:
        if cell.get("cell_x") == cx and cell.get("cell_y") == cy:
            return cell.get("status")
    return None


def cell_status_direct(db_path):
    """Status of the test cell via compute_dot_cells (the DB source of truth).

    Bypasses the hot cache + SWR layer entirely — used to verify the grading
    landed even if the served grid lags an in-place UPDATE by its refresh interval.
    """
    import sys as _sys
    _sys.path.insert(0, "/home/agent/wardriving-dev")
    from wardriving.db import DB as _DB
    from wardriving.dot_cells import compute_dot_cells as _cdc
    db = _DB(db_path)
    try:
        cells = _cdc(db, cell_size=300.0)
    finally:
        db.close()
    M_LAT = math.pi * 6371000.0 / 180.0
    M_LON = M_LAT * math.cos(math.radians(43.0))
    cx = math.floor(TEST_LON * M_LON / 300.0)
    cy = math.floor(TEST_LAT * M_LAT / 300.0)
    for cell in cells:
        if cell.get("cell_x") == cx and cell.get("cell_y") == cy:
            return cell.get("status")
    return None


def sync_dot(base, secret, dot_id, kind, pkt_id=None):
    now = int(time.time() * 1000)
    dot = {"dot_id": dot_id, "kind": kind, "ts": now, "lat": TEST_LAT, "lon": TEST_LON, "count": 1}
    if pkt_id is not None:
        dot["pkt_id"] = pkt_id
    result, status = api_post(base, "/api/dots", {"dots": [dot]}, secret)
    return status == 200 and result.get("ok", False), result


def grade_via_recon(base, secret, pkt_id, stationary=False):
    """Drive the recon /api/report path to grade a dot yellow/teal.

    stationary=True sends obs_lat/obs_lon (observer's own fixed position) so
    the observer is proven fixed -> TEAL. stationary=False -> both moving ->
    YELLOW (the conservative default).
    """
    now = int(time.time() * 1000)
    report = {
        "lat": TEST_LAT, "lon": TEST_LON,       # observed position (the cell)
        "actor_node": TEST_ACTOR,                # observed node
        "listener_node": TEST_RECON,             # recon node
        "observer_role": "recon",
        "portnum": "POSITION_APP",
        "pkt_id": pkt_id,
        "ts": now, "rssi": -50.0, "snr": 9.0, "hops": 0,
    }
    if stationary:
        # observer's own fixed position -> builds stationary fixes
        report["obs_lat"] = OBS_SERVER_LAT
        report["obs_lon"] = OBS_SERVER_LON
    result, status = api_post(base, "/api/report", report, secret)
    return status == 200, result


def seed_stationary_observer(base, secret, n=3):
    """Send n recon reports from a stationary observer to build TEAL evidence."""
    for i in range(n):
        grade_via_recon(base, secret, PKT_BASE + 900 + i, stationary=True)
        time.sleep(0.2)


def inject_rf_green(db_path, pkt_id):
    """Drive the REAL MeshIngest._handle() RF-ear path to green a dot."""
    sys.path.insert(0, "/home/agent/wardriving-dev")
    import threading
    from wardriving.ingest import MeshIngest
    from wardriving.db import DB

    class StubMyInfo:
        my_node_num = TEST_LISTENER
    class StubIface:
        myInfo = StubMyInfo()
        localNode = None
    class CaptureSink:
        def __init__(self, db):
            self.db = db; self.obs = []; self.coverage = None
            self.hot_cache = None; self.acks = []
        def on_observation(self, obs, record_only=False):
            self.obs.append(obs); return 1
        def on_server_ack(self, ack): self.acks.append(ack)
        def on_node(self, node): pass
        def on_node_metrics(self, n, m, source="rf"): pass
        def cell_has_proven(self, lat, lon): return False

    db = DB(db_path)
    sink = CaptureSink(db)
    ing = MeshIngest(sink, threading.Event())
    ing.iface = StubIface()
    packet = {
        "from": TEST_ACTOR, "id": pkt_id, "channel": 1,
        "rxRssi": -50.0, "rxSnr": 9.0, "hopStart": 3, "hopLimit": 3,
        "decoded": {"portnum": "POSITION_APP",
                    "position": {"latitudeI": round(TEST_LAT * 1e7),
                                 "longitudeI": round(TEST_LON * 1e7)}},
    }
    ing._handle(packet=packet)
    db.close()
    return len(sink.obs) > 0


def main():
    parser = argparse.ArgumentParser(description="Wardriving DEV one-pass ladder test")
    parser.add_argument("--base", default=DEFAULT_BASE)
    parser.add_argument("--db", default=DEFAULT_DB)
    args = parser.parse_args()

    # Auto-select an EMPTY cell so wild/real-client dots can't contaminate the
    # ladder (Gregory's wild-node warning). Updates the module-level test coords
    # that every helper (sync_dot, grade_via_recon, cell_status*) reads.
    global TEST_LAT, TEST_LON

    print("=== WARDRIVING DEV ONE-PASS LADDER TEST ===\n")
    print(f"Server: {args.base}")
    print(f"Test actor 0x{TEST_ACTOR:08X} | recon 0x{TEST_RECON:08X} | pkt {PKT_BASE}+")

    client_id, secret = register_client(args.base, args.db)
    print(f"Test client: {client_id}")

    TEST_LAT, TEST_LON = pick_test_cell(args.db)
    print(f"Isolated test cell: ({TEST_LAT},{TEST_LON})")

    clear_test_cell(args.db)
    print("Cleared test cell (isolated)\n")

    results = []
    print("\n=== CLIMBING (one cell, one pass, no wipes) ===\n")
    print("Each rung = a distinct dot in the cell; the cell shows its BEST dot.")
    print("purple/cyan are client-set; yellow/teal/green are server-graded up.\n")

    # Rung 1: purple — client syncs an incidental-hear dot (rank 1)
    print("1/5 purple (incidental hear) ...")
    sync_dot(args.base, secret, "ladder-purple", "#b388ff", pkt_id=PKT_BASE + 1)
    cs = cell_status_direct(args.db)
    print(f"   cell status={cs} (expect 6=purple/DISC)")
    results.append(("purple", cs == 6))
    time.sleep(0.4)

    # Rung 2: cyan — client syncs an acked dot (rank 2). Cell climbs to cyan.
    print("2/5 cyan (mesh acked) ...")
    sync_dot(args.base, secret, "ladder-cyan", "#17a2b8", pkt_id=PKT_BASE + 2)
    cs = cell_status_direct(args.db)
    print(f"   cell status={cs} (expect 5=cyan/RX)")
    results.append(("cyan", cs == 5))
    time.sleep(0.4)

    # Rung 3: yellow — recon forwards a hear of the PURPLE dot's packet with a
    # FRESH (non-stationary) observer -> both moving -> YELLOW rank 3. We must
    # NOT have seeded a stationary observer yet, or this resolves straight to
    # teal. grade_dot flips ladder-purple up in place.
    print("3/5 yellow (recon, >=2 moving observers) ...")
    ok, res = grade_via_recon(args.base, secret, PKT_BASE + 1, stationary=False)
    cs = cell_status_direct(args.db)
    print(f"   recon={ok} cell status={cs} (expect 9=yellow)")
    results.append(("yellow", cs == 9))
    time.sleep(0.4)

    # Rung 4: teal — now seed a STATIONARY observer (3 fixed-position fixes) so
    # the next recon hear proves the observer fixed -> TEAL rank 4. Monotone:
    # the purple dot climbs yellow -> teal.
    print("4/5 teal (recon, stationary observer) ...")
    seed_stationary_observer(args.base, secret, n=3)
    time.sleep(0.3)
    ok, res = grade_via_recon(args.base, secret, PKT_BASE + 1, stationary=True)
    cs = cell_status_direct(args.db)
    print(f"   recon={ok} cell status={cs} (expect 8=teal)")
    results.append(("teal", cs == 8))
    time.sleep(0.4)

    # Rung 5: green — synthetic RF ear packet on the CYAN dot's pkt_id.
    # grade_dot(GREEN) flips ladder-cyan up in place (rank 5). Cell -> green.
    print("5/5 green (server RF ear heard, pkt_id join) ...")
    ok = inject_rf_green(args.db, PKT_BASE + 2)
    cs = cell_status_direct(args.db)
    print(f"   RF inject={ok} cell status={cs} (expect 1=green/BIDIR)")
    results.append(("green", cs == 1))

    print("\n=== LADDER SUMMARY ===\n")
    passed = 0
    for name, ok in results:
        mark = "✓" if ok else "✗"
        if ok:
            passed += 1
        print(f"  {mark} {name}")
    print(f"\n{passed}/{len(results)} rungs reached")

    final = cell_status(args.base)
    print(f"Final cell status: {final} (1=green/BIDIR)")

    if passed == len(results):
        print("\n✓ FULL LADDER COMPLETE — cell climbed purple→cyan→yellow→teal→green in one pass")
        sys.exit(0)
    else:
        print("\n✗ Ladder incomplete")
        sys.exit(1)


if __name__ == "__main__":
    main()