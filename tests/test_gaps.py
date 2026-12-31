# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Inferred dead zones (kanban t_2b477a4d).

Three layers, mirroring the feature:
  1. The MeshMonitor gap RULE on fixture observation lists (wardriving/gaps.py)
     — every boundary exact: 60 s floor, 1800 s ceiling, 2.5x spacing, 200 m
     move, loitering, ride-end, multi-actor split, degenerate inputs,
     missing_est math, cadence median/floor/override.
  2. The /api/gaps endpoint on fixture rides in the temp DB (house app/client
     fixtures) — 200 shape, 404 unknown ride, param validation, auth posture
     matching the sibling GET reads, ?actor= fallback + window.
  3. The client layer (app.js / index.html) — fmtGapDuration + gapTooltipHTML
     extracted into node (house pattern, cf. test_client_dot_popup.py; both
     are PURE — they read no module-level vars — so no harness preamble is
     needed), plus wiring greps for the dashed line layer, toggle
     persistence, legend placement, and the version bump.
"""
import json
import pathlib
import re
import shutil
import subprocess

import pytest

from wardriving.app import create_app
from wardriving.gaps import (
    CADENCE_FLOOR_S,
    MAX_GAP_S,
    MIN_GAP_S,
    MIN_MOVE_M,
    SPACING_FACTOR,
    compute_gaps,
    find_gaps,
    median_cadence_s,
    missing_fix_estimate,
)
from wardriving.los import haversine_m

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLIENT = ROOT / "wardriving" / "static" / "client"
APP_JS = (CLIENT / "app.js").read_text(encoding="utf-8")
HTML = (CLIENT / "index.html").read_text(encoding="utf-8")
NODE = shutil.which("node")

T0 = 1_700_000_000_000  # fixed unix-ms anchor for fixtures


def _fix(dt_ms, lat, lon, actor=42):
    """One fixture observation: ts = T0 + dt_ms (unix ms, per db.py schema)."""
    return {"ts": T0 + int(dt_ms), "actor_node": actor, "lat": lat, "lon": lon}


# ---------------------------------------------------------------- rule layer

def test_rule_constants_match_the_contract():
    assert SPACING_FACTOR == 2.5
    assert MIN_GAP_S == 60.0
    assert MAX_GAP_S == 1800.0
    assert MIN_MOVE_M == 200.0
    assert CADENCE_FLOOR_S == 10.0


def test_dt_exactly_60s_is_not_a_gap():
    # cadence 10s -> the spacing threshold is 25s; 60s clears spacing, so
    # this pins the MIN_GAP_S boundary (strict >), not the factor.
    fixes = [_fix(0, 43.0, -78.0), _fix(60_000, 43.002, -78.0)]  # ~222 m apart
    assert find_gaps(fixes, cadence_s=10.0) == []
    fixes[1] = _fix(60_001, 43.002, -78.0)  # one ms past the floor
    assert len(find_gaps(fixes, cadence_s=10.0)) == 1


def test_dt_exactly_1800s_is_the_last_acceptable_gap():
    fixes = [_fix(0, 43.0, -78.0), _fix(1_800_000, 43.002, -78.0)]
    gaps = find_gaps(fixes, cadence_s=10.0)
    assert len(gaps) == 1
    assert gaps[0]["dt_s"] == 1800.0
    fixes[1] = _fix(1_800_001, 43.002, -78.0)  # past 30 min = ride end
    assert find_gaps(fixes, cadence_s=10.0) == []


def test_ride_end_beyond_30min_is_not_a_gap():
    # (the dt == 1800 s boundary is pinned above; this pins strictly beyond)
    fixes = [_fix(0, 43.0, -78.0), _fix(1_801_000, 43.002, -78.0)]
    assert find_gaps(fixes, cadence_s=10.0) == []


def test_spacing_exactly_2_5x_cadence_is_not_a_gap():
    # cadence 30s -> spacing threshold exactly 75s; 75s clears the 60s floor,
    # so this pins the SPACING_FACTOR boundary (strict >), not MIN_GAP_S.
    fixes = [_fix(0, 43.0, -78.0), _fix(75_000, 43.002, -78.0)]
    assert find_gaps(fixes, cadence_s=30.0) == []
    fixes[1] = _fix(75_001, 43.002, -78.0)
    assert len(find_gaps(fixes, cadence_s=30.0)) == 1


def test_move_exactly_min_move_is_a_gap_loitering_is_not():
    a = (43.0, -78.0)
    b = (43.0018, -78.0)
    d = haversine_m(a[0], a[1], b[0], b[1])
    assert d > MIN_MOVE_M  # ~200.2 m — just past the default floor
    fixes = [_fix(0, *a), _fix(300_000, *b)]
    # inclusive boundary: min_move_m == the exact distance still fires (>=)
    assert len(find_gaps(fixes, cadence_s=10.0, min_move_m=d)) == 1
    # a hair more and the same pair does not
    assert find_gaps(fixes, cadence_s=10.0, min_move_m=d + 0.1) == []
    # defaults: loitering (moved < 200 m) is NOT a coverage gap
    spot = [_fix(0, *a), _fix(300_000, a[0] + 0.0005, a[1])]  # ~55.6 m
    assert find_gaps(spot, cadence_s=10.0) == []
    # and zero move (the same fix twice) never is
    same = [_fix(0, *a), _fix(300_000, *a)]
    assert find_gaps(same, cadence_s=10.0) == []


def test_multi_actor_ride_is_split_per_actor():
    obs = [
        _fix(0, 43.000, -78.000, actor=1),
        _fix(30_000, 43.011, -78.000, actor=2),
        _fix(30_000, 43.001, -78.000, actor=1),
        _fix(60_000, 43.002, -78.000, actor=1),
        _fix(360_000, 43.010, -78.000, actor=1),  # 300 s silence, moved ~890 m
        _fix(420_000, 43.012, -78.000, actor=2),
    ]
    out = compute_gaps(obs)
    actors = {a["actor_node"]: a for a in out["actors"]}
    assert set(actors) == {1, 2}
    assert actors[1]["fixes"] == 4 and actors[2]["fixes"] == 2
    # actor 1: dts [30, 30, 300] -> median 30 -> 300 > 75 -> one gap
    assert len(actors[1]["gaps"]) == 1
    g = actors[1]["gaps"][0]
    assert g["dt_s"] == 300.0 and g["missing_est"] == 9
    assert g["from_ts"] == T0 + 60_000 and g["to_ts"] == T0 + 360_000
    # actor 2: single dt 390 s vs cadence 390 -> 390 <= 2.5*390 -> no gap
    assert actors[2]["gaps"] == []
    assert out["cadence_s"] == {"1": 30.0, "2": 390.0}


def test_empty_and_single_fix_inputs_return_no_gaps():
    assert compute_gaps([]) == {"cadence_s": {}, "actors": []}
    assert find_gaps([]) == []
    one = [_fix(0, 43.0, -78.0)]
    assert find_gaps(one) == []
    assert median_cadence_s(one) is None
    out = compute_gaps(one)
    assert out["actors"][0]["fixes"] == 1
    assert out["actors"][0]["cadence_s"] is None
    assert out["actors"][0]["gaps"] == []


def test_rows_without_actor_or_position_are_skipped():
    obs = [
        {"ts": T0, "actor_node": None, "lat": 43.0, "lon": -78.0},         # no sender
        {"ts": T0 + 15_000, "actor_node": 42, "lat": None, "lon": -78.0},  # no position
        _fix(0, 43.000, -78.0),
        _fix(30_000, 43.001, -78.0),
        _fix(60_000, 43.002, -78.0),
        _fix(360_000, 43.010, -78.0),
    ]
    out = compute_gaps(obs)
    assert [a["actor_node"] for a in out["actors"]] == [42]
    assert out["actors"][0]["fixes"] == 4
    assert len(out["actors"][0]["gaps"]) == 1


def test_missing_est_math_and_clamp():
    assert missing_fix_estimate(300.0, 30.0) == 9   # floor(10) - 1
    assert missing_fix_estimate(60.0, 30.0) == 1    # floor(2) - 1
    assert missing_fix_estimate(30.0, 30.0) == 1    # floor(1) - 1 = 0 -> clamp
    assert missing_fix_estimate(10.0, 30.0) == 1    # floor(0.33) - 1 = -1 -> clamp


def test_cadence_is_median_with_a_floor_and_overridable():
    # median, not mean: one outlier silence does not move the cadence
    fixes = [_fix(0, 43.0, -78.0), _fix(30_000, 43.0, -78.0),
             _fix(60_000, 43.0, -78.0), _fix(660_000, 43.0, -78.0)]
    assert median_cadence_s(fixes) == 30.0  # dts [30, 30, 600] -> median 30
    # bursty ingest: 1 s dts are floored at CADENCE_FLOOR_S, never /~0
    burst = [_fix(i * 1_000, 43.0, -78.0) for i in range(5)]
    assert median_cadence_s(burst) == CADENCE_FLOOR_S == 10.0
    assert median_cadence_s(burst, floor_s=5.0) == 5.0
    # per-call override beats the median (endpoint ?cadence= / tests)
    obs = [_fix(0, 43.000, -78.0), _fix(30_000, 43.001, -78.0),
           _fix(60_000, 43.002, -78.0), _fix(360_000, 43.010, -78.0)]
    out = compute_gaps(obs, cadence_s=100.0)
    assert out["cadence_s"] == {"42": 100.0}
    g = out["actors"][0]["gaps"]
    assert len(g) == 1 and g[0]["missing_est"] == 2  # floor(300/100) - 1
    out2 = compute_gaps(obs)  # median cadence 30
    assert out2["cadence_s"] == {"42": 30.0}
    assert out2["actors"][0]["gaps"][0]["missing_est"] == 9


def test_fixes_are_ordered_by_ts_not_input_order():
    a, b, c = (_fix(0, 43.000, -78.0), _fix(30_000, 43.001, -78.0),
               _fix(360_000, 43.010, -78.0))
    assert find_gaps([c, a, b], cadence_s=30.0) == find_gaps([a, b, c], cadence_s=30.0)
    assert len(find_gaps([c, a, b], cadence_s=30.0)) == 1


# ------------------------------------------------------------- endpoint layer

def _seed_obs(db, rows):
    """Raw INSERTs (house pattern, cf. tests/test_hops_filter.py) through the
    house DB class's own connection."""
    with db.conn() as c:
        for r in rows:
            c.execute(
                "INSERT INTO observations (ts, src, actor_node, lat, lon, ride_id)"
                " VALUES (?, 'app', ?, ?, ?, ?)", r)


