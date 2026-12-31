# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Graceful background recovery (Option A) for the survey TX engine.

Platform fact (do not fight it): a backgrounded browser tab CANNOT keep a BLE or
serial link alive — Web Bluetooth drops GATT on tab-hide and JS timers freeze.
So the client does not try to persist the link; it recovers gracefully:

1. On visibilitychange -> hidden: stop the auto survey interval and mark the
   link state "paused (backgrounded)" instead of the now-stale "Connected".
2. On -> visible: probe the link and resume the SAME cached handle
   (radioClient.resume()); only a dead handle forces a user re-prompt. Re-arm
   the auto interval only when ACTIVE mode is on.
3. Never fire-hose the missed cycles on resume: at most ONE catch-up ping.

This test pins that contract by extracting the REAL functions from app.js and
driving them under node with stubbed DOM/localStorage/radio globals — the same
_extract_fn harness shape as tests/test_survey_arm.py and test_survey_modes.py.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "app.js"
NODE = shutil.which("node")

# Functions whose real bodies must exist in app.js for this contract to hold.
_FNS = [
    "surveyStop",
    "surveyArm",
    "pauseLinkForBackground",
    "resumeLinkFromBackground",
    "surveyPingNow",
    "onVisibilityChange",
]


def _extract_fn(name):
    src = APP_JS.read_text(encoding="utf-8")
    start = src.index(f"function {name}")
    # Keep a leading `async ` — the function may be a promise-returning one
    # (e.g. resumeLinkFromBackground) and node rejects `await` without it.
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


def _run(script, mode="active"):
    """Run a node harness with the survey + background-recovery functions pulled
    from app.js, app.js's own `survey` literal shape, a controllable DOM
    (document.hidden), and a radioClient stub the test can reconfigure."""
    body = (
        "const __status = { text: null, cls: null };\n"
        "const document = { hidden: false };\n"
        "function setRadioStatus(t, c) { __status.text = t; __status.cls = c; }\n"
        "function updateSurveyUI() {}\n"
        "function updateSurveyCountdown() {}\n"
        "function clientLog() {}\n"
        "let _surveyPing = null;\n"
        "let radioClient = null;\n"
        "let _linkPaused = false;\n"
        "let _resumeInFlight = false;\n"
        f"const survey = {{ mode: {mode!r}, intervalMs: 20000, timer: null, nextDue: 0 }};\n"
    )
    fns = "\n".join(_extract_fn(n) for n in _FNS)
    p = subprocess.run(
        [NODE, "--input-type=module", "-e", body + fns + "\n" + script],
        capture_output=True, text=True, timeout=30,
    )
    if p.returncode != 0:
        raise AssertionError(f"node failed: {p.stderr[-800:]}")
    return p.stdout.strip()


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_node_available():
    assert NODE


def test_hidden_pauses_link_and_stops_timer():
    """Hide -> stop the frozen survey interval + countdown and show 'paused'."""
    out = _run(r"""
let pings = 0;
_surveyPing = () => { pings++; };
radioClient = { isConnected: true, transport: 'ble', resume: async () => true };
surveyArm();                       // arm the active auto-poll interval
const armed = survey.timer !== null;
document.hidden = true;
onVisibilityChange();              // REAL visibility handler routes to pause
console.log("armed=" + armed + " timer=" + (survey.timer !== null)
  + " nextDue=" + survey.nextDue + " status=" + __status.text
  + " cls=" + __status.cls + " pings=" + pings);
process.exit(0);
""")
    assert "armed=true" in out, f"survey should arm when connected+active: {out}"
    assert "timer=false" in out and "nextDue=0" in out, f"hide must stop the timer: {out}"
    assert "status=paused (backgrounded)" in out and "cls=wait" in out, \
        f"hide must show honest paused state: {out}"
    assert "pings=0" in out, f"hiding must not transmit: {out}"


