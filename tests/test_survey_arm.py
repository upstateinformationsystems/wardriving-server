# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Survey TX must not tick/countdown before a radio is connected.

User-reported (2026-09-30): "survey tx active is running and counting down
polling even before a node is connected." Two wiring defects:
1. surveyArm() was called synchronously inside beginRadioConnect, BEFORE the
   .connect() promise resolved — so clicking "Connect radio" started the active
   poll timer (and "next poll Xs" countdown) while the radio was still merely
   attempting to connect.
2. The disconnect handler never called surveyStop(), so after disconnecting the
   poll timer + countdown kept ticking.

Fix: surveyArm() runs only from the connect success handler (once isConnected),
and the disconnect handler now calls surveyStop() + updateSurveyUI(). This test
pins the surveyArm/surveyStop contract: no timer/nextDue before a ping fn
exists (i.e. before connect), and surveyStop clears both.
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
        "const survey = { mode: \"active\", intervalMs: 20000, timer: null, nextDue: 0 };\n"
        "let _surveyPing = null;   // set only on radio connect\n"
        "function updateSurveyUI() {}   // not exercised here\n"
        "function updateSurveyCountdown() {}   // not exercised here\n"
        "function clientLog() {}   // telemetry stub (surveyArm logs its arm)\n"
        + _extract_fn("surveyStop") + "\n"
        + _extract_fn("surveyArm") + "\n"
        + "globalThis.__setPing = () => { _surveyPing = () => {}; };\n"
        + script
    )
    p = subprocess.run([NODE, "--input-type=module", "-e", body],
                       capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise AssertionError(f"node failed: {p.stderr[-800:]}")
    return p.stdout.strip()


def test_survey_arm_noop_before_connect(tmp_path):
    """Before a radio connects (_surveyPing still null), surveyArm() must not
    start the active poll timer nor set a nextDue — so the countdown stays idle.
    Start a real interval? count interval runs is needed, so we detect via
    nextDue: it stays 0 (no countdown) when there's nothing to poll."""
    out = _run(r"""
surveyArm();   // pre-connect (mode active, _surveyPing null)
console.log("pre nextDue=" + survey.nextDue + " timer=" + (survey.timer !== null));
""")
    assert "pre nextDue=0 timer=false" in out, f"no poll timer/countdown pre-connect: {out}"


def test_survey_stop_clears_timer_and_countdown(tmp_path):
    """surveyStop() (called on disconnect) must clear the running poll timer AND
    reset nextDue so the 'next poll Xs' countdown disappears."""
    out = _run(r"""
__setPing();          // simulate the moment a radio connects
surveyArm();          // arms the ~20s timer, sets nextDue
const armedTimer = survey.timer !== null;
const armedDue = survey.nextDue > 0;
surveyStop();         // simulate disconnect
console.log("armed timer=" + armedTimer + " due=" + armedDue);
console.log("after timer=" + (survey.timer !== null) + " nextDue=" + survey.nextDue);
""")
    assert "armed timer=true due=true" in out, f"surveyArm should arm when connected: {out}"
    assert "after timer=false nextDue=0" in out, f"surveyStop should clear timer+countdown: {out}"


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_node_available():
    assert NODE
