# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Survey-mode contract: only Active / Passive are real modes, and "Ping now"
is a universal one-shot manual probe available in ANY mode.

User-reported (2026-10-03): "Ping now button works when using passive. I see
no difference from user point of view." Root cause: passive only disabled the
AUTO interval timer; the Ping now button was always wired and always transmits,
so passive and the old "Manual" mode were functionally identical, and passive's
"(RX only)" label was misleading because the button still TX'd.

Decision (user): keep the button as a universal manual override; drop "Manual"
as a separate mode. Modes become Active / Passive only; pinging on command is
always available, only the auto interval is a mode.

This test pins the contract:
1. setSurveyMode accepts only active|passive; anything else (e.g. legacy
   "manual") falls back to active.
2. A legacy persisted "manual" value migrates to active on load.
3. passive arms no auto timer; active does.
4. manualPing() (the Ping now button) transmits regardless of mode — passive
   still lets you force a one-shot probe.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "app.js"
NODE = shutil.which("node")
SURVEY_KEY = "wardriving-surveymode"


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


def _run(script, persisted_mode="active"):
    """Run a node harness with the survey engine's real functions extracted from
    app.js, a controllable localStorage stub, and app.js's own survey literal
    shape, so load-time migration and setSurveyMode behave as shipped."""
    seed = ""
    if persisted_mode is not None:
        seed = f"__store[{SURVEY_KEY!r}] = {persisted_mode!r};\n"
    body = (
        "const __store = {};\n"
        "const localStorage = {\n"
        "  getItem: (k) => (k in __store ? __store[k] : null),\n"
        "  setItem: (k, v) => { __store[k] = String(v); },\n"
        "  removeItem: (k) => { delete __store[k]; },\n"
        "};\n"
        f"const SURVEY_KEY = {SURVEY_KEY!r};\n"
        + seed
        + "const survey = {\n"
        "  mode: ['active', 'passive'].includes(localStorage.getItem(SURVEY_KEY))\n"
        "    ? localStorage.getItem(SURVEY_KEY) : 'active',\n"
        "  intervalMs: 20000, timer: null, nextDue: 0 };\n"
        "let _surveyPing = null;\n"
        "let setRadioStatus = null;\n"
        "function updateSurveyUI() {}\n"
        "function updateSurveyCountdown() {}\n"
        "function clientLog() {}\n"
    )
    fns = "\n".join(_extract_fn(n) for n in
                    ["surveyStop", "surveyArm", "setSurveyMode", "manualPing"])
    p = subprocess.run([NODE, "--input-type=module", "-e", body + fns + "\n" + script],
                       capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise AssertionError(f"node failed: {p.stderr[-800:]}")
    return p.stdout.strip()


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_node_available():
    assert NODE


def test_set_mode_rejects_unknown_falls_back_active():
    # No "manual" mode anymore: an unknown mode defaults to active.
    out = _run("setSurveyMode('manual'); console.log('mode=' + survey.mode);")
    assert "mode=active" in out, f"unknown mode must fall back to active: {out}"


def test_legacy_persisted_manual_migrates_to_active():
    # A previously-saved "manual" value must not leave the mode stuck/invalid.
    out = _run("console.log('mode=' + survey.mode);", persisted_mode="manual")
    assert "mode=active" in out, f"legacy persisted 'manual' must migrate to active: {out}"


def test_passive_arms_no_auto_timer():
    out = _run("setSurveyMode('passive'); "
               "console.log('mode=' + survey.mode + ' timer=' + (survey.timer !== null) "
               "+ ' nextDue=' + survey.nextDue);")
    assert "mode=passive" in out and "timer=false" in out and "nextDue=0" in out, \
        f"passive must not arm an auto timer: {out}"


def test_active_arms_timer_when_connected():
    out = _run(
        "_surveyPing = () => {}; setSurveyMode('active');\n"
        "console.log('mode=' + survey.mode + ' timer=' + (survey.timer !== null) "
        "+ ' nextDue=' + (survey.nextDue > 0));\n"
        "process.exit(0);"   # node stays alive while the interval timer is armed
    )
    assert "mode=active" in out and "timer=true" in out and "nextDue=true" in out, \
        f"active must arm the auto timer when connected: {out}"


def test_ping_now_works_in_passive_universal_override():
    # The whole point of the decision: passive still lets you force a one-shot
    # probe via the Ping now button — passive only disables the AUTO interval.
    out = _run(
        "let pings = 0; _surveyPing = () => { pings++; };\n"
        "setSurveyMode('passive');\n"
        "manualPing();\n"
        "console.log('mode=' + survey.mode + ' pings=' + pings);"
    )
    assert "mode=passive" in out and "pings=1" in out, \
        f"Ping now must transmit in passive mode: {out}"


def test_manual_ping_preserves_active_polling():
    # Bug (user-reported): in Active mode, pressing "Ping now" called
    # manualPing() -> surveyStop(), which cleared the auto-poll interval timer,
    # so no new dots appeared until the mode was toggled again. A manual ping is
    # one-shot for the RADIO but must NOT disable the ACTIVE poll: it re-arms
    # the interval (the seconds countdown restarts from the poll interval start).
    out = _run(
        "let pings = 0; _surveyPing = () => { pings++; };\n"
        "setSurveyMode('active');\n"
        "const armedBefore = survey.timer !== null;\n"
        "manualPing();\n"
        "console.log('mode=' + survey.mode + ' pings=' + pings\n"
        "  + ' armedBefore=' + armedBefore + ' armedAfter=' + (survey.timer !== null)\n"
        "  + ' nextDue=' + (survey.nextDue > 0));\n"
        "process.exit(0);"   # node stays alive while the interval timer is armed
    )
    assert ("mode=active" in out and "pings=1" in out
            and "armedBefore=true" in out and "armedAfter=true" in out
            and "nextDue=true" in out), \
        f"manual ping must preserve active polling: {out}"


def test_manual_ping_in_passive_arms_no_timer():
    # In Passive there is no auto timer; a manual ping must still transmit once
    # and must not silently arm an interval (that would resurrect auto-TX).
    out = _run(
        "let pings = 0; _surveyPing = () => { pings++; };\n"
        "setSurveyMode('passive');\n"
        "manualPing();\n"
        "console.log('mode=' + survey.mode + ' pings=' + pings\n"
        "  + ' timer=' + (survey.timer !== null) + ' nextDue=' + survey.nextDue);\n"
        "process.exit(0);"
    )
    assert "mode=passive" in out and "pings=1" in out and "timer=false" in out, \
        f"manual ping in passive must transmit once and arm no timer: {out}"
