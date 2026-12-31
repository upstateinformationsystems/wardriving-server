# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Cyan dot -> cyan cell parity (client, ack flag reporting position).

The user model is *dots are truth*: a cyan (acked) poll dot must paint ITS OWN
cell cyan. Bug (user 2026-11-01, 10.84788,-98.69685): onAck ran
postClientFlag("acked") which reported the LIVE position — the car had already
driven into the next cell north when the ack landed, so the acked fact landed
one cell away and the cyan dot's cell stayed blank forever.

Fix: reportAckedFact files the acked flag at the acked dot's send position
AND at the ack-receipt position, with a CELL-AWARE throttle (the 10 s window
only suppresses repeats of the SAME cell; a new cell always POSTs).
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "app.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def _extract_fn(name):
    src = APP_JS.read_text(encoding="utf-8")
    start = src.index(f"function {name}")
    if src[max(0, start - 6):start] == "async ":
        start -= 6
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


def _extract_const_arrow(name):
    src = APP_JS.read_text(encoding="utf-8")
    start = src.index(f"const {name} =")
    i, depth = src.index("{", start), 0
    while True:
        c = src[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                assert src[i + 1] == ";"
                return src[start:i + 2]
        i += 1


def _const_block():
    src = APP_JS.read_text(encoding="utf-8")
    start = src.index("const DOT_PENDING")
    end = src.index("function addClientPosition")
    return src[start:end]


HARNESS = r"""
const made = [];
const posts = [];
const EARTH_R = 6371000;
const GPS_MAX_ACCURACY_M = 500;
const GPS_LOCK_FIXES = 2;
let _gpsLocked = true;
const fetch = (url, opt) => {
  posts.push(JSON.parse(opt.body));
  return Promise.resolve({ ok: true, json: async () => ({}) });
};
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
let _lastAckAt = 0, _lastAckId = 0;
const ACK_COALESCE_MS = 2500;
const RX_COALESCE_MS = 2500;
let gridState = { size: 300 };
let clientPositions = [];
const reportAppId = () => "test-app";
const radioClient = { myNodeNum: 1000000000, isConnected: true };
const apiUrl = (p) => "/api" + p;
const apiHeaders = () => ({ "Content-Type": "application/json" });
const refreshGrid = () => {};
let _lastSurveyPacketId = null;
"""


def _run(script):
    src = APP_JS.read_text(encoding="utf-8")
    # the acked-flag block lives inside the connect flow: capture from the
    # throttle state declaration, then the postClientFlag arrow, then the
    # reportAckedFact wiring — everything up to onHeard.
    blk_start = src.index("const ackedPostAt")
    blk_end = src.index("radioClient.onHeard=(")
    arrow = _extract_const_arrow("postClientFlag")
    prefix = src[blk_start:src.index("const postClientFlag =")]
    suffix = src[src.index(arrow) + len(arrow):blk_end]
    fns = ["latlonToCell", "addClientPosition", "commitClientDots",
           "addRxDot", "markDotAcked", "addAckDot"]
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
        + prefix + "\n" + arrow + "\n" + suffix + "\n"
        + script
    )
    p = subprocess.run([NODE, "--input-type=module", "-e", body],
                      capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise AssertionError(f"node failed: {p.stderr[-1500:]}")
    return p.stdout.strip()


def test_acked_flag_lands_at_the_dot_cell_not_just_the_live_cell():
    """Repro of 10.84788,-98.69685: poll in cell A, ack arrives after driving
    into cell B. The acked POST must carry cell A's coords (the cyan dot's
    own cell), plus a second acked POST at the receipt cell B."""
    out = _run(r"""
    // cell A: the field's exact spot; cell B: one 300 m cell north.
    const A = [10.84788, -98.69685], B = [10.85187, -98.69687];
    const [ax, ay] = latlonToCell(A[0], A[1], gridState.size, 11);
    const [bx, by] = latlonToCell(B[0], B[1], gridState.size, 11);
    // distinct cells or the repro is invalid
    if (ax === bx && ay === by) { console.log("SAMECELL-INVALID"); }
    // 1) poll dot sent at A (what _surveyPing does after send resolves)
    _clientLat = A[0]; _clientLon = A[1];
    const dot = addClientPosition(A[0], A[1], "poll");
    dot.properties.ackId = 0xBEEF;
    _lastSurveyPacketId = 0xBEEF;
    // 2) car drives into cell B...
    _clientLat = B[0]; _clientLon = B[1];
    // 3) ...and the ack lands
    radioClient.onAck({ positive: true, requestId: 0xBEEF });
    await new Promise((r) => setTimeout(r, 10));
    const acked = posts.filter((p) => p.client_acked === 1);
    console.log("posts=" + acked.length);
    console.log("dotstatus=" + dot.properties.status + " color=" + dot.properties.color);
    const at = (p, ll) => Math.abs(p.lat - ll[0]) < 1e-9 && Math.abs(p.lon - ll[1]) < 1e-9;
    console.log("hasA=" + acked.some((p) => at(p, A)));
    console.log("hasB=" + acked.some((p) => at(p, B)));
    // the server keys cells from the POST coords — first acked POST is cell A
    const [fx, fy] = latlonToCell(acked[0].lat, acked[0].lon, gridState.size, 11);
    console.log("firstCellIsA=" + (fx === ax && fy === ay));
    """)
    assert "SAMECELL-INVALID" not in out
    assert "posts=2" in out, out
    assert "dotstatus=related color=#17a2b8" in out, out
    assert "hasA=true" in out, out
    assert "hasB=true" in out, out
    assert "firstCellIsA=true" in out, out


def test_same_cell_throttle_still_applies_new_cell_always_posts():
    """10 s window suppresses only SAME-cell repeats; a new cell bypasses."""
    out = _run(r"""
    const A = [10.84788, -98.69685], B = [10.85187, -98.69687];
    const C = [10.84403, -98.69685];   // one cell south of A
    _clientLat = A[0]; _clientLon = A[1];
    const d1 = addClientPosition(A[0], A[1], "poll"); d1.properties.ackId = 1;
    _clientLat = B[0]; _clientLon = B[1];
    radioClient.onAck({ positive: true, requestId: 1 });   // A + B => 2 posts
    // a repeat ack at the SAME live cell B, no fresh dot: throttle -> no post
    radioClient.onImplicitAck({ requestId: 1 });
    // a fresh poll in a NEW cell C inside the 10 s window: MUST post
    _clientLat = C[0]; _clientLon = C[1];
    const d2 = addClientPosition(C[0], C[1], "poll"); d2.properties.ackId = 2;
    radioClient.onAck({ positive: true, requestId: 2 });
    await new Promise((r) => setTimeout(r, 10));
    const acked = posts.filter((p) => p.client_acked === 1);
    const at = (p, ll) => Math.abs(p.lat - ll[0]) < 1e-9 && Math.abs(p.lon - ll[1]) < 1e-9;
    console.log("posts=" + acked.length);
    console.log("hasC=" + acked.some((p) => at(p, C)));
    console.log("dupB=" + acked.filter((p) => at(p, B)).length);
    """)
    # A + B (first ack), then second ack posts only C (live B is a throttled dup)
    assert "posts=3" in out, out
    assert "hasC=true" in out, out
    assert "dupB=1" in out, out


def test_gps_unlocked_gate_never_reports():
    out = _run(r"""
    _gpsLocked = false;
    _clientLat = 10.84788; _clientLon = -98.69685;
    const dot = addClientPosition(10.84788, -98.69685, "poll");
    dot.properties.ackId = 7;
    radioClient.onAck({ positive: true, requestId: 7 });
    await new Promise((r) => setTimeout(r, 10));
    console.log("posts=" + posts.filter((p) => p.client_acked === 1).length);
    """)
    assert "posts=0" in out, out
