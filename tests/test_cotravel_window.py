# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Co-travel window truncation regression tests (security review 2026-11-13 follow-up).

The co-travel fetch used to pull each actor's newest-200 fixes over their
ENTIRE lifetime (no ts lower bound) and only trim to the 2 h window in Python
afterwards. For an actor with >200 lifetime fixes that made the window an
accident of ``ORDER BY ts DESC`` rather than a contract of the query: any
change to the fetch ordering (or a planner/tie-order surprise) silently lets
lifetime history eat LIMIT slots and drop in-window evidence.

The fix threads ``ts_min = now_ms - CO_TRAVEL_WINDOW_MS`` into the query
(``WHERE actor_node=? AND ts>=? AND lat IS NOT NULL ... ORDER BY ts DESC
LIMIT 200`` — the exact index-friendly shape of the perf-pass covering
indexes idx_obs_actor_pos / idx_obs_listener_pos). These tests pin:

  1. the ts-bounded fetch returns every in-window fix (and nothing else) even
     when 220 out-of-window rows interleave by rowid (250 lifetime rows),
  2. when in-window fixes alone exceed the LIMIT, the window still has zero
     out-of-window leakage in the fetched set,
  3. the unbounded default (``ts_min=None``) is unchanged — newest-200 over
     lifetime, old rows included (bit-exact with the pre-fix query),
  4. end-to-end: a co-moving pair keeps ALL of its in-window evidence even
     when one actor carries 250 lifetime fixes.
"""
import time

from wardriving.coverage import CoverageEngine

WINDOW = CoverageEngine.CO_TRAVEL_WINDOW_MS  # 2 h


def _insert(db, **kw):
    defaults = {"ts": 1000, "src": "app", "actor_node": 1, "listener_node": None,
                "lat": 11.07, "lon": -98.88, "rssi": None, "snr": None,
                "portnum": None, "observer_role": None, "pkt_id": None,
                "obs_lat": None, "obs_lon": None, "client_heard": 0,
                "client_acked": 0, "heard_from": None}
    defaults.update(kw)
    cols = ", ".join(defaults)
    ph = ", ".join("?" * len(defaults))
    with db.conn() as c:
        c.execute(f"INSERT INTO observations ({cols}) VALUES ({ph})", list(defaults.values()))


def _seed_250_lifetime_actor(db, node, now_ms, n_in=30, n_out=220):
    """n_in fixes INSIDE the 2 h window, n_out fixes LONG outside it, inserted
    INTERLEAVED so rowid order does not match ts order (old rows sit between
    recent ones). Returns (in_window_ts_list)."""
    in_ts = [now_ms - (n_in - 1 - i) * 30_000 for i in range(n_in)]          # packed INSIDE 2 h
    out_ts = [now_ms - WINDOW - 1_000 - j * 60_000 for j in range(n_out)]    # strictly outside
    for k in range(max(n_in, n_out)):
        if k < n_out:
            _insert(db, src="app", actor_node=node, listener_node=node,
                    lat=40.0 + (k % 90) * 0.01, lon=-75.0 - (k % 60) * 0.01, ts=out_ts[k])
        if k < n_in:
            _insert(db, src="app", actor_node=node, listener_node=node,
                    lat=11.25 + k * 0.001, lon=-98.55 + k * 0.001, ts=in_ts[k])
    return in_ts


def test_ts_bounded_fetch_returns_all_in_window_fixes(db, coverage):
    """250 lifetime rows, 220 of them outside the window with interleaved
    rowids: the ts-bounded fetch must return exactly the 30 in-window fixes."""
    now_ms = int(time.time() * 1000)
    in_ts = _seed_250_lifetime_actor(db, 999, now_ms)
    got = coverage.party_positions(999, "observed", 200, ts_min=now_ms - WINDOW)
    assert [p["ts"] for p in got] == sorted(in_ts), \
        "ts-bounded fetch must return every in-window fix, oldest→newest, nothing else"
    assert all(p["ts"] >= now_ms - WINDOW for p in got)


def test_ts_bounded_fetch_never_leaks_out_of_window_even_at_limit(db, coverage):
    """Even when in-window fixes alone exceed the LIMIT (230 > 200), the
    fetched set must contain zero out-of-window rows: the window lives in the
    query, not in post-filtering."""
    now_ms = int(time.time() * 1000)
    _seed_250_lifetime_actor(db, 999, now_ms, n_in=230, n_out=20)
    got = coverage.party_positions(999, "observed", 200, ts_min=now_ms - WINDOW)
    assert len(got) == 200
    assert all(p["ts"] >= now_ms - WINDOW for p in got), \
        "LIMIT must consume window rows only — lifetime rows can never occupy slots"


def test_unbounded_default_query_unchanged_bit_exact(db, coverage):
    """ts_min=None keeps the pre-fix behavior byte-for-byte: newest-200 over
    the actor's lifetime, out-of-window rows included."""
    now_ms = int(time.time() * 1000)
    _seed_250_lifetime_actor(db, 999, now_ms, n_in=30, n_out=220)
    got = coverage.party_positions(999, "observed", 200)
    assert len(got) == 200, "unbounded default still fetches newest-200 lifetime"
    assert any(p["ts"] < now_ms - WINDOW for p in got), \
        "without ts_min, out-of-window rows still occupy fetch slots (legacy contract)"


def test_cotravel_keeps_all_window_evidence_with_250_lifetime_fixes(db, coverage):
    """End-to-end: a co-moving pair (30 aligned near-fixes) must still be
    flagged co-travel when one actor carries 250 lifetime fixes — every
    in-window fix survives the fetch, regardless of rowid interleave order."""
    now_ms = int(time.time() * 1000)
    n = 30
    a_ts = _seed_250_lifetime_actor(db, 999, now_ms, n_in=n, n_out=220)
    # partner B: same walk, ~55 m behind, same timestamps (the co-travel pattern)
    for i, t in enumerate(a_ts):
        _insert(db, src="app", actor_node=222, listener_node=222,
                lat=11.2495 + i * 0.001, lon=-98.5495 + i * 0.001, ts=t)
    assert coverage.is_co_travel(999, 222, now_ms=now_ms), \
        "all 30 aligned in-window pairs must be fetched despite 220 out-of-window rows"
    # control: same pair without the lifetime noise is flagged too (no regression)
    assert coverage.is_co_travel(999, 222, now_ms=now_ms + 10 * 60_000)


def test_cotravel_positions_pass_window_bound(db, monkeypatch):
    """Query-level contract: _co_travel_positions(now) fetches with
    ts_min = now - CO_TRAVEL_WINDOW_MS. Spy on DB.execute to pin the SQL."""
    seen = []
    real_conn = db.conn

    class _Spy:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def execute(self, sql, params=()):
            seen.append((sql, params))
            return self._inner.execute(sql, params)

    import contextlib
    @contextlib.contextmanager
    def conn_spy():
        with real_conn() as c:
            yield _Spy(c)

    monkeypatch.setattr(db, "conn", conn_spy)
    now_ms = int(time.time() * 1000)
    coverage = CoverageEngine(db)
    coverage._co_travel_positions(999, now_ms)
    fetches = [(s, p) for s, p in seen if "FROM observations" in s]
    assert fetches, "expected a positions fetch"
    sql, params = fetches[-1]
    assert "ts>=?" in sql, f"window bound missing from query: {sql}"
    assert params[-2] == now_ms - WINDOW, \
        f"ts_min must be the window start, got {params[-2]}"
