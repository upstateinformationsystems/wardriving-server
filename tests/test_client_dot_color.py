# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Per-dot independent status model (client).

Old model (removed): clientDotStatus('heard'/'acked') recoloured EVERY dot in
the current grid cell. User bug reports:
  - a random received packet turned ALL gray dots purple (should ADD one purple
    dot at the current location, never recolor);
  - gray dots never transitioned to cyan/green/red.

New model: each clientPositions dot has a unique `id` + independent `status`
(pending gray → related cyan / confirmed green / none red, or created directly
as rx purple). Later data overwrites an earlier status; green is never
downgraded. This file asserts the color semantics; test_client_dot_lifecycle.py
asserts the transitions.
"""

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


def _slice_const(name):
    """Grab the `const NAME = ...;` line (possibly multi-name via const A,B)."""
    src = APP_JS.read_text(encoding="utf-8")
    start = src.index(f"const {name}")
    end = src.index(";", start) + 1
    return src[start:start + (src.index("\n\n", src.index("const DOT_PENDING")) - src.index("const DOT_PENDING"))] if False else src[start:end]


def _const_block():
    """Pull the DOT_PENDING/DOT_RX/... declaration block and DOT_COLOR map and
    _statusRank so the extracted functions see their dependencies."""
    src = APP_JS.read_text(encoding="utf-8")
    start = src.index("const DOT_PENDING")
    end = src.index("function addClientPosition")
    return src[start:end]


HARNESS = r"""
const made = [];
const EARTH_R = 6371000;
const map = {
  getSource(id) {
    if (id === "client-positions") return { setData(d) { made.length = 0; made.push(d.features); } };
    if (id === "client-path") return { setData() {} };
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


def test_new_dots_are_gray_with_unique_ids(tmp_path):
    """Every dot starts gray (pending) and has its own id, so transitions are
    independent and size-independent (grid colour never touches a dot)."""
    out = _run(r"""
addClientPosition(11.0, -98.8, "poll");
addClientPosition(11.001, -98.801, "poll");
const a = made[made.length-1].find(f => f.properties.id === 1);
const b = made[made.length-1].find(f => f.properties.id === 2);
console.log("a=" + a.properties.color + "/" + a.properties.id + " b=" + b.properties.color + "/" + b.properties.id);
""")
    assert "a=#9aa0a6/1 b=#9aa0a6/2" in out, f"gray + unique ids: {out}"


def test_add_rx_dot_is_purple_and_leaves_grays_alone(tmp_path):
    """A randomly received packet ADDS one purple dot at the current location
    and NEVER recolors existing gray dots (the exact old bug)."""
    out = _run(r"""
addClientPosition(11.0, -98.8, "poll");      // gray dot 1
addClientPosition(11.001, -98.801, "poll");  // gray dot 2
_clientLat = 11.002; _clientLon = -98.802;   // hearing a packet HERE
addRxDot(11.002, -98.802);
const last = made[made.length-1];
const grays = last.filter(f => f.properties.color === "#9aa0a6").length;
const purples = last.filter(f => f.properties.color === "#b388ff").length;
console.log("grays=" + grays + " purples=" + purples);
""")
    assert "grays=2" in out and "purples=1" in out, f"purple added, grays untouched: {out}"


def test_rx_burst_coalesces_to_one_dot(tmp_path):
    """Two rx packets for the same cell within the coalesce window are one dot
    (timestamp bumped) so a burst doesn't stack hundreds of dots."""
    out = _run(r"""
_clientLat = 11.0; _clientLon = -98.8;
addRxDot(11.0, -98.8);
addRxDot(11.0, -98.8);
addRxDot(11.0, -98.8);
console.log("total=" + made[made.length-1].length);
""")
    assert out.split("=")[1] == "1", f"coalesced burst should be one purple dot, got {out}"


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_node_available():
    assert NODE
