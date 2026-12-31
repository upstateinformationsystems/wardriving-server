# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Per-dot independent transitions (client).

Each dot is independent: markDotAcked(requestId) turns ONLY the dot that sent
it cyan (related); markDotServerConfirmed() turns the matching pending dot
green (server confirmed over internet); reapPendingDots() turns still-pending
dots red (none) after their poll cycle. Late data overwrites earlier status;
green is never downgraded.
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


def _const_block():
    src = APP_JS.read_text(encoding="utf-8")
    start = src.index("const DOT_PENDING")
    end = src.index("function addClientPosition")
    return src[start:end]


HARNESS = r"""
const made = [];
const EARTH_R = 6371000;
const GPS_MAX_ACCURACY_M = 500;
const GPS_LOCK_FIXES = 2;
let _gpsAcc = 10, _gpsFixes = 5, _gpsLocked = true, _clientAcc = 10;
const fetch = async () => ({ ok: true, json: async () => ({}) });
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
let gridState = { size: "300" };
const survey = { mode: "active", intervalMs: 20000 };
let clientPositions = [];
let showToastCount = 0;
const showToast = () => { showToastCount++; };
const getRingTone = () => 1;
const reportAppId = () => "test-app";
const reportActorNode = async () => ({ node: 1000000000 });
const radioClient = { myNodeNum: 1000000000 };
const apiUrl = (p) => "/api" + p;
const apiHeaders = () => ({ "Content-Type": "application/json" });
const getKey = () => "test-key";
const obAfterReport = () => {};
const refreshGrid = () => {};
"""


def _run(script):
    fns = ["latlonToCell", "addClientPosition", "commitClientDots",
           "addRxDot", "markDotAcked", "markDotServerConfirmed", "reapPendingDots",
           "postTimeoutReport", "postReport", "addAckDot",
           "isServerRfConfirm", "_dotCellMatches", "isImpreciseFix",
           "setLivePosition"]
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


def test_ack_marks_only_the_matching_dot_cyan(tmp_path):
    """markDotAcked(requestId) turns ONLY the dot whose ackId matches cyan;
    other dots stay gray. (Old model recolored the whole cell.)"""
    out = _run(r"""
const d1 = addClientPosition(11.0, -98.8, "poll"); d1.properties.ackId = 0xAAAA;
const d2 = addClientPosition(11.001, -98.801, "poll"); d2.properties.ackId = 0xBBBB;
markDotAcked(0xAAAA);
const last = made[made.length-1];
const c1 = last.find(f => f.properties.id === d1.properties.id).properties.color;
const c2 = last.find(f => f.properties.id === d2.properties.id).properties.color;
console.log("d1=" + c1 + " d2=" + c2);
""")
    assert "d1=#17a2b8 d2=#9aa0a6" in out, f"only matching dot cyan: {out}"


def test_server_confirm_greens_matching_pending_dot(tmp_path):
    """markDotServerConfirmed(ourNode, lat, lon) turns the pending dot at that
    cell green — the 'server confirmed over internet' case."""
    out = _run(r"""
const d = addClientPosition(11.2, -98.9, "poll");
markDotServerConfirmed(0x12345678, 11.2, -98.9);
console.log("color=" + made[made.length-1][0].properties.color);
""")
    assert "color=#1e7e34" in out, f"server-confirmed dot should be green: {out}"


def test_timeout_turns_old_pending_red_keeps_fresh(tmp_path):
    """reapPendingDots() reddens a dot older than its poll cycle that got no
    ack/confirm, and leaves a just-polled dot gray."""
    out = _run(r"""
const old = addClientPosition(11.0, -98.8, "poll");
old.properties.t = Date.now() - 60000;   // 60s ago
addClientPosition(11.001, -98.801, "poll");  // fresh
reapPendingDots();   // poll=20000 grace=8000 -> 60s is stale, fresh not
const last = made[made.length-1];
const o = last.find(f => f.properties.id === old.properties.id).properties.color;
const n = last.find(f => f.properties.id === old.properties.id + 1).properties.color;
console.log("old=" + o + " fresh=" + n);
""")
    assert "old=#bd2130 fresh=#9aa0a6" in out, f"old red, fresh gray: {out}"


