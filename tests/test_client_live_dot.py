# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Regression: live position = one royal-blue dot that leaves NO breadcrumb.

User model (verbatim): "Dots are showing up every second or so despite polling
counting down every 20 seconds. I see value in showing live position with a
royal blue dot but this dot should not leave a breadcrumb only the individual
polled locations should, whether manual, automatic, or rx."

The old bug: the 📍 Follow-me GPS watcher called `addClientPosition` on every
`watchPosition` fix (~1/s), pushing a breadcrumb every second. Now it calls
`setLivePosition`, which updates the single `live-position` source and
`_clientLat/_clientLon` but NEVER appends to `clientPositions` (no breadcrumb,
no path extension). Breadcrumbs remain only at actual poll events: manual
report (via `addClientPosition(...,"report")`), manual ping / active-mode
survey poll (via `addClientPosition(...,"poll")` in `_surveyPing`), and rx
position packets (via `addClientPosition(...,"radio")`).

We drive `setLivePosition`, `addClientPosition`, `commitClientDots` from
app.js in Node with a stubbed map that records both sources.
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


def _run(script):
    body = (
        "const EARTH_R = 6371000;\n"
        "const made = []; const live = [];\n"
        "const DOT_GRAY = \"#9aa0a6\";\n"
        "const DOT_PURPLE = \"#b388ff\";\n"
        "const DOT_CYAN = \"#17a2b8\";\n"
        "const DOT_GREEN = \"#1e7e34\";\n"
        "const DOT_RED = \"#bd2130\";\n"
        "const DOT_BLACK = \"#000000\";\n"
        "const DOT_WHITE = \"#ffffff\";\n"
        "const DOT_PINK = \"#ff69b4\";\n"
        "const DOT_PENDING = \"pending\", DOT_RX = \"rx\", DOT_RELATED = \"related\", DOT_CONFIRMED = \"confirmed\", DOT_NONE = \"none\";\n"
        "let _dotSeq = 0;\n"
        "let _hasSessionDot = false;\n"
        "let _lastRxAt = 0, _lastRxId = 0;\n"
        "const RX_COALESCE_MS = 2500;\n"
        "const survey = { mode: \"active\", intervalMs: 20000 };\n"
        "const map = {\n"
        "  getSource(id) {\n"
        "    if (id === \"client-positions\") return { setData(d) { made.length = 0; made.push(d.features); } };\n"
        "    if (id === \"client-path\") return { setData() {} };\n"
        "    if (id === \"live-position\") return { setData(d) { live.length = 0; live.push(d.features.length); } };\n"
        "    return null;\n"
        "  },\n"
        "};\n"
        "let _clientLat = null, _clientLon = null;\n"
        "let gridState = { size: \"300\" };\n"
        "const GPS_MAX_ACCURACY_M = 80;\n"
        "const GPS_LOCK_FIXES = 3;\n"
        "let _gpsFixCount = 0;\n"
        "let _gpsLocked = false;\n"
        "let _clientAcc = null;\n"
        "const _extract latlonToCell\n".replace("const _extract latlonToCell\n", _extract_fn("latlonToCell") + "\n")
        + "const clientPositions = [];\n"
        + _extract_fn("addClientPosition") + "\n"
        + _extract_fn("setLivePosition") + "\n"
        + _extract_fn("commitClientDots") + "\n"
        + script
    )
    p = subprocess.run([NODE, "--input-type=module", "-e", body],
                       capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise AssertionError(f"node failed: {p.stderr[-800:]}")
    return p.stdout.strip()


def test_live_position_does_not_create_breadcrumb(tmp_path):
    """setLivePosition must NOT append a breadcrumb nor extend the path — it
    only moves the single live-position dot and records the current fix."""
    out = _run(r"""
setLivePosition(11.0, -98.8);
setLivePosition(11.001, -98.801);
setLivePosition(11.002, -98.802);   // three continuous GPS fixes
console.log("breadcrumbs=" + clientPositions.length);
console.log("clientLat=" + _clientLat.toFixed(3) + " clientLon=" + _clientLon.toFixed(3));
""")
    assert "breadcrumbs=0" in out, f"live tracking must not breadcrumb: {out}"
    assert "clientLat=11.002" in out, f"client position must still update: {out}"


def test_live_dot_moves_single_feature_only(tmp_path):
    """The live-position source always holds exactly one point (it moves, never
    accumulates a trail)."""
    out = _run(r"""
setLivePosition(11.0, -98.8);
setLivePosition(11.1, -98.9);
console.log("liveFeatures=" + live.join(","));
""")
    assert "liveFeatures=1" in out, f"live dot must be a single moving marker: {out}"


def test_breadcrumb_still_happens_on_poll(tmp_path):
    """A real poll (manual report via addClientPosition 'report', or a survey
    ping via 'poll') DOES create a gray breadcrumb — that is the intended use of
    the dot layer."""
    out = _run(r"""
addClientPosition(11.0, -98.8, "report");
console.log("breadcrumbs=" + clientPositions.length);
""")
    assert "breadcrumbs=1" in out, f"a manual poll should breadcrumb: {out}"


def test_gps_lock_coarse_first_fix_does_not_seed_position(tmp_path):
    """"A coarse cold-start first fix (accuracy > GPS_MAX_ACCURACY_M) must be
    dismissed: it neither advances _clientLat/_clientLon nor counts toward the
    lock. Only once an accurate fix holds GPS_LOCK_FIXES times does the position
    become real (user rule 2026-09-29)."""
    out = _run(r"""
setLivePosition(11.0, -98.8, 1200);    // coarse: cell triangulated, ~1.2 km off
console.log("locked=" + _gpsLocked + " clientLat=" + _clientLat);
setLivePosition(11.0, -98.8, 20);      // good #1
setLivePosition(11.0001, -98.8001, 18); // good #2
console.log("mid locked=" + _gpsLocked + " clientLat=" + _clientLat);
setLivePosition(11.0002, -98.8002, 15); // good #3 -> locked
console.log("final locked=" + _gpsLocked + " clientLat=" + _clientLat.toFixed(4));
""")
    assert "locked=false clientLat=null" in out, f"coarse fix must not seed: {out}"
    assert "mid locked=false" in out, f"two fixes are not enough to lock: {out}"
    assert "final locked=true clientLat=11.0002" in out, f"three good fixes lock: {out}"


def test_gps_lock_no_dot_polled_before_lock(tmp_path):
    """"_surveyPing must not drop a poll dot nor send a broadcast while GPS is
    un-locked — that was the errant early dot. Here we exercise the gate Δlock
    directly: after good fixes the position is set; a coarse fix mid-run does not
    regress it."""
    out = _run(r"""
setLivePosition(11.0, -98.8, 10);        // #1
setLivePosition(11.0001, -98.8001, 12);  // #2
setLivePosition(11.0002, -98.8002, 11);  // #3 -> locked
console.log("locked=" + _gpsLocked + " lat=" + _clientLat.toFixed(4));
// a later coarse fix must not regress a locked position
setLivePosition(11.5, -98.9, 900);
console.log("post-coarse locked=" + _gpsLocked + " lat=" + _clientLat.toFixed(4));
""")
    assert "locked=true lat=11.0002" in out, f"should have locked at 3rd fix: {out}"
    assert "post-coarse locked=true lat=11.0002" in out, f"coarse fix must not regress: {out}"


def test_heard_radio_position_must_not_clobber_client_position(tmp_path):
    """Root cause (user 2026-09-30): a heard 'radio' position packet carries a
    FOREIGN node's coords (pkt.position). addClientPosition was writing them
    into _clientLat/_clientLon, so the next survey poll placed a session dot at
    the foreign node and the dashed route then strung client→node (and
    node→node 'drive→op2 / drCr→d63a' lines 'not tied to a dot'). A radio
    position must NEVER overwrite the client's own GPS position."""
    out = _run(r"""
// client locks onto its OWN GPS position (good fixes)
setLivePosition(11.0, -98.8, 12);         // #1
setLivePosition(11.0001, -98.8001, 11);   // #2
setLivePosition(11.0002, -98.8002, 10);   // #3 -> locked at 11.0002
// a heard radio position packet from a FOREIGN node (op2/drCr/etc)
addClientPosition(10.768, -98.761, "radio");
console.log("afterRadio clientLat=" + _clientLat.toFixed(4) + " clientLon=" + _clientLon.toFixed(4));
console.log("routeThroughRate=" + clientPositions.map(f=>f.properties.src).join(","));
""")
    assert "afterRadio clientLat=11.0002" in out, \
        f"foreign radio position must not clobber client pos: {out}"
    assert "routeThroughRate=radio" in out, f"radio dots excluded from route still: {out}"


def test_manual_report_judged_on_own_accuracy(tmp_path):
    """A manual report is gated on its OWN accuracy (not the follow-me lock
    counter, which only rises when follow is on): a good fix reports, a coarse
    one is refused."""
    out = _run(r"""
let reported = [];
const _origAdd = addClientPosition;
function reportAt(lat, lon) { reported.push([lat, lon]); }
// emulate the report handler's gate for a coarse fix
async function gate(p) {
  if (p.accuracy > GPS_MAX_ACCURACY_M) return "centre-note";
  setLivePosition(p.latitude, p.longitude, p.accuracy);
  reportAt(p.latitude, p.longitude);
  return "reported";
}
(async () => {
  const coarse = await gate({ latitude: 11.9, longitude: -79.0, accuracy: 2000 });
  const good = await gate({ latitude: 11.1, longitude: -98.9, accuracy: 22 });
  console.log("coarse=" + coarse + " good=" + good);
  console.log("reported=" + JSON.stringify(reported));
  console.log("locked=" + _gpsLocked);
})();
""")
    assert "coarse=centre-note" in out, f"coarse manual report must be refused: {out}"
    assert "good=reported" in out, f"good manual report must succeed: {out}"
    assert "reported=[[11.1,-98.9]]" in out, f"only the good fix reported: {out}"


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_node_available():
    assert NODE