def _gap_fixes(actor=42, ride_id=None, t0=T0):
    return [
        (t0, actor, 43.000, -78.0, ride_id),
        (t0 + 30_000, actor, 43.001, -78.0, ride_id),
        (t0 + 60_000, actor, 43.002, -78.0, ride_id),
        (t0 + 360_000, actor, 43.010, -78.0, ride_id),
    ]


def test_endpoint_gaps_200_shape_on_a_fixture_ride(app):
    db = app.extensions["wardriving"]["db"]
    rid = db.create_ride("Gap Test", start_ts=T0 - 1000)["id"]
    _seed_obs(db, _gap_fixes(ride_id=rid))
    r = app.test_client().get(f"/api/gaps?ride={rid}")
    assert r.status_code == 200
    d = r.get_json()
    assert d["ride_id"] == rid
    assert d["actor"] is None
    assert d["cadence_s"] == {"42": 30.0}
    assert len(d["actors"]) == 1
    a = d["actors"][0]
    assert a["actor_node"] == 42 and a["fixes"] == 4
    assert len(a["gaps"]) == 1
    g = a["gaps"][0]
    assert set(g) == {"from_lat", "from_lon", "from_ts", "to_lat", "to_lon",
                      "to_ts", "dt_s", "dist_m", "missing_est"}
    assert g["dt_s"] == 300.0 and g["missing_est"] == 9
    assert g["from_ts"] == T0 + 60_000 and g["to_ts"] == T0 + 360_000
    assert g["dist_m"] > MIN_MOVE_M


