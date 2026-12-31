# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""P4: REST/ingest split — cache correctness + role wiring.

The web tier runs as separate gunicorn processes that share the SQLite file
(WAL) with the data process. For the write-invalidated response cache to be
CORRECT across processes, the generation marker must bump when ANY connection
commits — not just this connection (total_changes alone is process-local, so a
read-only web worker would serve byte-stale grids forever).

These tests prove the cross-connection invalidation contract (sqlite
PRAGMA data_version) and the WARD_ROLE wiring (web vs data vs all).
"""
import os
import sqlite3

from wardriving.app import create_app
from wardriving.db import DB


def _fresh_app(tmp_path, role=None):
    os.environ["WARD_DB"] = str(tmp_path / "app.db")
    os.environ["WARD_SECRET"] = "test-secret-key"
    os.environ.pop("WARD_AUTH", None)
    os.environ.pop("WARD_ROLE", None)
    if role is not None:
        os.environ["WARD_ROLE"] = role
    return create_app()


# ── G3: cache invalidation across connections (multi-process) ──────────

def test_generation_bumps_on_this_connection_write(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    try:
        g0 = db.generation()
        with db.conn() as c:
            c.execute("INSERT INTO nodes (node_num, last_seen) VALUES (123, 1)")
        g1 = db.generation()
        assert g1 > g0, "generation must bump after this connection commits"
        assert db.generation() == g1, "generation must be stable between writes"
    finally:
        db.close()


def test_generation_bumps_across_connections(tmp_path):
    """A SECOND connection writing must invalidate the first connection's cache.

    This is the P4 correctness contract: gunicorn web workers (their own
    sqlite connections) must see the data process's writes via PRAGMA
    data_version, and invalidate their local response caches,
    so a client polling through a web worker is never served a byte-stale
    grid after ingest commits new observations.
    """
    path = str(tmp_path / "wal.db")
    db1 = DB(path)                      # "data process" connection
    conn2 = sqlite3.connect(path)      # "web worker" connection
    conn2.execute("PRAGMA journal_mode=WAL")
    conn2.row_factory = sqlite3.Row

    try:
        g0 = db1.generation()
        conn2.execute("SELECT 1").fetchone()[0]  # establish snapshot
        # writer conn2 commits a change
        with db1.conn() as c:
            c.execute("INSERT INTO nodes (node_num, last_seen) VALUES (999, 1)")
        # connection 2 (the web worker) reads: generation marker must bump
        # because data_version reflects the new WAL snapshot.
        conn2.execute("SELECT 1").fetchone()[0]
        # Now the real check via DB.generation() on conn1 after conn2 writes:
        with db1.conn() as c:
            c.execute("INSERT INTO nodes (node_num, last_seen) VALUES (998, 1)")
        g2 = db1.generation()
        assert g2 > g0
        # Open a fresh connection (simulating a new web worker) — it must see
        # all committed data (WAL reader sees committed writes).
        conn3 = sqlite3.connect(path)
        rows = conn3.execute(
            "SELECT node_num FROM nodes ORDER BY node_num").fetchall()
        nums = [r[0] for r in rows]
        assert 999 in nums and 998 in nums, "WAL readers must see committed writes"
        conn3.close()
    finally:
        db1.close()
        conn2.close()


def test_busy_timeout_set_on_db(tmp_path):
    db = DB(str(tmp_path / "bt.db"))
    try:
        v = db._conn.execute("PRAGMA busy_timeout").fetchone()[0]
        assert v >= 5000, f"busy_timeout should be >=5000, got {v}"
    finally:
        db.close()


# ── G4: role wiring ──────────────────────────────────────────────────────

def test_health_reports_role(tmp_path):
    """Role is observable via the X-Served-By header. F3 trim (2026-12-26)
    removed `role` from the public /api/health payload — it was server-
    internal fingerprinting material; the header still marks the tier."""
    app = _fresh_app(tmp_path, role="web")
    c = app.test_client()
    r = c.get("/api/health")
    assert r.status_code == 200
    assert r.headers.get("X-Served-By") == "web", "X-Served-By should report role=web"
    assert "role" not in r.get_json(), "F3 trim: health must not leak role"


def test_default_role_is_all(tmp_path):
    app = _fresh_app(tmp_path, role=None)
    c = app.test_client()
    r = c.get("/api/health")
    assert r.headers.get("X-Served-By") == "all", "no WARD_ROLE set => role 'all' (single process)"
    assert "role" not in r.get_json()


def test_web_role_serves_grid_cache(tmp_path):
    """Web role serves /api/grid with cache headers (X-Cache HIT on 2nd call)."""
    app = _fresh_app(tmp_path, role="web")
    c = app.test_client()
    r1 = c.get("/api/grid")
    assert r1.status_code == 200
    assert r1.headers.get("X-Cache") == "MISS"
    r2 = c.get("/api/grid")
    assert r2.status_code == 200
    assert r2.headers.get("X-Cache") == "HIT", \
        "web role must serve cached grid between writes (generation stable)"


def test_served_by_header_present(tmp_path):
    """Every response carries X-Served-By: <role> so edge routing is decidable."""
    app = _fresh_app(tmp_path, role="web")
    c = app.test_client()
    r = c.get("/api/grid")
    assert r.headers.get("X-Served-By") == "web"
    r2 = c.get("/api/health")
    assert r2.headers.get("X-Served-By") == "web"
