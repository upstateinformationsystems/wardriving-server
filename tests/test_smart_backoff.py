# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Smart progressive backoff (client v124): the ladder, the green=BIDIR rule,
growth on a no-change cycle, reset on progress / movement, and the countdown."""

import json
import pathlib
import subprocess

APP = pathlib.Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "app.js"
SRC = APP.read_text()

FNS = ["cellRank", "backoffDelayMs", "backoffResetStep", "resetBackoff", "backoffTrack",
       "backoffStepOnPoll", "smartNextPollAt", "smartPingDecision",
       "classifySkip", "_smartPingRaw"]


def _fn(name):
    i = SRC.index("function " + name + "(")
    j = SRC.index("{", i)
    depth = 0
    for k in range(j, len(SRC)):
        if SRC[k] == "{":
            depth += 1
        elif SRC[k] == "}":
            depth -= 1
            if depth == 0:
                return SRC[i : k + 1]
    raise AssertionError("unbalanced " + name)


HARNESS = """
const CELL_RANK = { 0: 0, 3: 1, 2: 1, 6: 1, 7: 1, 5: 2, 1: 3 };
let smartBackoff = { step: 0, ax: null, ay: null, lastRank: null, lastPollRank: null };
const smartCfg = { enabled: true, intervalFloorMs: 20000, discoveryFloorMs: 60000,
                   backoffCapMs: 3600000, agingWindowMs: 1800000 };
