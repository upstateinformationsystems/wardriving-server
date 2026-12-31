# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Coverage-aware route suggestion (kanban t_7c7ba8be, Feature E).

Two layers, mirroring the feature itself (house pattern, cf.
tests/test_projection.py / tests/test_gaps.py):

  1. The pure client module wardriving/static/client/nav.js, imported into
     node AS A REAL ES MODULE via its file:// URL — stronger than
     brace-extraction: it pins the SHIPPED module surface, not a copy.
     Every pin is a hand-computable closed form (1 deg = pi*R/180 m,
     haversine, nearest-neighbour order, exact deep-link strings) on
     fixture grid data — no network, no DOM, no browser.
  2. Wiring greps (app.js / index.html / version.js / sw.js): the toggle
     and its persistence, the dashed #f97316 route layers UNDER the
     session dots, the lazy removable import (delete nav.js and the rest
     of the client is unaffected), style.load + first-grid-fill refresh,
     the legend tail entry, the version bump, and the NO-SERVER-DEPENDENCY
     pins (no /api/nav fetch, no OSRM reference in app.js, nav.js NOT in
     the service-worker precache ASSETS list).

There is deliberately NO server layer: routing is client-side by design
(spec FR-12) — the client derives the empty cells from the /api/grid rows
it already holds. /api/grid itself is pinned by the pre-existing suite
(additive-only: this feature adds no endpoint and touches none).
"""
import json
import math
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLIENT = ROOT / "wardriving" / "static" / "client"
APP_JS = (CLIENT / "app.js").read_text(encoding="utf-8")
HTML = (CLIENT / "index.html").read_text(encoding="utf-8")
VERSION_JS = (CLIENT / "version.js").read_text(encoding="utf-8")
NAV_JS = CLIENT / "nav.js"
NODE = shutil.which("node")

# Same conventions as the client: spherical earth, R = 6371000 m.
R = 6371000.0
DEG_M = math.pi * R / 180.0
M_LON = DEG_M * math.cos(math.radians(43))  # metres per deg lon at the ref lat


def _hav(lat1, lon1, lat2, lon2):
    """Haversine metres — the closed form the client mirrors (expected
    values are computed IN-TEST from pi*R/180, never a copied constant)."""
    rad = math.radians
    d_lat = rad(lat2 - lat1)
    d_lon = rad(lon2 - lon1)
    a = (math.sin(d_lat / 2) ** 2
         + math.cos(rad(lat1)) * math.cos(rad(lat2)) * math.sin(d_lon / 2) ** 2)
    return 2 * R * math.asin(math.sqrt(a))


def _nn_order(stops, anchor):
    """Nearest-neighbour simulation (strict < keeps the earlier index on
    ties — the same rule navOrderWaypoints implements) for the cross-check."""
    rem = list(stops)
    out = []
    clat, clon = anchor["lat"], anchor["lon"]
    while rem:
        best, best_d = 0, None
        for i, s in enumerate(rem):
            d = _hav(clat, clon, s["lat"], s["lon"])
            if best_d is None or d < best_d:
                best, best_d = i, d
        pick = rem.pop(best)
        out.append(pick["tag"])
        clat, clon = pick["lat"], pick["lon"]
    return out


def _cell_at(lat, lon, x, y=0, status=0, size=300, **extra):
    """A grid row whose navCellCenter lands EXACTLY at (lat, lon): the sw
    corner is back-computed with the same constants the module uses, so the
    centre = sw + half-cell reproduces (lat, lon) to within fp noise."""
    c = {"cell_x": x, "cell_y": y, "cell_size": size, "status": status,
         "sw_lat": lat - (size / 2) / DEG_M,
         "sw_lon": lon - (size / 2) / M_LON}
    c.update(extra)
    return c


def _nav(script: str):
    """Run JS against the REAL nav.js ES module (file:// import — node
    smoke-verified 2026-12-25). Returns the parsed console.log JSON."""
    assert NODE, "node not available"
    url = NAV_JS.resolve().as_uri()
    p = subprocess.run(
        [NODE, "--input-type=module", "-e",
         f"import * as nav from {json.dumps(url)};\n{script}"],
        capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, f"node failed: {p.stderr[-800:]}"
    return json.loads(p.stdout)


def _extract_fn(src: str, name: str) -> str:
    """Brace-match a top-level `function <name>(...) {...}` out of app.js
    (house harness pattern, cf. tests/test_projection.py)."""
    i = src.index(f"function {name}")
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        if src[k] == "{":
            depth += 1
        elif src[k] == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError(f"unbalanced braces in function {name}")


# ── 1 · the pure module: surface + purity ─────────────────────────────────

@pytest.mark.skipif(NODE is None, reason="node not available")
def test_nav_module_is_pure_es_module():
    text = NAV_JS.read_text(encoding="utf-8")
    # No static imports, no DOM, no storage, no network: importable from a
    # bare node and from the browser alike (the purity the removable
    # posture and the node harness both rely on).
    assert re.search(r"^import ", text, re.M) is None
    for tok in ("document.", "window.", "localStorage", "fetch(",
                "require(", "await import"):
        assert tok not in text, f"nav.js must stay pure (found {tok!r})"
    out = _nav(
        "console.log(JSON.stringify({d: nav.NAV_DEFAULTS,"
        " frozen: Object.isFrozen(nav.NAV_DEFAULTS),"
        " note: nav.NAV_SAFETY_NOTE, keys: Object.keys(nav).sort()}));")
    d = out["d"]
    assert d["planCells"] == 8 and d["hopStops"] == 3
    assert d["lookaheadCells"] == 3 and d["corridorM"] == 1500
    assert d["agingWindowMs"] == 1800000 and d["refLatDeg"] == 43
    assert d["earthRM"] == 6371000.0
    assert out["frozen"] is True
    assert "nav app" in out["note"] and "Wardriving" in out["note"]
    assert "navBuildPlan" in out["keys"] and "navOsrTripUrl" in out["keys"]


# ── 2 · haversine closed forms ─────────────────────────────────────────────

@pytest.mark.skipif(NODE is None, reason="node not available")
def test_nav_haversine_closed_form_pins():
    out = _nav("""