def test_late_server_confirm_overwrites_red(tmp_path):
    """A dot already red becomes green when the server confirm arrives late —
    'late data could always overwrite a packet dot status'."""
    out = _run(r"""
const d = addClientPosition(11.2, -98.9, "poll");
d.properties.t = Date.now() - 60000;
reapPendingDots();            // -> red
markDotServerConfirmed(0x1, 11.2, -98.9);   // late confirm -> green
console.log("color=" + made[made.length-1][0].properties.color);
""")
    assert "color=#1e7e34" in out, f"late server-confirm should win over red: {out}"


def test_green_never_downgraded(tmp_path):
    """Once green (server-confirmed), a later ack/rx doesn't recolour it."""
    out = _run(r"""
const d = addClientPosition(11.2, -98.9, "poll");
markDotServerConfirmed(0x1, 11.2, -98.9);   // green
markDotAcked(d.properties.id || 0xAAAA);    // late ack tries cyan
console.log("color=" + made[made.length-1][0].properties.color);
""")
    assert "color=#1e7e34" in out, f"green must never downgrade: {out}"


def test_only_server_rf_receipt_greens_dot(tmp_path):
    """Reconcile fix (2026-09-30): the WS 'heard' handler must only green a dot
    on a GENUINE server RF receipt (obs.src='rf'). The server echoes the
    client's OWN /api/report back over the WS with src='app' and actor=our
    node; without the src gate that self-echo greens the dot with no RF proof —
    which is exactly the 'green dot sitting in an unconfirmed purple cell that
    never flips' report. isServerRfConfirm() must accept only src='rf'."""
    out = _run(r"""
console.log("app=" + isServerRfConfirm({src:"app", actor_node:0x1}) +
            " rf=" + isServerRfConfirm({src:"rf", actor_node:0x1}) +
            " none=" + isServerRfConfirm(null) +
            " noobs=" + isServerRfConfirm({}));
""")
    assert "app=false rf=true none=false noobs=false" in out, \
        f"only src=rf confirms: {out}"


def test_self_report_echo_does_not_green_dot(tmp_path):
    """Integration of the gate: the client's OWN report echo (src='app',
    actor=our node) must NOT turn the pending dot green — only a genuine
    server RF receipt does. This is the purple-cell-with-green-dot root cause."""
    out = _run(r"""
const d = addClientPosition(11.2, -98.9, "poll");
// simulate the WS handler decision path:
const me = 0x12345678;
const selfEcho = {src:"app", actor_node:me, lat:11.2, lon:-98.9};
if (isServerRfConfirm(selfEcho) && me && selfEcho.actor_node != null &&
    ((Number(selfEcho.actor_node) >>> 0) === (Number(me) >>> 0))) {
  markDotServerConfirmed(selfEcho.actor_node, selfEcho.lat, selfEcho.lon);
}
console.log("selfecho_color=" + made[made.length-1][0].properties.color);
const rfReceipt = {src:"rf", actor_node:me, lat:11.2, lon:-98.9};
if (isServerRfConfirm(rfReceipt) && me && rfReceipt.actor_node != null &&
    ((Number(rfReceipt.actor_node) >>> 0) === (Number(me) >>> 0))) {
  markDotServerConfirmed(rfReceipt.actor_node, rfReceipt.lat, rfReceipt.lon);
}
console.log("rfrx_color=" + made[made.length-1][0].properties.color);
""")
    assert "selfecho_color=#9aa0a6" in out, f"self-echo must stay gray: {out}"
    assert "rfrx_color=#1e7e34" in out, f"genuine RF receipt -> green: {out}"


