# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""ETag/304 on /api/grid (t_4665d77a).

Version = DB write generation + query-string hash. Unchanged generation →
If-None-Match earns a 304 (no body, ETag echoed, no-store preserved).
A write bumps the generation → next poll is a 200 with a new ETag.
"""
import time


def test_grid_etag_200_then_304_then_write_bumps(client, app):
    r1 = client.get("/api/grid")
    assert r1.status_code == 200, r1.data[:200]
    etag = r1.headers.get("ETag")
    assert etag, "200 response must carry an ETag"
    assert r1.headers.get("Cache-Control") == "no-store"

    r2 = client.get("/api/grid", headers={"If-None-Match": etag})
    assert r2.status_code == 304, (r2.status_code, r2.data[:200])
    assert r2.headers.get("ETag") == etag
    assert r2.headers.get("Cache-Control") == "no-store"
    assert r2.data in (b"", b"[]") or len(r2.data) == 0

    # A dot write bumps the DB generation → the same If-None-Match no longer
    # matches and the poll returns a fresh 200 with a new ETag.
    from wardriving.dots import DotArchive
    db = app.extensions["wardriving"]["db"]
    DotArchive(db).upsert("c-etag", [{
        "dot_id": "d-etag-1", "kind": "#9aa0a6",
        "ts": int(time.time() * 1000), "lat": 43.0, "lon": -79.0, "count": 1,
    }])
    r3 = client.get("/api/grid", headers={"If-None-Match": etag})
    assert r3.status_code == 200, (r3.status_code, r3.data[:200])
    assert r3.headers.get("ETag") and r3.headers["ETag"] != etag


def test_grid_etag_is_query_scoped(client):
    """Different query strings get different ETags (since= windows differ)."""
    a = client.get("/api/grid")
    b = client.get("/api/grid?since=1")
    assert a.headers.get("ETag") and b.headers.get("ETag")
    assert a.headers["ETag"] != b.headers["ETag"]
    # The since= variant's own ETag earns a 304 on repeat.
    r = client.get("/api/grid?since=1", headers={"If-None-Match": b.headers["ETag"]})
    assert r.status_code == 304