const eq   = nav.navHaversineM(0, 0, 0, 1);       // 1 deg along the equator
const mer  = nav.navHaversineM(43, -78, 44, -78); // 1 deg along a meridian
const zero = nav.navHaversineM(43, -78, 43, -78);
const sym  = Math.abs(nav.navHaversineM(43, -78, 12.5, 3.25)
                    - nav.navHaversineM(12.5, 3.25, 43, -78));
const anti = nav.navHaversineM(0, 0, 0, 180);     // half circumference
console.log(JSON.stringify({eq, mer, zero, sym, anti}));
""")
    assert out["eq"] == pytest.approx(DEG_M, rel=1e-9)
    assert out["mer"] == pytest.approx(DEG_M, rel=1e-9)
    assert out["zero"] == pytest.approx(0.0, abs=1e-9)
    assert out["sym"] == pytest.approx(0.0, abs=1e-9)
    assert out["anti"] == pytest.approx(math.pi * R, rel=1e-9)


# ── 3 · cell centres mirror the painted grid exactly ───────────────────────

@pytest.mark.skipif(NODE is None, reason="node not available")
def test_nav_cell_center_mirrors_cell_center():
    # app.js cellCenter() is the function that decides WHERE the session
    # dots land; nav stops must sit exactly on those centres, so pin
    # navCellCenter against the real app.js implementation (extracted, run
    # in node with window absent -> gridRefLat() falls back to 43, the
    # production default) AND against in-test closed forms.
    appjs = "\n".join(_extract_fn(APP_JS, n)
                      for n in ("gridRefLat", "cellToLonLat", "cellCenter"))
    # cellToLonLat reads the module-level EARTH_R constant — inject the REAL
    # line from app.js (parity with cellCenter's literal 6371000.0 is then
    # proven by the assertions below, not assumed).
    m = re.search(r"^const EARTH_R\s*=\s*[^;]+;", APP_JS, re.M)
    assert m, "EARTH_R constant not found in app.js"
    out = _nav(m.group(0) + "\n" + appjs + """
const proj = {cell_x: 123, cell_y: 456, cell_size: 300, status: 0};
const swc  = {sw_lat: 42.9, sw_lon: -78.8, cell_size: 300,
              cell_x: 7, cell_y: 9, status: 0};
