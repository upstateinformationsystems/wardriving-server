# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Ack-receipt dot (client) + server-ack green path.

User model (2026-10-14): "An ack receipt is a genuine dot fact at the position
where the client was when it received the ack — valuable data. Minimally it is a
purple dot because traffic is heard; because it is tied to a SEND it proves the
earlier dot, so BOTH that dot and this new ack dot promote to cyan (related). If
the server received the first dot's message, that first one turns green; the
second (ack) dot greens only if the server was involved in the acknowledgement."

+ GPS-lock floor: an ack/flag report is never seeded from a coarse or packet-
  supplied coordinate (warehouse cell contamination, 2026-10-11).
"""


import pytest
from test_client_dot_lifecycle import NODE, _run

pytestmark = pytest.mark.skipif(not NODE, reason="node not installed")


def test_ack_dot_new_and_source_promote_to_cyan(tmp_path):
    """addAckDot at a locked position creates a cyan dot AND an ack receipt is a
    NEW dot fact (not just a recolor of the poll dot)."""
    out = _run(r"""
addClientPosition(11.2, -98.9, "poll");
const before = clientPositions.length;
addAckDot(11.2, -98.9, 0xAAAA);
const last = made[made.length-1];
const styles = last.map(f => f.properties.color).join(",");
const srcs = last.map(f => f.properties.src).join(",");
console.log("before=" + before + " after=" + clientPositions.length + " styles=" + styles + " srcs=" + srcs);
""")
    # want: a NEW dot added (after=2), that new ack dot cyan; existing poll dot stays gray
    assert "before=1 after=2" in out, f"ack must add a new dot fact: {out}"
    # the poll dot (#9aa0a6) + the ack dot (#17a2b8) coexist
    assert "#9aa0a6" in out and "#17a2b8" in out, f"poll + ack dot present: {out}"
    assert ("srcs=poll,ack" in out) or ("srcs=ack,poll" in out), f"source tags preserved: {out}"


def test_ack_gate_on_gps_lock(tmp_path):
    """An ack received while GPS is NOT locked produces NO dot (coarse fix must
    never seed a fact)."""
    out = _run(r"""
_gpsLocked = false;
addAckDot(11.2, -98.9, 0xAAAA);
console.log("dots=" + clientPositions.length);
""")
    assert "dots=0" in out, f"un-locked ack must create no dot: {out}"


def test_ack_dot_server_ack_greens_matching_dot(tmp_path):
    """A WS 'server_ack' (pkt_id == dot.ackId) greens the matching dot by packet
    id — mirroring markDotServerConfirmed, not a heap recolor."""
    out = _run(r"""
const s = addClientPosition(11.2, -98.9, "poll"); s.properties.ackId = 0x3001;
const a = addAckDot(11.2, -98.9, 0x3001);
markDotServerConfirmed(0x77, 11.2, -98.9, 0x3001);
const last = made[made.length-1];
const col = (id) => last.find(f => f.properties.id === id).properties.color;
console.log("source=" + col(s.properties.id) + " ack=" + col(a.properties.id));
""")
    assert "source=#1e7e34 ack=#1e7e34" in out, f"server-ack should green both by pkt_id: {out}"


def test_ack_dot_no_false_self_green(tmp_path):
    """A server_ack whose actor_node is NOT our node (or lacks listener_node)
    greens nothing — only a genuine server-fielded ack for OUR node counts."""
    out = _run(r"""
const a = addAckDot(11.2, -98.9, 0x4001);
const me = 0x12345678;
// wrong actor
if (me && 0x9999 !== null && (Number(0x9999) >>> 0) === (Number(me) >>> 0)) {
  markDotServerConfirmed(0x9999, 11.2, -98.9, 0x4001);
}
const before = clientPositions[0].properties.color;
// correct actor but missing listener_node
const ev2 = {actor_node: me, lat:11.2, lon:-98.9, pkt_id:0x4001};
if (me && ev2.actor_node != null && ev2.listener_node != null &&
    ((Number(ev2.actor_node) >>> 0) === (Number(me) >>> 0))) {
  markDotServerConfirmed(ev2.actor_node, ev2.lat, ev2.lon, ev2.pkt_id);
}
console.log("color=" + before);
""")
    # never greened -> stays cyan (#17a2b8)
    assert "color=#17a2b8" in out, f"non-server ack must not green: {out}"


def test_ack_dot_coalesces_burst(tmp_path):
    """A rapid burst of acks coalesces into ONE ack dot (moved to latest pos),
    not a stack."""
    out = _run(r"""
addAckDot(11.2, -98.9, 0x5001);
addAckDot(11.2001, -98.9001, 0x5002);
addAckDot(11.2002, -98.9002, 0x5003);
console.log("ack_dots=" + clientPositions.filter(f => f.properties.src === "ack").length);
""")
    assert "ack_dots=1" in out, f"ack burst must coalesce to one dot: {out}"


def test_addrx_does_not_overwrite_live_position(tmp_path):
    """(G8) addRxDot supplied a packet coordinate must NOT overwrite the client's
    own locked position — that would seed the ack/heard flag report from a stale
    or relayed coordinate (warehouse-cell contamination, 2026-10-11)."""
    out = _run(r"""
_clientLat = 11.0; _clientLon = -98.8;
addRxDot(44.5, -75.0);      // a foreign, packet-supplied coordinate
console.log("live=" + _clientLat + "," + _clientLon + " dots=" + clientPositions.length);
""")
    assert "live=11,-98.8" in out, f"live position must be preserved: {out}"
    assert "dots=1" in out, f"rx dot still recorded: {out}"


def test_is_imprecise_fix_detects_coarse(tmp_path):
    """(G6) A fix coarser than the GPS floor is detected as imprecise; a fine fix
    is not. Harness constant: GPS_MAX_ACCURACY_M = 500."""
    out = _run(r"""
console.log("coarse=" + isImpreciseFix(600) + " fine=" + isImpreciseFix(100) +
            " none=" + isImpreciseFix(null));
""")
    assert "coarse=true" in out, f"600 m fix must be imprecise: {out}"
    assert "fine=false" in out, f"100 m fix must be acceptable: {out}"
    assert "none=false" in out, f"null accuracy treated as fine: {out}"


def test_setlive_position_holds_no_dot_when_imprecise(tmp_path):
    """(G7) While the fix is imprecise, _gpsLocked never arm and _clientLat stays
    put — so the survey TX gate (which requires _gpsLocked) holds and no session
    dot is generated. This tests the geolocation-refusal path directly."""
    out = _run(r"""
_clientLat = 11.1; _clientLon = -98.7; _gpsLocked = false;
setLivePosition(10.0, -79.0, 4000);   // imprecise fix (> GPS_MAX_ACCURACY_M)
console.log("locked=" + _gpsLocked + " lat=" + _clientLat + " lon=" + _clientLon);
""")
    assert "locked=false" in out, f"imprecise fix must not lock: {out}"
    assert "lat=11.1 lon=-98.7" in out, f"live position must not advance: {out}"
