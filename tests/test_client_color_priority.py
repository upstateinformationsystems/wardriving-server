# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Regression: the client paints grid tiles with EXACTLY the served status
(single source of truth, user 2026-10-11). The old confirmationColor override
painted local ack/heard flags on top of the served status, so the map showed
purple tiles where the GeoJSON said red. We drive the pure `cellColor` from
app.js in Node over the status/overlay table.
"""

import json
import shutil
import subprocess
from pathlib import Path

APP_JS = Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "app.js"
NODE = shutil.which("node")


def _extract_fn(name):
    """Pull a pure top-level function definition (text) out of app.js."""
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


HARNESS = r"""
const PALETTES = {
  default:      { 1: "#1e7e34",  5: "#17a2b8", 2: "#fd7e14", 3: "#6c757d", 6: "#6f42c1", 7: "#20c997", 8: "#0d9488", 9: "#fadb14", 0: "#bd2130" },
};
function paletteColors() { return PALETTES[activePalette] || PALETTES.default; }
function hexLerp(a, b, t) {
  const p = (h) => [parseInt(h.slice(1, 3), 16), parseInt(h.slice(3, 5), 16), parseInt(h.slice(5, 7), 16)];
  const ca = p(a), cb = p(b);
  const c = ca.map((v, i) => Math.round(v + (cb[i] - v) * Math.max(0, Math.min(1, t))));
  return `rgb(${c[0]},${c[1]},${c[2]})`;
}
const SPECTRUM = { rg: ["#e74c3c", "#27ae60"], rb: ["#e74c3c", "#2e86de"] };
const RSSI_WEAK = -118, RSSI_STRONG = -45;
const AGE_FRESH = 0, AGE_STALE = 48 * 3600 * 1000;
"""


def _run(cells, overlay="status", spectrum="rg"):
    if not NODE:
        raise AssertionError("node not installed")
    fn = _extract_fn("cellColor")
    grid_state = json.dumps({"overlay": overlay, "spectrum": spectrum})
    code = (HARNESS
            + "let activePalette = 'default';\n"
            + f"const gridState = {grid_state};\n"
            + fn + "\n"
            + "const cells = " + json.dumps(cells) + ";\n"
            + "for (const [i,c] of cells.entries()) console.log(i + ':' + cellColor(c));")
    p = subprocess.run([NODE, "-e", code], capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise AssertionError(f"node failed: {p.stderr[-500:]}")
    return {ln.split(":")[0]: ln.split(":")[1] for ln in p.stdout.strip().splitlines()}


def test_status_overlay_is_the_served_status():
    """Default overlay: tile color == palette status color. No client-leg
    override — a DROP cell with heard/acked flags is RED (top recorded dot
    decides, the server ladder is monotone). One source of truth."""
    out = _run([
        {"status": 0, "acked": True, "heard": True},   # poll-timeout+heard → RED (was purple: the split bug)
        {"status": 0},                                   # DROP → RED
        {"status": 6, "acked": False, "heard": True},  # DISC → PURPLE
        {"status": 5},                                   # RX → CYAN
        {"status": 1},                                   # BIDIR → GREEN
        {"status": 8},                                   # TEAL
        {"status": 9},                                   # YELLOW
        {"status": 2},                                   # TX → orange
        {"status": 3},                                   # DEAD → grey
    ])
    assert out["0"] == "#bd2130", "heard/acked flags must NOT override the served DROP"
    assert out["1"] == "#bd2130"
    assert out["2"] == "#6f42c1", "DISC serves purple (matching the dots)"
    assert out["3"] == "#17a2b8"
    assert out["4"] == "#1e7e34"
    assert out["5"] == "#0d9488"
    assert out["6"] == "#fadb14"
    assert out["7"] == "#fd7e14"
    assert out["8"] == "#6c757d"


def test_confirmation_color_is_gone():
    """The second source of truth must not come back (a comment may mention it;
    the function itself must not exist)."""
    src = APP_JS.read_text(encoding="utf-8")
    assert "function confirmationColor" not in src


def test_continuous_overlays_still_override():
    """effective/signal keep their continuous colors; without data they fall
    back to the status palette."""
    out_eff = _run([{"status": 0, "quality": 3}, {"status": 0}], overlay="effective")
    assert out_eff["0"].startswith("rgb(")          # quality 3 → strong end of spectrum
    assert out_eff["0"] != "#bd2130"
    out_sig = _run([{"status": 0, "max_rssi": -50}, {"status": 0}], overlay="signal")
    assert out_sig["0"].startswith("rgb(")
    assert out_sig["1"] == "#bd2130"                 # no rssi data → status palette