let smartLastPingAt = 0;
let smartSessionStart = false;
const survey = { nextDue: 0 };
const logs = [];
function clientLog(t, m) { logs.push(t + ":" + m); }
let __ctx = null;
function smartCellsContext() { return __ctx; }
"""


def _run(body):
    script = HARNESS + "\n".join(_fn(n) for n in FNS) + "\n" + body
    p = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout.strip().splitlines()[-1])


def test_ladder_is_geometric_from_the_interval_floor_capped_at_60min():
    out = _run(
        "const r = [];\n"
        "for (let n = 0; n <= 6; n++) { smartBackoff.step = n; r.push(backoffDelayMs()); }\n"
        "console.log(JSON.stringify(r));\n"
    )
    assert out == [20000, 60000, 180000, 540000, 1620000, 3600000, 3600000]


def test_non_green_decisions_wait_the_backoff_but_covered_still_skips():
    out = _run(
        "const cfg = { intervalFloorMs: 20000, discoveryFloorMs: 60000, agingWindowMs: 1800000 };\n"
        "const at = (s) => smartPingDecision({ smartEnabled:true, gateBlocks:false, gridHasData:true,\n"
        "  current:null, lastPingAtMs:0, nowMs:s*1000, cfg, backoffMs:180000 }).ping;\n"
        "const covered = smartPingDecision({ smartEnabled:true, gateBlocks:false, gridHasData:true,\n"
        "  current:{green:true, greenTs:1000}, lastPingAtMs:0, nowMs:50000, cfg, backoffMs:180000 });\n"
        "const nodata = smartPingDecision({ smartEnabled:true, gateBlocks:false, gridHasData:false,\n"
        "  current:null, lastPingAtMs:0, nowMs:30000, cfg, backoffMs:180000 });\n"
        "console.log(JSON.stringify({ at:[0,20,59,179,180].map(at), covered:covered.reason, nodata:nodata.ping }));\n"
    )
    assert out["at"] == [False, False, False, False, True]   # 180s ladder, 0-179s skipped
    assert out["covered"] == "covered"
    assert out["nodata"] is False                            # 30s < 180s ladder -> wait


def test_green_is_bidir_or_teal():
    out = _run(
        "console.log(JSON.stringify([cellRank(1), cellRank(5), cellRank(2), cellRank(6), cellRank(0)]));\n"
    )
    assert out == [3, 2, 1, 1, 0]           # BIDIR=3 > RX=2 > TX/DISC=1 > DROP=0
    # green/PROVEN = BIDIR (server heard) *or* TEAL (observer-confirmed).
    # User 2026-10-11: RX (cyan) is mid-ladder only — 'heard' is not proven,
    # keep probing. Proven cells let the pinger rest (black dot).
    # Served via GREEN_SET, overridable by /api/ladder green_set — not a literal.
    assert "let GREEN_SET = { 1: 1, 8: 1 };" in SRC
    assert "const _green = !!GREEN_SET[c.status];" in SRC


def test_no_progress_cycle_grows_the_step_and_the_cap_stops_it():
    out = _run(
        "const r = [];\n"
        "backoffStepOnPoll(2); r.push(smartBackoff.step);   // first poll records baseline\n"
        "backoffStepOnPoll(2); r.push(smartBackoff.step);   // no change -> +1\n"
        "backoffStepOnPoll(2); r.push(smartBackoff.step);   // +1 again\n"
        "smartBackoff.step = 5; backoffStepOnPoll(2); r.push(smartBackoff.step);  // at 60min cap -> hold\n"
        "console.log(JSON.stringify(r));\n"
    )
    assert out == [0, 1, 2, 5]


def test_rank_progress_resets_the_step():
    out = _run(
        "smartBackoff.step = 4; smartBackoff.lastPollRank = 2;\n"
        "backoffStepOnPoll(3);\n"                        # rank rose -> progress
        "smartBackoff.step = 3; smartBackoff.ax = 5; smartBackoff.ay = 5; smartBackoff.lastRank = 1;\n"
        "backoffTrack(5, 5, 2);\n"                       # in-block rank rise -> reset
        "console.log(JSON.stringify({ poll:0, track: smartBackoff.step }));\n"
    )
    assert out["poll"] == 0
    assert out["track"] == 0


def test_leaving_the_anchored_3x3_resets_but_drift_within_it_holds():
    out = _run(
        "smartBackoff.step = 3; smartBackoff.ax = 10; smartBackoff.ay = 10;\n"
        "smartBackoff.lastRank = 1; smartBackoff.lastPollRank = 1;\n"
        "backoffTrack(11, 10, 1); const held = smartBackoff.step;   // +1 cell -> hold\n"
        "backoffTrack(12, 10, 1); const reset = smartBackoff.step;  // +2 cells -> reset\n"
        "console.log(JSON.stringify({ held, reset, anchor: [smartBackoff.ax, smartBackoff.ay] }));\n"
    )
    assert out["held"] == 3
    assert out["reset"] == 0
    assert out["anchor"] == [12, 10]


def test_countdown_reports_the_real_backoff_wait():
    out = _run(
        "__ctx = { current: null, gridHasData: true };\n"
        "smartBackoff.step = 2; smartLastPingAt = 1000000;\n"
        "const nonGreen = smartNextPollAt(1000000);\n"
        "__ctx = { current: { green: true, greenTs: 900000, rank: 3 }, gridHasData: true };\n"
        "const green = smartNextPollAt(1000000);\n"
        "console.log(JSON.stringify({ nonGreen, green }));\n"
    )
    assert out["nonGreen"] == 1000000 + 180000            # lastPing + ladder
    assert out["green"] == 900000 + 1800000               # greenTs + aging window


def test_reset_backoff_starts_the_ramp_over_at_20s():
    out = _run(
        "smartBackoff.step = 4; smartBackoff.ax = 5; smartBackoff.ay = 6;\n"
        "smartBackoff.lastPollRank = 2; smartLastPingAt = 12345;\n"
        "resetBackoff('connect');\n"
        "console.log(JSON.stringify({ step: smartBackoff.step, ax: smartBackoff.ax,\n"
        "  ay: smartBackoff.ay, lastPollRank: smartBackoff.lastPollRank,\n"
        "  lastPing: smartLastPingAt, delay: backoffDelayMs(),\n"
        "  sessionStart: smartSessionStart, log: logs[logs.length-1] }));\n"
    )
    assert out["step"] == 0
    assert out["ax"] is None and out["ay"] is None
    assert out["lastPollRank"] is None
    assert out["lastPing"] == 0
    assert out["delay"] == 20000                          # ramp restarts at the 20 s base
    assert out["sessionStart"] is True                    # ...and arms one session-start ping
    assert out["log"] == "backoff-reset:connect"


def test_ramp_resets_on_fresh_load_and_connect_but_not_on_reconnect():
    # Fresh PAGE LOAD (boot) and a FRESH DEVICE CONNECTION both restart the ramp...
    assert 'resetBackoff("boot")' in SRC
    assert 'resetBackoff("connect")' in SRC
    # ...but a mere device reconnect / background resume must NOT reset it: reconnecting
    # must not undo ramp progress already earned in a non-green area (user 2026-10-06).
    assert "resetBackoff" not in _fn("resumeLinkFromBackground")
    # smartTick passes the flag into the pure decision and clears it when it fires.
    assert "sessionStart: smartSessionStart" in SRC
    assert 'd.reason === "session-start"' in SRC
