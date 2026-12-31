# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""HotCache rebuild-throttle (the 2026-12-06 accept-queue hang fix).

The hang: ingest calls invalidate() on every stored observation, and the
generation check fired on every write, so a churning RF ear kept the cache
permanently stale — every /api/grid, /api/health, /api/stats poll triggered a
fresh multi-second full-table rebuild. With 8 waitress threads all blocking on
the DB lock, the TCP accept queue (backlog 1024) saturated and the server
stopped accepting connections.

The fix: a min_refresh_interval floor throttles rebuilds regardless of how
often the mirror is marked stale. These tests pin that contract.
"""
import time

import pytest

from wardriving.hot_cache import HotCache


class _FakeDB:
    """A DB handle whose generation() we control, to simulate writes."""
    def __init__(self):
        self._gen = 0
    def bump(self):
        self._gen += 1
    def generation(self):
        return self._gen


@pytest.fixture
def cache(tmp_path):
    db_path = str(tmp_path / "t.db")
    import sqlite3
    conn = sqlite3.connect(db_path)
    # ward_dots is the served-grid source (dot-only model, 2026-12-07).
    conn.execute("""CREATE TABLE ward_dots (
        id INTEGER PRIMARY KEY, client_id TEXT, dot_id TEXT, ts INTEGER,
        lat REAL, lon REAL, kind TEXT, count INTEGER, graded_ts INTEGER)""")
    conn.commit()
    conn.close()
    fdb = _FakeDB()
    hc = HotCache(db_path, days=7, db=fdb, min_refresh_interval_s=5.0)
    hc.refresh()   # initial build
    return hc, fdb


def test_floor_throws_off_repeated_poll_rebuilds_when_no_new_writes(cache):
    """Once a rebuild has happened, a burst of polls with NO new writes must not
    rebuild again within the floor window. This is the hang fix: a churning ear
    that has gone quiet must not make every poll rebuild."""
    hc, fdb = cache
    rebuilds = 0
    orig_refresh = hc.refresh
    def counting_refresh():
        nonlocal rebuilds
        rebuilds += 1
        return orig_refresh()
    hc.refresh = counting_refresh

    # One write, then many polls — but consume the write first (one rebuild),
    # then poll repeatedly with no new writes.
    fdb.bump()
    hc.invalidate()
    hc.query_cells()          # rebuild #1 (consumes the write)
    after_first = rebuilds

    # Now poll 50x with NO new writes. The mirror is clean (gen matches), so
    # none should rebuild — and even if age/dirtiness flaged it, the floor caps it.
    for _ in range(50):
        hc.query_cells()

    extra = rebuilds - after_first
    assert extra == 0, (
        f"floor violated: {extra} extra rebuilds from 50 no-new-write polls "
        f"(expected 0; the hang was one rebuild per poll)")


def test_write_then_read_is_never_stale(cache):
    """A write followed immediately by a read MUST reflect the write, even
    inside the floor window — write-then-read correctness (tests, a client
    refreshing right after reporting). This is what a naive floor would break."""
    hc, fdb = cache
    # Add a real dot row so a rebuild would surface it.
    import sqlite3
    conn = sqlite3.connect(hc.db_path)
    conn.execute("""INSERT INTO ward_dots
        (client_id, dot_id, ts, lat, lon, kind, count)
        VALUES ('c7', 'd-stale', 9999999999999, 43.0, -78.9, '#9aa0a6', 1)""")
    conn.commit(); conn.close()
    fdb.bump()
    hc.invalidate()
    cells = hc.query_cells()   # immediate read after write — inside any floor window
    assert len(cells) >= 1, "write-then-read must see the new data (no stale read)"


def test_age_safety_net_honors_floor(cache):
    """With NO writes (clean mirror) but the age safety net tripped, the floor
    still caps how often an out-of-band change forces a rebuild. This is the
    pure-throttle path: no write counter to earn a rebuild through."""
    hc, fdb = cache
    hc.min_refresh_interval = 0.05   # 50ms floor
    hc.refresh_interval = 0.0        # age net trips immediately (out-of-band case)
    hc._gen_at_refresh = fdb.generation()  # clean: no write flagged it
    hc._writes_since_refresh = 0           # no writes pending
    rebuilds = 0
    orig_refresh = hc.refresh
    def counting_refresh():
        nonlocal rebuilds
        rebuilds += 1
        return orig_refresh()
    hc.refresh = counting_refresh

    # Poll repeatedly within the floor window: age-net says dirty, but the floor
    # (no writes pending) must suppress the rebuild.
    for _ in range(20):
        hc.needs_refresh()
    assert rebuilds == 0, f"floor violated with no writes: {rebuilds} rebuilds"

    time.sleep(0.06)   # let the floor expire
    assert hc.needs_refresh() is True, "after the floor expires, the age net must rebuild"


def test_invalidate_no_longer_zeroes_the_timer(cache):
    """invalidate() marks dirty via the generation marker but must NOT reset
    last_refresh (that was the bypass that defeated any throttle)."""
    hc, fdb = cache
    before = hc.last_refresh
    hc.invalidate()
    assert hc.last_refresh == before, "invalidate() must not zero last_refresh"
    assert hc._gen_at_refresh is None, "invalidate() must mark the mirror dirty"


def test_db_none_keeps_age_only_behavior(cache):
    """A cache with no DB handle (tests/fakes) keeps the original age-only
    refresh semantics — the floor must not break the no-db path."""
    db_path = cache[0].db_path
    hc = HotCache(db_path, days=7, db=None, min_refresh_interval_s=5.0)
    hc.refresh()
    # no db => generation check skipped; age check (60s default) not yet hit
    assert hc.needs_refresh() is False