console.log(JSON.stringify({
  proj: [nav.navCellCenter(proj, 43), cellCenter(proj)],
  sw:   [nav.navCellCenter(swc, 43),  cellCenter(swc)],
}));
""")
    # closed forms (computed IN-TEST)
    assert out["proj"][0][0] == pytest.approx((123 + 0.5) * 300 / M_LON, rel=1e-12)
    assert out["proj"][0][1] == pytest.approx((456 + 0.5) * 300 / DEG_M, rel=1e-12)
    assert out["sw"][0][0] == pytest.approx(-78.8 + 150 / M_LON, rel=1e-12)
    assert out["sw"][0][1] == pytest.approx(42.9 + 150 / DEG_M, rel=1e-12)
    # parity with the REAL app.js cellCenter at the production ref lat
    assert out["proj"][0] == pytest.approx(out["proj"][1], rel=1e-12)
    assert out["sw"][0] == pytest.approx(out["sw"][1], rel=1e-12)


# ── 4 · tier classification (FR-1/FR-2) ────────────────────────────────────

@pytest.mark.skipif(NODE is None, reason="node not available")
def test_nav_cell_tier_pins():
    now = 1_000_000_000_000
    out = _nav("""
const now = %d;
const t = (c, o) => nav.navCellTier(c, now, o || {});
console.log(JSON.stringify({
  freshGreen:      t({status: 1, last_proven_ts: now - 60000}),
  boundaryGreen:   t({status: 1, last_proven_ts: now - 1800000}),
  agingGreen:      t({status: 1, last_proven_ts: now - 1800001}),
  tealViaLastTs:   t({status: 8, last_ts: now - 2000000}),
  greenNoTs:       t({status: 1}),
  provenPreferred: t({status: 1, last_proven_ts: now - 60000,
                      last_ts: now - 999999999}),
  red:             t({status: 0, last_ts: now - 999999999}),
  cyanNotProven:   t({status: 5, last_proven_ts: now}),
  customGreen:     t({status: 5, last_proven_ts: now}, {greenSet: {5: 1}}),
  customNonGreen:  t({status: 1, last_proven_ts: now}, {greenSet: {5: 1}}),
  nullCell:        t(null),
}));
""" % now)
    assert out["freshGreen"] is None          # confirmed within window: skip
    assert out["boundaryGreen"] is None       # exactly at window: still fresh
    assert out["agingGreen"] == 1             # window + 1 ms: aging candidate
    assert out["tealViaLastTs"] == 1          # last_ts fallback (cellProvenTs rule)
    assert out["greenNoTs"] == 1              # a green with no ts is NEVER skipped
    assert out["provenPreferred"] is None     # last_proven_ts beats a stale last_ts
    assert out["red"] == 0                    # open: top-value candidate
    assert out["cyanNotProven"] == 0          # cyan RX is NOT proven (GREEN_SET {1,8})
    assert out["customGreen"] is None         # greenSet is injectable (live ladder)
    assert out["customNonGreen"] == 0
    assert out["nullCell"] is None


# ── 5 · candidate-pool selection, ranking, cap, forcing (FR-1/2/3) ─────────

@pytest.mark.skipif(NODE is None, reason="node not available")
def test_nav_select_empty_cells_ranking_cap_force():
    now = 1_000_000_000_000
    out = _nav("""
const now = %d;
const cells = [
  {cell_x: 10, cell_y: 10, cell_size: 300, status: 1, last_proven_ts: now - 60000},
  {cell_x: 20, cell_y: 20, cell_size: 300, status: 1, last_proven_ts: now - 2000000},
  {cell_x: 30, cell_y: 30, cell_size: 300, status: 0},
  {cell_x: 5,  cell_y: 5,  cell_size: 300, status: 77},
  {cell_x: 40, cell_y: 40, cell_size: 300, status: 5},
  {cell_x: 50, cell_y: 50, cell_size: 300, status: 9},
];
const sel     = nav.navSelectEmptyCells(cells, {nowMs: now});
const capped  = nav.navSelectEmptyCells(cells, {nowMs: now, planCells: 3});
const forced  = nav.navSelectEmptyCells(
  [cells[1]],
  {nowMs: now, forceCells: [cells[0], cells[1]]});