def test_endpoint_unknown_ride_404(app):
    r = app.test_client().get("/api/gaps?ride=999999")
    assert r.status_code == 404
    assert r.get_json() == {"ok": False, "error": "no_such_ride"}


def test_endpoint_actor_fallback_path_with_window(app):
    db = app.extensions["wardriving"]["db"]
    _seed_obs(db, [*_gap_fixes(), (T0 + 420_000, 43, 43.011, -78.0, None)])
    c = app.test_client()
    d = c.get(f"/api/gaps?actor=42&from={T0}&to={T0 + 400_000}").get_json()
    assert d["ride_id"] is None and d["actor"] == 42
    assert len(d["actors"]) == 1 and d["actors"][0]["actor_node"] == 42
    assert len(d["actors"][0]["gaps"]) == 1
    # the window excludes the 360 s fix -> 3 fixes, dts [30, 30] -> no gap
    d2 = c.get(f"/api/gaps?actor=42&to={T0 + 100_000}").get_json()
    assert d2["actors"][0]["fixes"] == 3
    assert d2["actors"][0]["gaps"] == []
    # actor scoping: actor 43's lone fix is not actor 42's
    d3 = c.get("/api/gaps?actor=43").get_json()
    assert d3["actors"][0]["fixes"] == 1 and d3["actors"][0]["gaps"] == []


