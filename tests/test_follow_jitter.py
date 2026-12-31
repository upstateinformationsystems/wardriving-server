# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""GPS jitter gate (vault task 2026-09-28, shipped v149).

While stationary, watchPosition delivers a jittering fix every ~4 s. The old
_followFix eased the camera to EVERY fix, so the map — and every HTML node
badge on it — pulsed endlessly (badge "pulse" report). Since v149 the camera
moves ONLY when the adopted position moved > FOLLOW_MIN_MOVE_M (10 m) from the
current camera center, or camera framing is armed (first fix after follow-me /
radio-connect). The live royal-blue dot still follows every good fix; only the
CAMERA is gated. Pure functions, node-harness tested like the other client
gates."""

import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "app.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not available")


def _slice(start_marker, end_marker):
    src = APP_JS.read_text(encoding="utf-8")
    start = src.index(start_marker)
    end = src.index(end_marker, start)
    return src[start:end]


# Constants + pure gate functions, extracted verbatim from the shipped client.
PURE_JS = _slice("const FOLLOW_MIN_MOVE_M", "function _followFix")

# _followFix itself, extracted verbatim (its dependencies are stubbed).
FOLLOW_JS = _slice("function _followFix", "\n// Turn follow-me on/off")

HARNESS = r"""
const eases = [];
let followZoomCells = 0;
let _clientLat = null, _clientLon = null;
function isImpreciseFix(a) { return a != null && a > 80; }
function setLivePosition(lat, lon) { /* live dot moves — not under test */ }
const map = {
  getCenter() { return { lat: camLat, lng: camLon }; },
  easeTo(o) { eases.push(o); camLat = o.center[1]; camLon = o.center[0]; },
};
let camLat = 10.88650, camLon = -98.87840;
function gridZoomFor() { return 15; }
function fix(lat, lon) {
  _followFix({ coords: { latitude: lat, longitude: lon, accuracy: 5 } });
}
function badfix(lat, lon) {
  _followFix({ coords: { latitude: lat, longitude: lon, accuracy: 100 } });
}
"""

RUNNER = r"""
const out = [];
// 1. armed framing always pans (first fix after arming)
followZoomCells = 3; camLat = 10.88650; camLon = -98.87840; eases.length = 0;
fix(10.88650, -98.87840);
out.push("armed_pan=" + (eases.length === 1 && eases[0].zoom === 15));

// 2. stationary jitter stream (same point ±~15 m, 12 fixes): ZERO pans
followZoomCells = 0; camLat = 10.88650; camLon = -98.87840; eases.length = 0;
const jitter = [0.00002,-0.00003,0.00001,0.00004,-0.00002,0.00003,
                -0.00001,0.00002,-0.00004,0.00001,-0.00003,0.00002];
for (const d of jitter) fix(10.88650 + d, -98.87840 + d);
out.push("stationary_no_pan=" + (eases.length === 0));

// 3. a real move (~110 m lat) DOES pan, and the camera anchor is only ever
//    advanced BY the pan itself (no pan = center untouched)
fix(10.88750, -98.87840);
out.push("moved_pan=" + ((eases.length === 1) && eases[0].center[1] === 10.88750));

// 4. moved-but-within-threshold (~5 m, 0.000045°) does NOT pan
fix(10.887545, -98.87840);
out.push("small_move_no_pan=" + (eases.length === 1));

// 5. a COARSE fix (accuracy 100 > GPS_MAX_ACCURACY_M) never pans, however far
badfix(10.88950, -98.87840);
out.push("coarse_no_pan=" + (eases.length === 1));

console.log(out.join(" "));
"""


def _run(js: str) -> str:
    r = subprocess.run([NODE, "-e", js], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def test_distance_m_accuracy():
    # ~111.19 km per degree of latitude at the equator
    d = _run(PURE_JS + "console.log(distanceM(0,0,1,0).toFixed(0));")
    assert abs(float(d) - 111190) < 500


def test_should_ease_rules():
    js = PURE_JS + r"""
    const out = [];
    out.push("armed=" + shouldEaseToMap(10.8865, -98.8784, 10.8865, -98.8784, true));
    out.push("same=" + shouldEaseToMap(10.8865, -98.8784, 10.8865, -98.8784, false));
    out.push("near=" + shouldEaseToMap(10.8865, -98.8784, 10.88652, -98.8784, false));
    out.push("far=" + shouldEaseToMap(10.8865, -98.8784, 10.88670, -98.8784, false));
    out.push("nocam=" + shouldEaseToMap(null, null, 10.8865, -98.8784, false));
    console.log(out.join(" "));
    """
    out = _run(js)
    assert "armed=true same=false near=false far=true nocam=true" in out, out


def test_follow_fix_stationary_never_pans_real_move_always_does():
    out = _run(PURE_JS + FOLLOW_JS + HARNESS + RUNNER)
    assert "armed_pan=true" in out, out
    assert "stationary_no_pan=true" in out, out
    assert "moved_pan=true" in out, out
    assert "small_move_no_pan=true" in out, out
    assert "coarse_no_pan=true" in out, out