const reversed = nav.navSelectEmptyCells(cells, {nowMs: now, rankOf: (s) => 10 - (s || 0)});
console.log(JSON.stringify({
  keys:         sel.map((s) => [s.cell.cell_x, s.cell.cell_y, s.tier, s.forced]),
  cappedKeys:   capped.map((s) => [s.cell.cell_x, s.cell.cell_y]),
  forcedKeys:   forced.map((s) => [s.cell.cell_x, s.cell.cell_y, s.tier, s.forced]),
  reversedKeys: reversed.map((s) => [s.cell.cell_x, s.cell.cell_y]),
}));
""" % now)
    # fresh green (10,10) skipped; open cells by rank asc (0: unk x5 before
    # red x30 on the cell_x tie-break, then cyan rank 2, yellow rank 3);
    # aging green (tier 1) last.
    assert out["keys"] == [[5, 5, 0, False], [30, 30, 0, False],
                           [40, 40, 0, False], [50, 50, 0, False],
                           [20, 20, 1, False]]
    assert out["cappedKeys"] == [[5, 5], [30, 30], [40, 40]]  # FR-3 cap
    # forced cells join regardless of tier and DEDUPE against the pool
    assert out["forcedKeys"] == [[10, 10, 0, True], [20, 20, 0, True]]
    # the live-ladder rankOf override re-orders within tier 0
    # (10-status: unk -67, yellow 1, cyan 5, red 10)
    assert out["reversedKeys"] == [[5, 5], [50, 50], [40, 40], [30, 30], [20, 20]]


# ── 6 · nearest-neighbour ordering (FR-4/FR-5, no OSRM) ────────────────────

@pytest.mark.skipif(NODE is None, reason="node not available")
def test_nav_order_waypoints_nearest_neighbour():
    out = _nav("""
const A = {tag: "A", lat: 43.01,  lon: -78.00};   // ~1112 m north of anchor
const B = {tag: "B", lat: 43.00,  lon: -77.99};   // ~813 m east of anchor
const C = {tag: "C", lat: 43.005, lon: -78.005};  // ~689 m diagonal
const anchor = {lat: 43, lon: -78};
const input = [A, B, C];
const before = JSON.stringify(input);
const ordered = nav.navOrderWaypoints(input, anchor);
const noAnchor = nav.navOrderWaypoints([A, B, C], null);
const P = {tag: "P", lat: 43.01, lon: -78};
const Q = {tag: "Q", lat: 42.99, lon: -78};       // exactly equidistant (meridian)
const tied = nav.navOrderWaypoints([P, Q], {lat: 43, lon: -78});
console.log(JSON.stringify({
  order:     ordered.map((s) => s.tag),
  unmutated: JSON.stringify(input) === before,
  noAnchor:  noAnchor.map((s) => s.tag),
  tied:      tied.map((s) => s.tag),
  empty:     nav.navOrderWaypoints([], anchor),
  single:    nav.navOrderWaypoints([B], anchor).map((s) => s.tag),
}));
""")
    # hand-computed: anchor->C 689 m < B 813 m < A 1112 m; then C->A 689 m
    # < C->B 1340 m  =>  [C, A, B]; cross-checked by the in-test NN sim.
    assert out["order"] == ["C", "A", "B"]
    assert out["order"] == _nn_order(
        [{"tag": "A", "lat": 43.01, "lon": -78.00},
         {"tag": "B", "lat": 43.00, "lon": -77.99},
         {"tag": "C", "lat": 43.005, "lon": -78.005}],
        {"lat": 43, "lon": -78})
    assert out["unmutated"] is True     # the input array is never mutated
    assert out["noAnchor"] == ["A", "C", "B"]   # null anchor starts at stops[0]
    assert out["tied"] == ["P", "Q"]             # exact tie keeps the earlier index
    assert out["empty"] == []
    assert out["single"] == ["B"]


# ── 7 · hop chunking + the FR-11 mobile cap ────────────────────────────────

@pytest.mark.skipif(NODE is None, reason="node not available")
def test_nav_chunk_hops_and_mobile_cap():
    out = _nav("""
const stops = [1, 2, 3, 4, 5, 6, 7];
console.log(JSON.stringify({
  def:    nav.navChunkHops(stops).map((h) => h.length),
  two:    nav.navChunkHops(stops, 2).map((h) => h.length),
  over:   nav.navChunkHops(stops, 99).map((h) => h.length),
  zero:   nav.navChunkHops(stops, 0).map((h) => h.length),
  nan:    nav.navChunkHops(stops, NaN).map((h) => h.length),
  one:    nav.navChunkHops(stops, 1).map((h) => h.length),
  empty:  nav.navChunkHops([]),
  nullIn: nav.navChunkHops(null),
  order:  nav.navChunkHops(stops, 3).flat(),
}));
""")
    assert out["def"] == [3, 3, 1]        # default 3 (FR-5/FR-11)
    assert out["two"] == [2, 2, 2, 1]
    assert out["over"] == [3, 3, 1]       # FR-11: perHop clamped to the mobile cap
    assert out["zero"] == [3, 3, 1]       # 0/NaN fall back to the default
    assert out["nan"] == [3, 3, 1]
    assert out["one"] == [1] * 7
    assert out["empty"] == []
    assert out["nullIn"] == []
    assert out["order"] == [1, 2, 3, 4, 5, 6, 7]  # consecutive, order kept


# ── 8 · Google Maps deep links (FR-9, exact strings) ───────────────────────

@pytest.mark.skipif(NODE is None, reason="node not available")
def test_nav_google_dir_url_exact_strings():
    out = _nav("""
