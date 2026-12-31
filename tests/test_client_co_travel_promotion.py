# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Co-travel is a SESSION-dot promotion (user rule 2026-10-25), not a
synthetic cell-centre dot layer: when the server reports (co_travel_pkts) that
one of OUR packets traced back to a co-travelling partner, the matching session
dot (ackId == pkt_id) turns pink IN PLACE. A prior session's co-travel leaves
no pink on a fresh map."""

import shutil
import subprocess
from pathlib import Path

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


def _run(script):
    # _statusRank / _setDotStatus / _commitDot / refreshSessionPath are already
    # inside the const block span — extracting them again double-declares.
    fns = ["addClientPosition", "commitClientDots", "markDotCoTravel",
           "promoteCoTravelDots", "_dotStatusColor", "_dotCellMatchesCoord",
           "latlonToCell", "markDotObserved", "promoteObservedDots"]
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
        + "const EARTH_R = 6371000;\n"
        + _const_block() + "\n"
        + "const made = [];\n"
        + "let clientPositions = [];\n"
        + "let _dotSeq = 0, _hasSessionDot = false;\n"
        + "let _lastRxAt = 0, _lastRxId = 0;\n"
        + "let _lastAckAt = 0, _lastAckId = 0, _lastSkipAt = 0, _lastSkipId = 0, _lastSkipCell = null, _lastSkipStatus = null;\n"
        + "let _clientLat = null, _clientLon = null;\n"
        + "const map = { getSource(id) { return id === \"client-positions\" ? { setData(d) { made.length = 0; made.push(d.features); } } : { setData() {} }; } };\n"
        + "".join(_extract_fn(f) + "\n" for f in fns if _extract_fn_ok(f))
        + script
    )
    p = subprocess.run([NODE, "--input-type=module", "-e", body],
                       capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise AssertionError(f"node failed: {p.stderr[-800:]}")
    return p.stdout.strip()


def _extract_fn_ok(name):
    """Guard: only extract functions that still exist in app.js."""
    return f"function {name}" in APP_JS.read_text(encoding="utf-8")


def test_co_travel_promotes_the_matching_session_dot_pink():
    """"markDotCoTravel(pktId) turns ONLY the dot whose ackId matches pink;
    other dots stay as they were — the pink marker is the session dot itself."""
    out = _run(r"""
const d1 = addClientPosition(43.0, -78.8, "poll"); d1.properties.ackId = 0xAAAA;
const d2 = addClientPosition(43.001, -78.801, "poll"); d2.properties.ackId = 0xBBBB;
markDotCoTravel(0xAAAA);
const last = made[made.length-1];
const c1 = last.find(f => f.properties.id === d1.properties.id).properties.color;
const c2 = last.find(f => f.properties.id === d2.properties.id).properties.color;
console.log("d1=" + c1 + " d2=" + c2);
""")
    assert "d1=#ff69b4 d2=#9aa0a6" in out, f"only matching dot pink: {out}"


def test_promote_co_travel_dots_reads_grid_co_travel_pkts():
    """"promoteCoTravelDots(cells) turns every session dot whose ackId appears in
    a cell's co_travel_pkts pink — including a LATE discovery (prior dots)."""
    out = _run(r"""
const d1 = addClientPosition(43.0, -78.8, "poll"); d1.properties.ackId = 0xA1;
const d2 = addClientPosition(43.001, -78.801, "poll"); d2.properties.ackId = 0xB2;
promoteCoTravelDots([
  { cell_x: 1, cell_y: 1, sample_count: 4, co_travel_dots: 1, co_travel_pkts: [0xA1] },
  { cell_x: 2, cell_y: 2, sample_count: 0, co_travel_dots: 3, co_travel_pkts: [0xB2, 0xC3] },
]);
const last = made[made.length-1];
const c1 = last.find(f => f.properties.id === d1.properties.id).properties.color;
const c2 = last.find(f => f.properties.id === d2.properties.id).properties.color;
console.log("d1=" + c1 + " d2=" + c2);
""")
    assert "d1=#ff69b4 d2=#ff69b4" in out, f"both flagged dots pink: {out}"