def test_visible_resumes_cached_handle_one_catchup_and_rearms():
    """Show after a hide: resume the cached handle, send exactly ONE catch-up
    ping, re-arm the interval in ACTIVE mode, and show connected."""
    out = _run(r"""
let pings = 0, resumeCalls = 0;
_surveyPing = () => { pings++; };
radioClient = { isConnected: true, transport: 'ble',
  resume: async () => { resumeCalls++; return true; } };
surveyArm();
document.hidden = true; onVisibilityChange();
document.hidden = false;
await resumeLinkFromBackground();   // REAL recovery routine
console.log("resumeCalls=" + resumeCalls + " pings=" + pings
  + " timer=" + (survey.timer !== null) + " nextDue=" + (survey.nextDue > 0)
  + " status=" + __status.text + " cls=" + __status.cls);
process.exit(0);
""")
    assert "resumeCalls=1" in out, f"recovery must probe the cached handle: {out}"
    assert "pings=1" in out, f"resume must send AT MOST one catch-up ping: {out}"
    assert "timer=true nextDue=true" in out, f"active mode must re-arm on resume: {out}"
    assert "cls=ok" in out and "connected" in out, f"resume must show connected: {out}"


def test_passive_resume_no_rearm_no_catchup():
    """Passive mode: resume must NOT re-arm the auto interval and must NOT
    auto-transmit — passive means no automatic TX."""
    out = _run(r"""
let pings = 0, resumeCalls = 0;
_surveyPing = () => { pings++; };
radioClient = { isConnected: true, transport: 'ble',
  resume: async () => { resumeCalls++; return true; } };
document.hidden = true; onVisibilityChange();
document.hidden = false;
await resumeLinkFromBackground();
console.log("resumeCalls=" + resumeCalls + " pings=" + pings
  + " timer=" + (survey.timer !== null) + " status=" + __status.text);
process.exit(0);
""", mode="passive")
    assert "resumeCalls=1" in out, f"recovery still probes in passive: {out}"
    assert "pings=0" in out, f"passive resume must not auto-transmit: {out}"
    assert "timer=false" in out, f"passive resume must not re-arm the timer: {out}"


def test_dead_handle_stays_paused_and_asks_user():
    """A dead cached handle (resume() false) must stay paused, re-arm nothing,
    send nothing, and ask the user to tap Connect (honest state, no stale
    'Connected')."""
    out = _run(r"""
let pings = 0, resumeCalls = 0;
_surveyPing = () => { pings++; };
radioClient = { isConnected: true, transport: 'ble',
  resume: async () => { resumeCalls++; return false; } };
surveyArm();
document.hidden = true; onVisibilityChange();
document.hidden = false;
await resumeLinkFromBackground();
console.log("resumeCalls=" + resumeCalls + " pings=" + pings
  + " timer=" + (survey.timer !== null) + " status=" + __status.text
  + " cls=" + __status.cls + " paused=" + _linkPaused);
process.exit(0);
""")
    assert "resumeCalls=1" in out, f"dead handle must still attempt resume: {out}"
    assert "pings=0" in out and "timer=false" in out, \
        f"dead handle must not re-arm or transmit: {out}"
    assert "paused=true" in out and "cls=err" in out and "Connect radio" in out, \
        f"dead handle must honestly ask the user to re-prompt: {out}"


def test_resume_without_hide_is_noop():
    """Resume when nothing was paused (never backgrounded, or already resumed)
    must not probe, re-arm, or ping — the pause flag gates recovery."""
    out = _run(r"""
let pings = 0, resumeCalls = 0;
_surveyPing = () => { pings++; };
radioClient = { isConnected: true, transport: 'ble',
  resume: async () => { resumeCalls++; return true; } };
await resumeLinkFromBackground();   // never paused -> no-op
console.log("resumeCalls=" + resumeCalls + " pings=" + pings
  + " timer=" + (survey.timer !== null));
process.exit(0);
""")
    assert "resumeCalls=0" in out and "pings=0" in out and "timer=false" in out, \
        f"resume without a prior pause must be a no-op: {out}"


def test_second_resume_sends_no_extra_catchup():
    """After a successful resume the pause flag clears, so an immediately
    repeated resume must not send another catch-up ping (no storm from
    overlapping visibility events)."""
    out = _run(r"""
let pings = 0;
_surveyPing = () => { pings++; };
radioClient = { isConnected: true, transport: 'ble', resume: async () => true };
surveyArm();
document.hidden = true; onVisibilityChange();
document.hidden = false;
await resumeLinkFromBackground();
const afterFirst = pings;
await resumeLinkFromBackground();   // second resume: should do nothing
console.log("first=" + afterFirst + " afterSecond=" + pings);
process.exit(0);
""")
    assert "first=1" in out, f"first resume sends one catch-up ping: {out}"
    assert "afterSecond=1" in out, f"a repeated resume must not ping again: {out}"