const s3 = [{lat: 43.01, lon: -78.01}, {lat: 43.02, lon: -78.015},
            {lat: 43.03, lon: -78.02}];
const withOrigin = nav.navGoogleDirUrl({origin: {lat: 43, lon: -78}, stops: s3});
const noOrigin = nav.navGoogleDirUrl({stops: [{lat: 43.01, lon: -78.01}]});
const five = nav.navGoogleDirUrl({stops: [
  {lat: 43.01, lon: -78.01}, {lat: 43.02, lon: -78.02},
  {lat: 43.03, lon: -78.03}, {lat: 43.04, lon: -78.04},
  {lat: 43.05, lon: -78.05}]});
const longFloat = nav.navGoogleDirUrl({stops: [{lat: 43.0123456789, lon: -78.01}]});
console.log(JSON.stringify({
  withOrigin, noOrigin, five, longFloat,
  empty: nav.navGoogleDirUrl({stops: []}),
  nullStops: nav.navGoogleDirUrl({}),
  len: withOrigin.length,
}));
""")
    assert out["withOrigin"] == (
        "https://www.google.com/maps/dir/?api=1&origin=43%2C-78"
        "&destination=43.03%2C-78.02&travelmode=driving"
        "&waypoints=43.01%2C-78.01%7C43.02%2C-78.015&dir_action=navigate")
    # single stop: destination only, NO waypoints param; origin omitted ->
    # the app starts "from here" (device GPS, spec section 3.1)
    assert out["noOrigin"] == (
        "https://www.google.com/maps/dir/?api=1"
        "&destination=43.01%2C-78.01&travelmode=driving&dir_action=navigate")
    assert "origin=" not in out["noOrigin"]
    # FR-11: 5 stops -> destination is the 5th, waypoints are the FIRST 3 of
    # the middle 4 (the 4th is dropped so the app never rejects the URL)
    assert out["five"] == (
        "https://www.google.com/maps/dir/?api=1"
        "&destination=43.05%2C-78.05&travelmode=driving"
        "&waypoints=43.01%2C-78.01%7C43.02%2C-78.02%7C43.03%2C-78.03"
        "&dir_action=navigate")
    assert out["five"].count("%7C") == 2
    # 6-decimal formatting (~0.1 m): short, deterministic URLs
    assert out["longFloat"] == (
        "https://www.google.com/maps/dir/?api=1"
        "&destination=43.012346%2C-78.01&travelmode=driving&dir_action=navigate")
    assert out["empty"] is None
    assert out["nullStops"] is None
    assert out["len"] < 2048  # Google's URL length cap


# ── 9 · Apple Maps deep link (FR-9 + spec G3, exact string) ────────────────

@pytest.mark.skipif(NODE is None, reason="node not available")
def test_nav_apple_dir_url_exact_string():
    out = _nav("""
console.log(JSON.stringify({
  one:   nav.navAppleDirUrl({lat: 43.01, lon: -78.01}),
  round: nav.navAppleDirUrl({lat: 43.0123456789, lon: -78.01}),
  bad:   nav.navAppleDirUrl(null),
  noLon: nav.navAppleDirUrl({lat: 43.01}),
}));
""")
    # <lat>,<lon> order per spec section 3.1 AND Apple's own documented
    # examples (developer.apple.com Map Links); the spec's FR-9 "<lon>,<lat>"
    # line contradicts both — deviation recorded in GATES.route-suggestion.md.
    assert out["one"] == "https://maps.apple.com/?daddr=43.01,-78.01&dirflg=d"
    assert out["round"] == "https://maps.apple.com/?daddr=43.012346,-78.01&dirflg=d"
    assert out["bad"] is None
    assert out["noLon"] is None
    # spec G3: a SINGLE destination and never an invalid waypoint param
    assert "waypoint" not in out["one"].lower()
    # literal commas: Maps needs them as coordinate separators
    assert "%2C" not in out["one"]


# ── 10 · OSRM builder: best-effort only, never wired ────────────────────────

@pytest.mark.skipif(NODE is None, reason="node not available")
def test_nav_osrm_trip_url_best_effort_only():
    out = _nav("""
