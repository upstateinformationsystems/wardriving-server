# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Cell/dot ladder parity under the DOT-ONLY model (Gregory 2026-12-07).

"Cells represent summarized dots. If it isn't a dot, it doesn't belong in a
cell." The served grid is summarized from ward_dots (the client dot archive);
observations are retained but never paint. A cell's color equals the HIGHEST-
ranked dot kind in that cell's area (dots = truth, cells = quantized summary).

A hearing — the server's RF ear OR a recon client on the Wardriving channel —
GRADES the client's dot via the pkt_id join (green/teal/yellow); it never
paints a cell of its own. Ladder (low -> high): DROP(red) < DISC(purple) <
RX(cyan) < YELLOW < TEAL < BIDIR(green). Same rule at 100 m and 300 m.
"""
import os
import time

from wardriving.coverage import (
    COV_BIDIR,
    COV_DISC,
    COV_DROP,
    COV_RX,
    COV_TX,
    CoverageEngine,
    cell_opacity,
    classify,
    latlon_to_cell,
)
from wardriving.db import DB

from conftest import (DOT_CYAN, DOT_GRAY, DOT_GREEN, DOT_PURPLE, DOT_RED,
                      DOT_TEAL, DOT_YELLOW)

LADDER = [COV_DROP, COV_DISC, COV_RX, COV_TX, COV_BIDIR]  # low -> high (used tiers)
LADDER_RANK = {st: i for i, st in enumerate(LADDER)}


def rank(st):
    """Monotonic rank for the used tiers (TX/DEAD legacy, YELLOW/TEAL need observer)."""
    return LADDER_RANK[st]


def _dot(db, lat, lon, kind, dot_id, ts=None, client_id="c1", pkt_id=None):
    from wardriving.dots import DotArchive
    row = {"dot_id": dot_id, "kind": kind, "ts": ts or int(time.time() * 1000),
           "lat": lat, "lon": lon}
    if pkt_id is not None:
        row["pkt_id"] = pkt_id
    DotArchive(db).upsert(client_id, [row])


def test_classify_ladder_points():
    assert classify(None, 0) == COV_DROP                              # nothing → red
    assert classify(None, 0, heard=True) == COV_DISC                  # client heard → purple
    assert classify(-80, 1, has_rf=True) == COV_BIDIR                 # RF ear heard client → green
    assert classify(None, 0, acked=True) == COV_RX                    # ack, no RF → cyan (ack dot)
    assert classify(-40, 1, has_rf=True, acked=True) == COV_BIDIR     # RF heard (+ack) → green
    assert classify(-42, 1) == COV_TX            # bare rssi, no proof → TX (web report)
    assert classify(-42, 99, has_rf=True) == COV_BIDIR  # listener count adds nothing
    # Unusable RF measures are NOT a green proof (2026-10-27): the -128
    # no-signal sentinel and 0 replay artifacts stay cyan, never green.
    assert classify(-128, 1, has_rf=True) == COV_RX
    assert classify(0, 1, has_rf=True) == COV_RX


def test_old_two_listener_bar_is_gone():
    # >=2 listeners for same actor was the unreachable old BIDIR bar.
    # One RF listener with a usable signal IS the "server confirmed" green —
    # no ack required (2026-10-27). A late/separate ack is its own dot.
    assert classify(-70, 1, has_rf=True) == COV_BIDIR
    assert classify(-70, 2, has_rf=True) == COV_BIDIR
    assert classify(-70, 1, has_rf=True, acked=True) == COV_BIDIR


def test_red_dot_paints_red_cell(app):
    """A red (poll-timeout) dot paints a red cell — dots and cell agree.
    DOT-ONLY: the dot IS the artifact; a bare /api/report paints nothing."""
    c = app.test_client()
    h = {"X-API-Key": "test-secret-key"}
    # a report alone is an observation — retained, no cell
    c.post("/api/report", headers=h,
           json={"lat": 43.155, "lon": -78.900, "src": "app",
                 "app_id": "wardriver", "rssi": None, "note": "poll-timeout"})
    assert c.get("/api/grid").get_json() == [], "a report is not a dot"
    # the client's red dot syncs -> red cell
    c.post("/api/dots", headers={**h, "X-Client-Id": "wardriver"},
           json={"dots": [{"dot_id": "t1", "kind": DOT_RED, "ts": 1796680000000,
                           "lat": 43.155, "lon": -78.900}]})
    cells = c.get("/api/grid").get_json()
    assert cells
    assert any(x["status"] == 0 for x in cells), "a red dot must paint a red cell"


def test_green_dot_paints_green_cell():
    """A green (server-confirmed) dot paints a BIDIR (green) cell."""
    db = DB(":memory:")
    eng = CoverageEngine(db)
    _dot(db, 43.0, -78.8, DOT_GREEN, "g1")
    cell = eng.grid_replay()[0]
    assert cell["status"] == COV_BIDIR


def _grid_poll(c, pred, timeout=8.0):
    """Poll /api/grid until pred(body) or timeout. SWR (t_54c99f51): a read
    right after a write may be served the PREVIOUS body (X-Cache: STALE) while
    the background rebuild runs; bounded freshness is now part of the cache
    contract, so event-driven assertions poll instead of assuming one-shot
    inline rebuilds."""
    end = time.time() + timeout
    body = c.get("/api/grid").get_json()
    while time.time() < end and not pred(body):
        time.sleep(0.05)
        body = c.get("/api/grid").get_json()
    return body


def test_cell_keeps_top_of_ladder_across_events(app):
    """red -> cyan -> green monotone climb: cell = top recorded dot, always.
    DOT-ONLY: the climb is expressed by grading the SAME dot (pkt_id join) —
    red dot, then the server ear grades it green."""
    c = app.test_client()
    h = {"X-API-Key": "test-secret-key"}
    lat, lon = 43.16, -78.92
    # a red dot with a pkt_id the grading can match
    c.post("/api/dots", headers={**h, "X-Client-Id": "wardriver"},
           json={"dots": [{"dot_id": "climb", "kind": DOT_RED, "ts": 1796680000000,
                           "lat": lat, "lon": lon, "pkt_id": 12345}]})
    r1 = c.get("/api/grid").get_json()
    top1 = min(r1, key=lambda x: (x["sw_lat"], x["sw_lon"]))
    assert top1["status"] == COV_DROP
    # the server's RF ear hears the packet -> grades the dot green (in-process)
    from wardriving import dot_cells as dc
    db = app.extensions["wardriving"]["db"]
    dc.grade_dot(db, 12345, DOT_GREEN,
                 on_change=app.extensions["wardriving"]["coverage"]._invalidate_replay_cache)
    app.config.get("HOT_CACHE").invalidate()
    r2 = _grid_poll(c, lambda b: any(x["status"] == COV_BIDIR for x in b))
    top2 = min(r2, key=lambda x: (x["sw_lat"], x["sw_lon"]))
    ranks = [rank(top["status"]) for top in (top1, top2)]
    assert ranks == sorted(ranks), f"cell must never fall below its top dot: {ranks}"
    assert top2["status"] == COV_BIDIR


def test_signals_do_not_bleed_across_cells(app):
    """A dot at one location must NOT paint a cell at another location
    (user 2026-10-11: cell = top recorded dot IN THAT AREA).
    A green dot at cell A -> cell A green; a red dot 2.2 km away at cell B stays
    red (no cross-cell bleed)."""
    c = app.test_client()
    h = {"X-API-Key": os.environ["WARD_SECRET"]}
    T = 1796680000000
    # SEC-24 (2026-12-15): a server-rung kind asserted on the wire needs a
    # retained RF hearing behind it — seed the ear's side of the join first
    # (the honest flow: server_ack after a real hearing, then re-sync).
    app.extensions["wardriving"]["sink"].on_observation(
        {"ts": T, "src": "rf", "lat": 43.00, "lon": -78.80, "rssi": -66,
         "snr": 8, "hops": 1, "pkt_id": 7001, "portnum": "POSITION_APP",
         "actor_node": 6601, "listener_node": 1})
    # cell A (~43.00): a green dot (corroborated by the hearing above)
    c.post("/api/dots", headers={**h, "X-Client-Id": "wardriver"},
           json={"dots": [{"dot_id": "a", "kind": DOT_GREEN, "ts": T,
                           "pkt_id": 7001,
                           "lat": 43.00, "lon": -78.80}]})
    # cell B (~2.2 km north): a red dot (nothing proven THERE)
    c.post("/api/dots", headers={**h, "X-Client-Id": "wardriver"},
           json={"dots": [{"dot_id": "b", "kind": DOT_RED, "ts": T + 40_000,
                           "lat": 43.02, "lon": -78.80}]})
    cells = c.get("/api/grid").get_json()
    a = [x for x in cells if abs(x["sw_lat"] - 43.00) < 0.005]
    b = [x for x in cells if abs(x["sw_lat"] - 43.02) < 0.005]
    assert a and a[0]["status"] == COV_BIDIR, "cell A: green dot -> green"
    assert b and b[0]["status"] == COV_DROP, \
        f"cell B must stay RED (a dot at A must not bleed): got {b[0]['status']}"


def test_replay_sends_top_ranked_status_too(app):
    """Replay (ts outside live window) must still carry the top-ranked status."""
    c = app.test_client()
    h = {"X-API-Key": os.environ["WARD_SECRET"]}
    old_ts = 1_600_000_000_000
    # SEC-24 (2026-12-15): corroborate the server-rung assert with a
    # retained RF hearing (corroboration is existence+position, not time).
    app.extensions["wardriving"]["sink"].on_observation(
        {"ts": old_ts, "src": "rf", "lat": 43.05, "lon": -78.85, "rssi": -70,
         "snr": 6, "hops": 1, "pkt_id": 7002, "portnum": "POSITION_APP",
         "actor_node": 6602, "listener_node": 1})
    c.post("/api/dots", headers={**h, "X-Client-Id": "wardriver"},
           json={"dots": [{"dot_id": "old", "kind": DOT_GREEN, "ts": old_ts,
                           "pkt_id": 7002,
                           "lat": 43.05, "lon": -78.85}]})
    rows = c.get("/api/grid").get_json()
    target = [x for x in rows if abs(x["sw_lat"] - 43.05) < 0.01]
    assert target and target[0]["status"] == COV_BIDIR
    assert LADDER_RANK[target[0]["status"]] >= max(LADDER_RANK.values())


def test_grading_greens_a_dot_not_a_separate_cell(app):
    """The exact user case under the dot-only model: the client's dot is the
    only artifact. A retained RF hearing (server ear) GRADES that dot green via
    the pkt_id join — it never paints a second cell at the hearing's coords."""
    c = app.test_client()
    h = {"X-API-Key": "test-secret-key"}
    T = 1796680000000
    actor = 6600
    # the client's dot at cell A with the packet id it will be graded on
    c.post("/api/dots", headers={**h, "X-Client-Id": "wardriver"},
           json={"dots": [{"dot_id": "dA", "kind": DOT_GRAY, "ts": T,
                           "lat": 43.000, "lon": -78.80, "pkt_id": 999}]})
    # a retained RF observation at a DIFFERENT spot (the ear's view) — record only
    app.extensions["wardriving"]["sink"].on_observation(
        {"ts": T, "src": "rf", "lat": 43.0005, "lon": -78.8005, "rssi": -66,
         "actor_node": actor, "listener_node": 1, "pkt_id": 999})
    # grade the dot via the pkt_id join
    from wardriving import dot_cells as dc
    db = app.extensions["wardriving"]["db"]
    dc.grade_dot(db, 999, DOT_GREEN,
                 on_change=app.extensions["wardriving"]["coverage"]._invalidate_replay_cache)
    app.config.get("HOT_CACHE").invalidate()
    cells = _grid_poll(c, lambda b: any(x["status"] == COV_BIDIR for x in b))
    ax, ay = latlon_to_cell(43.000, -78.80)
    a = [x for x in cells if x["cell_x"] == ax and x["cell_y"] == ay]
    assert a and a[0]["status"] == COV_BIDIR, \
        f"the graded dot's cell must be green, got {a and a[0]['status']}"
    # exactly ONE cell — the hearing painted no cell of its own
    assert len(cells) == 1, f"grading must not create a second cell: {len(cells)}"


