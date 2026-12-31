# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""The dashed blue session route must redraw on EVERY client dot — including a
Smart *skip* dot — or the line lags/vanishes while skipping (user 2026-10-06).

Regression: before this, the route was written only inside addClientPosition, so
with Smart on in a covered cell (only skip dots) the line never armed/advanced.
"""

import json
import pathlib
import subprocess

APP = pathlib.Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "app.js"
SRC = APP.read_text()


def _fn(name):
    i = SRC.index("function " + name + "(")
    j = SRC.index("{", i)
    depth = 0
    for k in range(j, len(SRC)):
        if SRC[k] == "{":
            depth += 1
        elif SRC[k] == "}":
            depth -= 1
            if depth == 0:
                return SRC[i : k + 1]
    raise AssertionError("unbalanced " + name)


FN = _fn("refreshSessionPath")

HARNESS = """
const map = { getSource: () => ({ setData: (d) => { globalThis.__cap = d; } }) };
const logs = [];
function clientLog(t, m) { logs.push(t + ":" + m); }
let clientPositions = [];
let _hasSessionDot = true;
"""


def _run(body):
    script = HARNESS + FN + "\n" + body
    p = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout.strip().splitlines()[-1])


def test_route_includes_session_and_skip_but_not_radio():
    out = _run(
        'clientPositions = [\n'
        '  {type:"Feature",geometry:{type:"Point",coordinates:[-79.16,42.54]},properties:{src:"poll"}},\n'
        '  {type:"Feature",geometry:{type:"Point",coordinates:[-79.15,42.53]},properties:{src:"radio"}},\n'
        '  {type:"Feature",geometry:{type:"Point",coordinates:[-79.14,42.52]},properties:{src:"skip"}},\n'
        '];\n'
        'refreshSessionPath("skip");\n'
        'console.log(JSON.stringify({coords:globalThis.__cap.features[0].geometry.coordinates,logs}));\n'
    )
    # "radio" (foreign position) excluded; poll + skip included, in order.
    assert out["coords"] == [[-79.16, 42.54], [-79.14, 42.52]]
    assert "route-extend:pts=2 via=skip" in out["logs"]


def test_route_does_not_arm_without_a_session_dot():
    out = _run(
        '_hasSessionDot = false;\n'
        'clientPositions = [\n'
        '  {type:"Feature",geometry:{type:"Point",coordinates:[-79.16,42.54]},properties:{src:"skip"}},\n'
        '  {type:"Feature",geometry:{type:"Point",coordinates:[-79.14,42.52]},properties:{src:"skip"}},\n'
        '];\n'
        'refreshSessionPath("skip");\n'
        'console.log(JSON.stringify({cap: globalThis.__cap === undefined}));\n'
    )
    assert out["cap"] is True  # nothing drawn until a session dot arms the route


def test_skip_and_position_paths_both_refresh_the_route():
    skip = _fn("addSkipDot") if "function addSkipDot(" in SRC else ""
    pos = _fn("addClientPosition")
    assert "refreshSessionPath(" in skip, "a skip dot must redraw the dashed route"
    assert "refreshSessionPath(" in pos, "a session dot must redraw the dashed route"
    assert "_hasSessionDot = true" in skip, "a skip dot must arm the route"