console.log(JSON.stringify({
  two:    nav.navOsrTripUrl([{lat: 43.01, lon: -78.01},
                             {lat: 43.02, lon: -78.015}]),
  custom: nav.navOsrTripUrl([{lat: 43.01, lon: -78.01},
                             {lat: 43.02, lon: -78.02}],
                            "https://osrm.example.org/"),
  one:    nav.navOsrTripUrl([{lat: 43.01, lon: -78.01}]),
}));
""")
    # OSRM coordinate order is LON,LAT (GeoJSON convention), semicolon list
    assert out["two"] == ("https://router.project-osrm.org/trip/v1/driving/"
                          "-78.01,43.01;-78.015,43.02")
    assert out["custom"] == ("https://osrm.example.org/trip/v1/driving/"
                             "-78.01,43.01;-78.02,43.02")
    assert out["one"] is None
    # BEST-EFFORT ONLY: OSRM is not installed on this box and must not
    # become a dependency — the shipped client never CALLS the builder and
    # never touches a routing server (FR-12). Pinned by identifier, not by
    # prose: app.js comments legitimately DOCUMENT the no-OSRM decision.
    assert "navOsrTripUrl" not in APP_JS
    assert "/trip/v1/" not in APP_JS
    assert "/api/nav" not in APP_JS


# ── 11 · gap-ahead corridor (FR-7) ──────────────────────────────────────────

@pytest.mark.skipif(NODE is None, reason="node not available")
def test_nav_lookahead_corridor_pins():
    now = 1_000_000_000_000
    cells = [
        _cell_at(43 + 200 / DEG_M, -78, 1),
        _cell_at(43 + 400 / DEG_M, -78, 2),
        _cell_at(43 + 600 / DEG_M, -78, 3),
        _cell_at(43 + 800 / DEG_M, -78, 4),
        _cell_at(43 + 1000 / DEG_M, -78, 5),
        _cell_at(43 - 1000 / DEG_M, -78, 6),                        # behind
        _cell_at(43, -78 + 1000 / M_LON, 7),                        # east
        _cell_at(43 + 2000 / DEG_M, -78, 8),                        # beyond
        _cell_at(43 + 300 / DEG_M, -78, 9,
                 status=1, last_proven_ts=now - 60000),             # fresh green
        _cell_at(43 + 850 / DEG_M, -78 + 500 / M_LON, 10),          # ~30 deg NE
        _cell_at(43 + 500 / DEG_M, -78 + 850 / M_LON, 11),          # ~60 deg NE
    ]
    out = _nav("""
const now = %d;
const cells = %s;
const anchor = {lat: 43, lon: -78};
const north = nav.navLookaheadCells(cells, {nowMs: now, anchor, headingDeg: 0});
const allN  = nav.navLookaheadCells(cells, {nowMs: now, anchor, headingDeg: 0,
                                            maxCells: 99});
const east  = nav.navLookaheadCells(cells, {nowMs: now, anchor, headingDeg: 90});
const noAnchor = nav.navLookaheadCells(cells, {nowMs: now, headingDeg: 0});
console.log(JSON.stringify({
  northX:    north.map((c) => c.cell.cell_x),
  northAlong: north.map((c) => Math.round(c.alongM)),
  allX:      allN.map((c) => c.cell.cell_x),
  eastX:     east.map((c) => c.cell.cell_x),
  noAnchor,
}));
""" % (now, json.dumps(cells)))
    # heading 0 (north), 1500 m corridor, +/-45 deg cone, cap 3: the three
    # nearest meridian cells, nearest-first along the corridor.
    assert out["northX"] == [1, 2, 3]
    assert out["northAlong"] == [200, 400, 600]
    # uncapped: the ~30 deg NE cell (x10) is in; behind (6), east (7),
    # beyond-corridor (8), fresh green (9) and the ~60 deg NE cell (11) are out.
    assert set(out["allX"]) == {1, 2, 3, 4, 5, 10}
    assert out["allX"] == [1, 2, 3, 4, 10, 5]  # sorted by along-track metres
    # heading 90 (east): the due-east cell (x7) AND the ~60 deg NE cell
    # (x11, 30.5 deg off the heading — inside the cone) are in, sorted
    # along-track (850 m before 1000 m); everything north is out
    assert out["eastX"] == [11, 7]
    # no anchor -> no corridor
    assert out["noAnchor"] == []


# ── 12 · plan assembly + graceful edge messages (FR-1..FR-7) ───────────────

@pytest.mark.skipif(NODE is None, reason="node not available")
def test_nav_build_plan_and_edge_messages():
    now = 1_000_000_000_000
    five = [_cell_at(43 + i * 0.002, -78, i) for i in range(1, 6)]
    single = _cell_at(43.001, -78.001, 99)
    fresh = _cell_at(43.002, -78.002, 77, status=1, last_proven_ts=now - 60000)
    out = _nav("""