def test_cyan_follows_precedence_ladder(tmp_path):
    """Cyan (implicit/direct ack) promotes gray->purple->red but NEVER a green
    dot. Precedence order (green=4 > cyan=3 > purple=2 > red=1 > gray=0), per
    user rule: 'dots should only turn cyan following our order of precedence;
    do not override a green dot value with a blue/cyan dot'."""
    # 4 dots sent (ackId set from the survey ping's returned id), spread into
    # DIFFERENT grid cells (~1 km apart) so the green dot's markDotServerConfirmed
    # only greens this one; each is then forced into a distinct prior state, and a
    # matching ackId arrives -> only the non-green ones may turn cyan.
    script = r'''
const R = (id, prefixed, lat, lon) => {
  const d = addClientPosition(lat, lon, "poll");
  d.properties.ackId = 0x1000 + id;
  if (prefixed === "purple") { _setDotStatus(d, DOT_RX); }
  else if (prefixed === "red") { _setDotStatus(d, DOT_NONE); }
  else if (prefixed === "green") { markDotServerConfirmed(0x77, d.geometry.coordinates[1], d.geometry.coordinates[0]); }
  return d;
};
// spread ~1 km apart -> distinct 300 m grid cells
const g  = R(1, "gray",   11.000, -98.800);
const p  = R(2, "purple", 11.020, -98.800);
const r  = R(3, "red",    11.040, -98.800);
const gn = R(4, "green",  11.060, -98.800);
markDotAcked(0x1001);  // gray  -> cyan
markDotAcked(0x1002);  // purple-> cyan
markDotAcked(0x1003);  // red   -> cyan
markDotAcked(0x1004);  // green -> stays green
const last = made[made.length-1];
const col = (d) => last.find(f => f.properties.id === d.properties.id).properties.color;
console.log("gray=" + col(g) + " purple=" + col(p) + " red=" + col(r) + " green=" + col(gn));
'''
    # map color hex -> short name for assertion
    out = _run(script)
    # cyan=#17a2b8, green=#1e7e34
    assert "gray=#17a2b8 purple=#17a2b8 red=#17a2b8 green=#1e7e34" in out, (
        f"cyan promotes gray/purple/red but green must stay green: {out}"
    )


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_server_confirm_by_packet_id_greens_only_that_dot():
    """A server RF confirmation that carries the mesh packet id greens ONLY the
    dot whose ackId matches — even when every dot shares one 300 m cell.

    Regression: matching by cell alone let a steady backlog of delayed
    confirmations (one per ~20 s ping) green each NEW dot at that cell within
    seconds, so a deliberately-delayed confirmation looked instant.
    """
    script = r'''
    const a = addClientPosition(11.000, -98.800, "poll"); a.properties.ackId = 0x2001;
    const b = addClientPosition(11.000, -98.800, "poll"); b.properties.ackId = 0x2002;
    const c = addClientPosition(11.000, -98.800, "poll"); c.properties.ackId = 0x2003;
    markDotAcked(0x2001); markDotAcked(0x2002); markDotAcked(0x2003);  // all -> cyan
    markDotServerConfirmed(0x77, 11.000, -98.800, 0x2002);             // confirm ONLY b
    const last = made[made.length-1];
    const col = (d) => last.find(f => f.properties.id === d.properties.id).properties.color;
    console.log("a=" + col(a) + " b=" + col(b) + " c=" + col(c));
    '''
    out = _run(script)
    # b cyan->green (#1e7e34); a,c stay cyan (#17a2b8)
    assert "a=#17a2b8 b=#1e7e34 c=#17a2b8" in out, (
        f"pkt_id confirm must green only the matching dot: {out}"
    )


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_server_confirm_without_packet_id_falls_back_to_cell():
    """Legacy events with no pkt_id still green by cell (backward compatible)."""
    script = r'''
    const a = addClientPosition(11.000, -98.800, "poll");
    const b = addClientPosition(11.020, -98.800, "poll");   // different cell
    markDotAcked(1); markDotAcked(2);
    markDotServerConfirmed(0x77, 11.000, -98.800);          // no pkt_id -> cell match
    const last = made[made.length-1];
    const col = (d) => last.find(f => f.properties.id === d.properties.id).properties.color;
    console.log("a=" + col(a) + " b=" + col(b));
    '''
    out = _run(script)
    assert "a=#1e7e34 b=#17a2b8" in out, f"cell fallback broken: {out}"


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_node_available():
    assert NODE
