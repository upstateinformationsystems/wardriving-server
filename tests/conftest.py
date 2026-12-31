# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Pytest fixtures shared across the wardriving test suite."""
import os
import sys

import pytest

PKG = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, PKG)

# ensure no leaked PYTHONPATH contaminates the venv's deps
for k in ("PYTHONPATH",):
    os.environ.pop(k, None)


@pytest.fixture
def db(tmp_path):
    from wardriving.db import DB
    return DB(str(tmp_path / "test.db"))


@pytest.fixture
def coverage(db):
    from wardriving.coverage import CoverageEngine
    return CoverageEngine(db)


@pytest.fixture
def app(tmp_path, monkeypatch):
    """A Flask app against an isolated DB, with auth on by default and a known key."""
    from wardriving.app import create_app
    monkeypatch.setenv("WARD_DB", str(tmp_path / "app.db"))
    monkeypatch.setenv("WARD_SECRET", "test-secret-key")
    monkeypatch.delenv("WARD_AUTH", raising=False)
    # Observer mode off by default here so generic report tests see a pure
    # pass-through (the wardriver-as-observer tests set it ON themselves).
    monkeypatch.setenv("WARD_OBSERVER", "off")
    a = create_app()
    yield a
    a.extensions["wardriving"]["db"].close()


@pytest.fixture
def client(app):
    """Test client for the isolated app fixture."""
    return app.test_client()


# ── dot-only model helpers (Gregory's rule, 2026-12-07) ─────────────────
# "Cells represent summarized dots. If it isn't a dot, it doesn't belong in a
# cell." The served grid is summarized from ward_dots (the client dot archive),
# NOT observations. These helpers seed dots the way clients do, so grid tests
# can assert on the dot-sourced cells.

# Wire dot kinds (color hex) — StatusPalette.Dots, mirrored server-side in
# wardriving.dot_cells. Tests use these to express the rung a dot should reach.
DOT_GRAY = "#9aa0a6"      # pending
DOT_PURPLE = "#b388ff"    # heard
DOT_CYAN = "#17a2b8"      # acked
DOT_GREEN = "#1e7e34"     # server-confirmed
DOT_RED = "#bd2130"       # drop/timeout
DOT_TEAL = "#0d9488"      # observer-confirmed (fixed/hop)
DOT_YELLOW = "#fadb14"    # observer-confirmed (moving pair)
DOT_PINK = "#ff69b4"      # co-travel / skip


@pytest.fixture
def seed_dot(db):
    """Seed one client dot into ward_dots (the dot-sync write path).

    Returns the inserted row id. ``kind`` is the wire color hex (see the
    DOT_* constants above); ``pkt_id`` is the join key a hearing grades on.
    """
    from wardriving.dots import DotArchive
    archive = DotArchive(db)

    def _seed(lat, lon, kind=DOT_GRAY, client_id="c-test", dot_id=None,
              ts=None, pkt_id=None, count=1):
        import time as _t
        dot_id = dot_id or f"d-{lat}-{lon}-{kind}"
        rows = [{
            "dot_id": dot_id, "kind": kind, "ts": ts or int(_t.time() * 1000),
            "lat": lat, "lon": lon, "count": count,
        }]
        if pkt_id is not None:
            rows[0]["pkt_id"] = pkt_id
        archive.upsert(client_id, rows)
        with db.conn() as c:
            row = c.execute(
                "SELECT id FROM ward_dots WHERE client_id=? AND dot_id=?",
                (client_id, dot_id)).fetchone()
            return row["id"] if row else None
    return _seed


@pytest.fixture
def grade_dot(db, coverage):
    """Grade a dot by pkt_id (the server/recon hearing join), 2026-12-07.

    Invalidates the coverage replay cache on change so a grid query right
    after grading sees the graded dot (mirrors the live ingest/recon paths).
    """
    from wardriving import dot_cells as dc

    def _grade(pkt_id, grade_kind):
        return dc.grade_dot(db, pkt_id, grade_kind,
                            on_change=coverage._invalidate_replay_cache)
    return _grade