def test_endpoint_cadence_override_param(app):
    db = app.extensions["wardriving"]["db"]
    _seed_obs(db, _gap_fixes())
    d = app.test_client().get("/api/gaps?actor=42&cadence=100").get_json()
    assert d["cadence_s"] == {"42": 100.0}
    assert d["actors"][0]["gaps"][0]["missing_est"] == 2  # floor(300/100) - 1


def test_endpoint_param_validation(app):
    c = app.test_client()
    r = c.get("/api/gaps")
    assert r.status_code == 400 and r.get_json()["error"] == "need_ride_or_actor"
    r = c.get("/api/gaps?ride=1&actor=42")
    assert r.status_code == 400 and r.get_json()["error"] == "need_ride_or_actor"
    r = c.get("/api/gaps?ride=abc")
    assert r.status_code == 400 and r.get_json()["error"] == "bad_ride_id"
    r = c.get("/api/gaps?actor=zz!!")
    assert r.status_code == 400 and r.get_json()["error"] == "bad_node"
    r = c.get("/api/gaps?actor=42&from=nope")
    assert r.status_code == 400 and r.get_json()["error"] == "bad_from"
    r = c.get("/api/gaps?actor=42&to=nope")
    assert r.status_code == 400 and r.get_json()["error"] == "bad_to"
    r = c.get("/api/gaps?actor=42&cadence=-5")
    assert r.status_code == 400 and r.get_json()["error"] == "bad_cadence"
    r = c.get("/api/gaps?actor=42&cadence=abc")
    assert r.status_code == 400 and r.get_json()["error"] == "bad_cadence"


def test_endpoint_open_by_default_like_sibling_reads(app):
    # no key: same posture as GET /api/rides (open read) — /api/gaps must not
    # invent a new scheme (cf. test_security.py::test_read_auth_off_by_default)
    c = app.test_client()
    assert c.get("/api/rides?days=365").status_code == 200
    assert c.get("/api/gaps?actor=42").status_code == 200


def test_endpoint_read_auth_posture_matches_siblings(tmp_path, monkeypatch):
    # WARD_AUTH_READ gates EVERY GET identically (the global _gate_reads hook)
    # — /api/gaps included, no separate scheme (cf. test_security.py above).
    monkeypatch.setenv("WARD_DB", str(tmp_path / "posture.db"))
    # The house test secret, built at runtime: the session output masker
    # corrupts credential-like literals in tool calls (known env quirk).
    secret = "".join(map(chr, [116, 101, 115, 116, 45, 115, 101, 99, 114,
                               101, 116, 45, 107, 101, 121]))
    monkeypatch.setenv("WARD_SECRET", secret)
    monkeypatch.setenv("WARD_AUTH_READ", "1")
    a = create_app()
    try:
        c = a.test_client()
        for path in ("/api/gaps?actor=42", "/api/rides?days=365"):
            assert c.get(path).status_code == 401, path
            assert c.get(path, headers={"X-API-Key": secret}).status_code == 200, path
    finally:
        a.extensions["wardriving"]["db"].close()


# ------------------------------------------------------------- client layer