const now = %d;
const cells = %s;
const anchor = {lat: 43, lon: -78};
const plan = nav.navBuildPlan(cells, {nowMs: now, anchor, headingDeg: 0});
const noGrid = nav.navBuildPlan([], {nowMs: now});
const allGreen = nav.navBuildPlan([
  {cell_x: 1, cell_y: 1, cell_size: 300, status: 1, last_proven_ts: now - 60000},
  {cell_x: 2, cell_y: 2, cell_size: 300, status: 8, last_proven_ts: now - 60000},
], {nowMs: now});
const single = nav.navBuildPlan([%s], {nowMs: now, anchor});
const forcedPlan = nav.navBuildPlan(%s, {nowMs: now, forceCells: [%s]});
console.log(JSON.stringify({
  planOk: plan.ok, planReason: plan.reason,
  empties: plan.empties.length,
  hopSizes: plan.hops.map((h) => h.length),
  g0: plan.links[0].google, a0: plan.links[0].apple,
  g1: plan.links[1].google, a1: plan.links[1].apple,
  info: nav.navPlanInfoText(plan),
  laX: plan.lookahead.map((c) => c.cell.cell_x),
  noGrid: [noGrid.ok, noGrid.reason, noGrid.message],
  allGreen: [allGreen.ok, allGreen.reason, allGreen.message],
  singleOk: single.ok, singleHops: single.hops.map((h) => h.length),
  singleG: single.links[0].google, singleA: single.links[0].apple,
  forcedOk: forcedPlan.ok, forcedN: forcedPlan.empties.length,
  forcedFlag: forcedPlan.empties.some((e) => e.forced),
  infoNull: nav.navPlanInfoText(null),
  infoBad: nav.navPlanInfoText(noGrid),
}));
""" % (now, json.dumps(five), json.dumps(single),
       json.dumps([fresh]), json.dumps(fresh)))
    # the happy path: 5 open cells -> 2 hops of 3+2, every hop carrying both
    # deep links; origin omitted (device GPS "from here")
    assert out["planOk"] is True and out["planReason"] is None
    assert out["empties"] == 5 and out["hopSizes"] == [3, 2]
    assert out["g0"] == (
        "https://www.google.com/maps/dir/?api=1&destination=43.006%2C-78"
        "&travelmode=driving&waypoints=43.002%2C-78%7C43.004%2C-78"
        "&dir_action=navigate")
    assert out["a0"] == "https://maps.apple.com/?daddr=43.002,-78&dirflg=d"
    assert out["g1"] == (
        "https://www.google.com/maps/dir/?api=1&destination=43.01%2C-78"
        "&travelmode=driving&waypoints=43.008%2C-78&dir_action=navigate")
    assert out["a1"] == "https://maps.apple.com/?daddr=43.008,-78&dirflg=d"
    assert out["info"].startswith("5 empty cells · 2 hops")
    assert "3 gaps ahead" in out["info"]
    assert out["laX"] == [1, 2, 3]           # FR-7 chips (capped at 3)
    # graceful edges: no grid / everything covered (the "no empties near
    # the user" message) / a single empty cell / a forced fresh-green stop
    assert out["noGrid"][0] is False and out["noGrid"][1] == "no-grid"
    assert "No coverage cells" in out["noGrid"][2]
    assert out["allGreen"][0] is False and out["allGreen"][1] == "all-covered"
    assert "already covered" in out["allGreen"][2]
    assert "Keep driving" in out["allGreen"][2]
    assert out["singleOk"] is True and out["singleHops"] == [1]
    assert out["singleG"] == (
        "https://www.google.com/maps/dir/?api=1"
        "&destination=43.001%2C-78.001&travelmode=driving&dir_action=navigate")
    assert "waypoints=" not in out["singleG"]
    assert out["singleA"] == "https://maps.apple.com/?daddr=43.001,-78.001&dirflg=d"
    assert out["forcedOk"] is True and out["forcedN"] == 1
    assert out["forcedFlag"] is True          # a fresh green CAN be forced in
    assert out["infoNull"] == "Coverage route unavailable."
    assert out["infoBad"] == out["noGrid"][2]


# ── 13 · wiring: app.js ─────────────────────────────────────────────────────

def test_nav_wiring_app_js():
    # toggle + persistence + element hooks (house gaps/projection pattern)
    assert 'localStorage.getItem("wardriving-nav")' in APP_JS
    assert 'localStorage.setItem("wardriving-nav"' in APP_JS
    for el in ("navBtn", "navInfo", "navStops"):
        assert f'getElementById("{el}")' in APP_JS
    # layers: dashed orange route + stop dots, UNDER the session dots
    assert 'addSource("nav-route"' in APP_JS
    assert 'id: "nav-route-line"' in APP_JS and 'id: "nav-route-stop"' in APP_JS
    line_seg = APP_JS.split('id: "nav-route-line"', 1)[1][:700]
    assert "#f97316" in line_seg and "line-dasharray" in line_seg
    stop_seg = APP_JS.split('id: "nav-route-stop"', 1)[1][:700]
    assert '}, "client-positions-fill");' in stop_seg
    # visibility honoured AT LAYER CREATION (house pattern)
    vis_seg = APP_JS.split('if (map.getLayer("nav-route-line"))', 1)[1][:300]
    assert 'navOn ? "visible" : "none"' in vis_seg
    # lazy removable import inside try/catch (delete nav.js -> the rest of
    # the client is unaffected; the toggle reports the module missing)
    assert 'import("./nav.js")' in APP_JS
    rn = _extract_fn(APP_JS, "refreshNav")
    assert "navBuildPlan" in rn and "catch" in rn
    # refresh hooks: style.load + a guarded first-grid-fill re-plan
    style_seg = APP_JS.split('map.on("style.load"', 1)[1][:700]
    assert "refreshNav();" in style_seg
    assert "_navPlanned" in APP_JS and "refreshNav(); }" in APP_JS
    # CLIENT-SIDE routing only (FR-12): no nav endpoint and no OSRM
    # dependency — pinned by identifier (navOsrTripUrl / /trip/v1/), not by
    # prose: app.js comments legitimately document the no-OSRM decision
    assert "/api/nav" not in APP_JS
    assert "navOsrTripUrl" not in APP_JS
    assert "/trip/v1/" not in APP_JS
    # FR-10: the copy affordance is never a dead button (clipboard +
    # visible-text fallback); FR-7 chip actions present
    assert "navigator.clipboard" in APP_JS
    assert "Copy blocked by the browser" in APP_JS
    assert "data-navadd" in APP_JS and "data-navcopy" in APP_JS
    assert "Add as stop" in APP_JS
    # the live ladder feeds the planner (green set, ranks, aging window)
    assert "greenSet: GREEN_SET" in APP_JS and "rankOf: cellRank" in APP_JS
    assert "agingWindowMs: smartCfg.agingWindowMs" in APP_JS


# ── 14 · wiring: index.html ─────────────────────────────────────────────────

def test_nav_wiring_index_html():
    assert 'id="navBtn"' in HTML
    assert 'id="navInfo"' in HTML
    assert 'id="navStops"' in HTML
    assert ">Coverage route<" in HTML
    btn_line = [ln for ln in HTML.splitlines() if 'id="navBtn"' in ln][0]
    assert "Maps" in btn_line  # hand-off copy lives in the button title
    # legend: the 12 .sw status rows are PINNED (tests/test_legend_rainbow.py
    # pins them); the nav entry lives in the tileinfo tail like every other
    # overlay entry (dead-zone gap, predicted reach, ...)
    legend = HTML.split('<div class="legend">', 1)[1]
    before, after = legend.split("tileinfo", 1)
    assert len(re.findall(r'class="sw"', before)) == 12
    assert "#f97316" in after and "coverage route" in after.lower()


# ── 15 · wiring: sw.js removable posture + version bump ─────────────────────

def test_nav_sw_not_precached_and_version_bumped():
    sw = (CLIENT / "sw.js").read_text(encoding="utf-8")
    # Removable posture: nav.js must NOT be in the precache ASSETS list —
    # one missing entry would make install()'s addAll() reject and wedge
    # the whole service worker. It is fetched lazily (network-first cache
    # on first use) via the /client/<path> catch-all route.
    assert "nav.js" not in sw
    m = re.search(r'CLIENT_VERSION\s*=\s*"(\d+)"', VERSION_JS)
    assert m and int(m.group(1)) >= 182  # service-worker cache key bumped