def test_promote_co_travel_dots_by_cell_pinks_every_session_dot_in_cell():
    """CELL-BASED promotion (user 2026-10-25): a cell flagged co_travel pinks
    EVERY session dot currently inside it, not just the pkt-id matched ones —
    a co-traveling pair shares the whole route, so all its own dots are pink.
    Foreign/heard dots (not in clientPositions) are never touched."""
    out = _run(r"""
const cell = { cell_x: 1, cell_y: 1, cell_size: 300, co_travel: true, co_travel_pkts: [] };
const lat = 43.04, lon = -78.7;
const [cx, cy] = latlonToCell(lat, lon, cell.cell_size, 43);
cell.cell_x = cx; cell.cell_y = cy;
const d = addClientPosition(lat, lon, "poll");
promoteCoTravelDots([cell]);
const last = made[made.length-1];
const c = last.find(f => f.properties.id === d.properties.id).properties.color;
console.log("cx=" + cx + " cy=" + cy + " c=" + c);
""")
    assert "c=#ff69b4" in out, f"session dot in co-travel cell must go pink: {out}"


def test_no_cell_center_dots_remain():
    """The synthetic cell-centre co-travel layer must be gone: no 'cotravel'
    layer/source, no coTravelFeatures() function."""
    src = APP_JS.read_text(encoding="utf-8")
    assert 'id: "cotravel-dots"' not in src, "synthetic cotravel layer must be removed"
    assert 'addSource("cotravel"' not in src, "cotravel source must be removed"
    assert "function coTravelFeatures" not in src, "coTravelFeatures must be removed"


def _observed_run(script):
    """Like _run but also pulls the observer-tier helpers + the SESSION dot
    webcolors, so teal/yellow promotion is testable end to end."""
    return _run(script)


def test_obs_promotion_teals_matching_session_dot():
    """promoteObservedDots(cells) promotes ONLY the session dot whose ackId is
    in a cell's obs_teal_pkts to teal; other dots untouched."""
    out = _run(r"""
const d1 = addClientPosition(43.0, -78.8, "poll"); d1.properties.ackId = 0xD1;
const d2 = addClientPosition(43.001, -78.801, "poll"); d2.properties.ackId = 0xD2;
promoteObservedDots([
  { cell_x: 1, cell_y: 1, obs_teal_pkts: [0xD1], obs_yellow_pkts: [], obs_promotions: [] },
]);
const last = made[made.length-1];
const c1 = last.find(f => f.properties.id === d1.properties.id).properties.color;
const c2 = last.find(f => f.properties.id === d2.properties.id).properties.color;
console.log("d1=" + c1 + " d2=" + c2);
""")
    assert "d1=#0d9488 d2=#9aa0a6" in out, f"only matching dot teal: {out}"


def test_obs_promotion_yellows_matching_session_dot():
    """obs_yellow_pkts promotes the matching dot to yellow."""
    out = _run(r"""
const d1 = addClientPosition(43.0, -78.8, "poll"); d1.properties.ackId = 0xE1;
promoteObservedDots([
  { cell_x: 1, cell_y: 1, obs_teal_pkts: [], obs_yellow_pkts: [0xE1], obs_promotions: [] },
]);
const last = made[made.length-1];
const c1 = last.find(f => f.properties.id === d1.properties.id).properties.color;
console.log("d1=" + c1);
""")
    assert "d1=#fadb14" in out, f"matching dot yellow: {out}"


def test_obs_promotion_attaches_relay_popup_detail():
    """obs_promotions detail rides onto the matched dot so its popup can show
    WHO observed (actor) and WHO relayed (relay node as seen by the recon)."""
    out = _run(r"""
const d1 = addClientPosition(43.0, -78.8, "poll"); d1.properties.ackId = 0xF1;
promoteObservedDots([
  { cell_x: 1, cell_y: 1, obs_teal_pkts: [0xF1], obs_yellow_pkts: [],
    obs_promotions: [{ pkt_id: 0xF1, actor_node: 48879, relay_node: 51966, hops: 2 }] },
]);
const last = made[made.length-1];
const p = last.find(f => f.properties.id === d1.properties.id).properties;
console.log("actor=" + p.obsActor + " relay=" + p.obsRelay + " hops=" + p.obsHops);
""")
    assert "actor=48879 relay=51966 hops=2" in out, f"popup detail attached: {out}"


def test_obs_promotion_never_overrides_green():
    """Green (DOT_CONFIRMED) is the top rung: a late observer promotion must
    never demote a server-confirmed dot."""
    out = _run(r"""
const d1 = addClientPosition(43.0, -78.8, "poll"); d1.properties.ackId = 0xA5;
_setDotStatus(d1, DOT_CONFIRMED);
promoteObservedDots([
  { cell_x: 1, cell_y: 1, obs_teal_pkts: [0xA5], obs_yellow_pkts: [], obs_promotions: [] },
]);
const last = made[made.length-1];
const c1 = last.find(f => f.properties.id === d1.properties.id).properties.color;
console.log("d1=" + c1);
""")
    assert "d1=#1e7e34" in out, f"green never downgraded to teal: {out}"