def test_foreign_rf_does_not_paint_a_cell(app):
    """User model 2026-10-27 + DOT-ONLY 2026-12-07: the SERVER ear hearing a
    node that is NOT a wardriving client is node-pill telemetry, not a coverage
    dot — it must NOT paint a cell at the foreign node's coordinates. Under the
    dot-only model NOTHING an observation does paints a cell; only a synced dot
    does."""
    c = app.test_client()
    foreign = 98000
    for lat, lon in [(43.00, -78.80), (43.00, -78.70)]:   # two foreign cells
        app.extensions["wardriving"]["sink"].on_observation(
            {"ts": 1796680000000, "src": "rf", "lat": lat, "lon": lon,
             "rssi": -60, "snr": 5, "actor_node": foreign, "listener_node": 1})
    cells = c.get("/api/grid").get_json()
    assert not cells, f"foreign RF alone must paint NO cells, got {len(cells)}"


def test_opacity_model_keeps_cell_after_decay():
    """30 d full opacity, 30 d decay, 10% floor — cell is never dropped."""
    now = 1_700_000_000_000
    assert cell_opacity(now, now) == 1.0
    assert cell_opacity(now - 15 * 86_400_000, now) == 1.0     # 15d: full
    o45 = cell_opacity(now - 45 * 86_400_000, now)
    assert abs(o45 - 0.55) < 0.01                              # 45d: mid-decay
    o60 = cell_opacity(now - 60 * 86_400_000, now)
    assert o60 == 0.10                                         # floor
    assert cell_opacity(now - 365 * 86_400_000, now) == 0.10  # floors, never drops


def test_client_parity_wiring_present():
    """The client must post poll-timeout reds, honor the GPS floor, and keep the
    live GPS dot stacked above every map element."""
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "app.js").read_text()
    assert "function postTimeoutReport" in src
    assert "postTimeoutReport(f)" in src                      # reap reports reds
    assert "if (!_gpsLocked) return" in src                  # GPS floor
    # live GPS dot is added last; the coverage raster inserts BELOW it
    assert src.index('id: "live-position-dot"') > src.index('id: "grid-fill"')
    assert src.index('"live-position-dot"') < src.index('map.addLayer({ id: "coverage-raster"')