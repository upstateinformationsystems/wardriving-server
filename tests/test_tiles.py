# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for coverage raster tiles (F8).

DOT-ONLY MODEL (Gregory 2026-12-07): the tile renderer reads the dot-sourced
grid (grid_replay summarizes ward_dots), so a tile only renders where a DOT
landed — observations never paint.
"""
import math
import time

from conftest import DOT_GRAY


def _seed_cell_near(app, lat, lon):
    """Seed one DOT (the dot-only grid source)."""
    from wardriving.dots import DotArchive
    # ts must be FRESH (ms): grid_replay has a 60d age-out window (30d dwell
    # + 30d decay, admin-configurable 2026-12-08) — an epoch-1970 dot ages
    # out and the tile renders empty (404). Stale-fixture fix 2026-12-20.
    DotArchive(app.extensions["wardriving"]["db"]).upsert(
        "c-tile", [{"dot_id": "d-tile", "kind": DOT_GRAY,
                    "ts": int(time.time() * 1000),
                    "lat": lat, "lon": lon}])
    app.extensions["wardriving"]["coverage"]._invalidate_replay_cache()
    hc = app.config.get("HOT_CACHE")
    if hc is not None:
        hc.invalidate()


def test_tile_renders_png(client, app, tmp_path, monkeypatch):
    # Buffalo-ish point at zoom 11: tile x=927, y=... compute properly below
    lat, lon = 43.0, -78.9
    _seed_cell_near(app, lat, lon)
    z = 11
    n = 2 ** z
    x = int((lon + 180.0) / 360.0 * n)
    r = math.radians(lat)
    y = int((1.0 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2.0 * n)
    resp = client.get(f"/tiles/{z}/{x}/{y}.png")
    assert resp.status_code == 200
    assert resp.mimetype == "image/png"
    assert len(resp.data) > 100     # non-trivial PNG bytes


def test_tile_generation_bumps_on_grading_only_write(client, app):
    # 2026-12-23 perf review: grading is an in-place UPDATE (kind + graded_ts;
    # ts and row count unchanged). If the generation signature doesn't key on
    # the graded watermark, tiles rendered before a grade keep serving the
    # pre-grade color indefinitely — the renderer's documented "stale tiles are
    # never served" contract. The dot-first ordering hits exactly this path:
    # the ear hears a ping for an already-synced dot => grade only, no insert.
    from wardriving.dots import DotArchive
    from wardriving.dot_cells import GRADE_GREEN, grade_dot

    lat, lon = 43.0, -78.9
    db = app.extensions["wardriving"]["db"]
    DotArchive(db).upsert("c-tile", [{"dot_id": "d-grade", "kind": DOT_GRAY,
                                      "pkt_id": 424242,
                                      "ts": int(time.time() * 1000),
                                      "lat": lat, "lon": lon}])
    app.extensions["wardriving"]["coverage"]._invalidate_replay_cache()

    z = 11
    n = 2 ** z
    x = int((lon + 180.0) / 360.0 * n)
    r = math.radians(lat)
    y = int((1.0 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2.0 * n)

    resp1 = client.get(f"/tiles/{z}/{x}/{y}.png")
    assert resp1.status_code == 200
    before = resp1.data

    # The real grading write path (dot_cells.grade_dot): UPDATE kind +
    # graded_ts, monotone gray(0) -> green(5). on_change mirrors the ingest
    # wiring so the 2 s replay cache can't serve pre-grade cells back.
    cov = app.extensions["wardriving"]["coverage"]
    changed = grade_dot(db, 424242, GRADE_GREEN,
                        on_change=cov._invalidate_replay_cache)
    assert changed is True

    resp2 = client.get(f"/tiles/{z}/{x}/{y}.png")
    assert resp2.status_code == 200
    # Generation bumped => re-rendered from the graded dot => different pixels.
    assert resp2.data != before


def test_empty_tile_404(client):
    resp = client.get("/tiles/11/100/100.png")   # mid-ocean tile, no data
    assert resp.status_code == 404


def test_out_of_range_zoom(client):
    assert client.get("/tiles/3/0/0.png").status_code == 404
    assert client.get("/tiles/20/0/0.png").status_code == 404