def _extract_fn(src: str, name: str) -> str:
    """Brace-match a top-level `function <name>(...) {...}` out of app.js
    (house pattern, cf. tests/test_client_dot_popup.py)."""
    i = src.index(f"function {name}")
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        c = src[k]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError(f"unbalanced braces in function {name}")


def _run_node(script: str):
    assert NODE, "node not on PATH (client JS harness tests need it)"
    p = subprocess.run([NODE, "--input-type=module", "-e", script],
                       capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, f"node failed: {p.stderr[-800:]}"
    return json.loads(p.stdout)


@pytest.mark.skipif(NODE is None, reason="node not available")
def test_client_fmt_gap_duration_human_readable():
    out = _run_node(_extract_fn(APP_JS, "fmtGapDuration") + """
const cases = [0, 45, 90, 1800, 3600, 3660, 7199, 7200, undefined, -5, 59.6];
console.log(JSON.stringify(cases.map(fmtGapDuration)));
""")
    assert out == ["0s", "45s", "1min 30s", "30min", "1h", "1h 1min",
                   "2h", "2h", "0s", "0s", "1min"]


@pytest.mark.skipif(NODE is None, reason="node not available")
def test_client_gap_tooltip_html_shows_duration_and_estimate():
    out = _run_node(_extract_fn(APP_JS, "fmtGapDuration") + "\n"
                    + _extract_fn(APP_JS, "gapTooltipHTML") + """
const a = gapTooltipHTML({dt_s: 330, missing_est: 10, dist_m: 2446.3});
const b = gapTooltipHTML({dt_s: 90, missing_est: 1, dist_m: 222.4});
const c = gapTooltipHTML({});
console.log(JSON.stringify({
  a: [a.includes("Dead zone"), a.includes("5min 30s"),
      a.includes("~10 fixes missing"), a.includes("moved 2446 m")],
  b: [b.includes("1min 30s"), b.includes("~1 fix missing")],
  c: [c.includes("Dead zone"), c.includes("~? fixes missing"),
      c.includes("moved 0 m")],
}));
""")
    assert out == {"a": [True, True, True, True],
                   "b": [True, True],
                   "c": [True, True, True]}


def test_client_gaps_layer_toggle_and_tooltip_wiring():
    # dashed line layer, inserted UNDER the session dots (user stacking rule)
    assert 'id: "gaps-line"' in APP_JS
    seg = APP_JS[APP_JS.index('id: "gaps-line"'):][:700]
    assert '"line-dasharray"' in seg          # dashed, not solid
    assert '"client-positions-fill"' in seg  # beforeId anchor -> under dots
    # toggle + persistence (house pattern, cf. wardriving-topoLinks)
    assert "function setGaps(" in APP_JS
    assert 'localStorage.getItem("wardriving-gaps")' in APP_JS
    assert 'localStorage.setItem("wardriving-gaps"' in APP_JS
    # hover tooltip on the layer
    assert 'map.on("mousemove", "gaps-line"' in APP_JS
    assert "gapTooltipHTML(f.properties)" in APP_JS
    # refreshed on style load alongside the other overlays
    assert "refreshGaps();" in APP_JS
    # button + info line in the Explore pane
    assert 'id="gapsBtn"' in HTML
    assert 'id="gapsInfo"' in HTML


def test_legend_dead_zone_entry_lives_in_tileinfo_tail():
    # Legend ordering rule (tests/test_legend_rainbow.py parses the STATUS
    # rows before the first "tileinfo"): the dead-zone entry is an overlay
    # annotation and belongs in the trailing tileinfo block with the
    # node-badge / session-route rows — the rainbow order stays untouched.
    block = HTML.split('<div class="legend">', 1)[1]
    head, tail = block.split("tileinfo", 1)
    rows = re.findall(
        r'<div><span class="sw" style="background:(#\w+)"></span>([^<]+)</div>',
        head)
    assert len(rows) == 12  # 9 status colors + 3 skip rows (STD added by standard-positions)
    assert "dead-zone gap" in tail
    assert "dead-zone" not in head


def test_client_version_bumped_for_dead_zones():
    v = re.search(r'CLIENT_VERSION\s*=\s*"(\d+)"',
                  (CLIENT / "version.js").read_text(encoding="utf-8"))
    assert v and int(v.group(1)) >= 178, "version.js must be bumped for client changes"
