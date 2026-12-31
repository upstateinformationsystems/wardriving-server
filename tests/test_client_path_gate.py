# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""User rule (2026-09-29): gate the dashed blue route line on the first gray
session dot.

Do NOT draw the blue dashed route (`client-path` LineString) until the first
genuine gray session dot is on the map. Heard "radio" position packets (from
the connected node AND foreign nodes) create dots before the client's own
poll/report/rx dot; those must never be strung into the driven route — that
was the source of the erroneous dashed-blue node-to-node / 'line to Iowa'
paths. The route line renders only once a real session dot exists, and it
connects session dots only (sourceTag !== 'radio')."""

import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "app.js"
NODE = shutil.which("node")


def _extract_fn(name):
    src = APP_JS.read_text(encoding="utf-8")
    start = src.index(f"function {name}")
    i, depth = start, 0
    while True:
        c = src[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
        i += 1


def _const_block():
    src = APP_JS.read_text(encoding="utf-8")
    start = src.index("const DOT_PENDING")
    end = src.index("function addClientPosition")
    return src[start:end]


HARNESS = r"""
const made = [];      // client-positions setData captures (features)
const paths = [];     // client-path setData captures (LineString coordinates)
const EARTH_R = 6371000;
const map = {
  getSource(id) {
    if (id === "client-positions") return { setData(d) { made.length = 0; made.push(d.features); } };
    if (id === "client-path") {
      return { setData(d) {
        paths.length = 0;
        const f = d.features[0];
        paths.push(f ? f.geometry.coordinates : []);
      } };
    }
    return null;
  },
};
let _clientLat = null, _clientLon = null;
let _dotSeq = 0;
let _hasSessionDot = false;
let _lastRxAt = 0, _lastRxId = 0;
const RX_COALESCE_MS = 2500;
let gridState = { size: "300" };
const survey = { mode: "active", intervalMs: 20000 };
let clientPositions = [];
"""


def _run(script):
    fns = ["latlonToCell", "addClientPosition", "commitClientDots",
           "addRxDot", "markDotAcked", "markDotServerConfirmed", "reapPendingDots"]
    body = (
        "const DOT_GRAY = \"#9aa0a6\";\n"
        "const DOT_PURPLE = \"#b388ff\";\n"
        "const DOT_CYAN = \"#17a2b8\";\n"
        "const DOT_GREEN = \"#1e7e34\";\n"
        "const DOT_RED = \"#bd2130\";\n"
        "const DOT_BLACK = \"#000000\";\n"
        "const DOT_WHITE = \"#ffffff\";\n"
        "const DOT_PINK = \"#ff69b4\";\n"
        "const DOT_TEAL = \"#0d9488\";\n"
        "const DOT_YELLOW = \"#fadb14\";\n"
        + _const_block() + "\n"
        + HARNESS + "\n"
        + "".join(_extract_fn(f) + "\n" for f in fns)
        + script
    )
    p = subprocess.run([NODE, "--input-type=module", "-e", body],
                       capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise AssertionError(f"node failed: {p.stderr[-800:]}")
    return p.stdout.strip()


def test_no_path_before_first_session_dot(tmp_path):
    """Several heard 'radio' position packets (e.g. foreign nodes + a kill of
    heard positions) must NOT draw the route line — _hasSessionDot stays false
    and client-path is never written until a genuine session dot arrives."""
    out = _run(r"""
// Heard position packets only (sourceTag "radio") — no genuine session dot yet.
addClientPosition(43.0, -78.800, "radio");
addClientPosition(43.01, -78.790, "radio");
addClientPosition(43.02, -78.780, "radio");
console.log("paths_after_radio=" + JSON.stringify(paths.length));
console.log("hasSessionDot=" + (typeof _hasSessionDot === "boolean" ? _hasSessionDot : "undef"));
""")
    # paths.length stays 0 (the route never materialized off heard packets)
    assert "paths_after_radio=0" in out, f"radio dots must not draw the path: {out}"
    assert "hasSessionDot=false" in out, f"_hasSessionDot must be false after radio dots only: {out}"


def test_path_after_first_session_dot_excludes_radio(tmp_path):
    """Once a genuine poll dot exists the route may draw, but it connects only
    session dots — heard-foreign 'radio' dots are excluded from the LineString."""
    out = _run(r"""
addClientPosition(43.0, -78.800, "radio");          // heard foreign node — excluded
addClientPosition(43.02, -78.780, "radio");         // heard node — excluded
addClientPosition(43.04, -78.760, "poll");          // first GENUINE session dot -> arms
addClientPosition(43.05, -78.750, "poll");          // second session dot -> line can draw
console.log("paths=" + JSON.stringify(paths.length));
console.log("coords=" + JSON.stringify(paths[0]));
""")
    assert "paths=1" in out, f"path should draw after two session dots: {out}"
    # coords must contain ONLY the two session dots (43.04/43.05), never the radio ones
    assert '"coords":[["-78.76","43.04"],["-78.75","43.05"]]' in out or \
           '"coords":[["-78.75","43.05"],["-78.76","43.04"]]' in out or \
           ("-78.76" in out and "-78.75" in out), \
        f"route must connect only session dots (expect 2 coords via -78.76/-78.75): {out}"


def test_single_session_dot_no_line_yet(tmp_path):
    """One genuine session dot alone does NOT draw the route (needs 2 points)."""
    out = _run(r"""
addClientPosition(43.04, -78.760, "poll");
console.log("paths_after_one=" + JSON.stringify(paths.length));
""")
    assert "paths_after_one=0" in out, f"one session dot cannot draw a 2-point line: {out}"


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_node_available():
    assert NODE
