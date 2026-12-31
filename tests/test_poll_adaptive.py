# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""P8 adaptive polling (client v140): foreground cadence kept, hidden tab
throttled to >=60 s per feed, wall-clock gate ignores throttled-timer slack.

Harness runs the extracted makeAdaptive in node (same pattern as
test_smart_backoff.py): drive the tick with a fake clock, count real runs.
"""
import itertools
import json
import pathlib
import subprocess

APP = pathlib.Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "app.js"
SRC = APP.read_text()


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
function __noop() {}
const log = [];
const tick = makeAdaptive(() => log.push(clock), 10000, 60000, () => hidden, () => clock);
let clock = 0;
let hidden = false;
"""


def _run(body: str) -> list:
    """Run makeAdaptive extracted from app.js in node, return the call log."""
    script = _fn("makeAdaptive") + "\n" + HARNESS + body + "\nconsole.log(JSON.stringify(log));\n"
    r = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, f"node failed: {r.stderr}"
    return json.loads(r.stdout.strip())


def test_foreground_fires_every_tick():
    # 10 s ticks, always visible -> every tick fires (old cadence kept)
    out = _run("""
for (let t = 10000; t <= 60000; t += 10000) { clock = t; tick(); }
""")
    assert out == [10000, 20000, 30000, 40000, 50000, 60000]


def test_hidden_throttles_to_60s():
    # tab hidden the whole time with 10 s ticks -> at most one run per 60 s
    out = _run("""
for (let t = 10000; t <= 180000; t += 10000) {
  hidden = true;
  clock = t;
  tick();
}
""")
    assert out == [60000, 120000, 180000]          # 18 ticks -> 3 runs
    gaps = [b - a for a, b in itertools.pairwise(out)]
    assert all(g >= 60000 for g in gaps)


def test_foreground_after_hidden_catches_up():
    # 60 s in background (1 run), then visible again -> next tick fires at once
    out = _run("""
for (let t = 10000; t <= 60000; t += 10000) { hidden = true; clock = t; tick(); }
hidden = false; clock = 70000; tick();               // back in foreground
clock = 80000; tick();                                // next fast tick fires (>=10s elapsed)
clock = 80001; tick();                                // too early -> suppressed
""")
    assert out == [60000, 70000, 80000]


def test_throttled_timer_slack_ignored():
    # browser fires a background timer EARLY (only 5 s of real time passed)
    # -> gate must not run the fetch twice in quick succession
    out = _run("""
clock = 10000; tick();            // fires (first)
clock = 15000; tick();            // throttled early wake -> suppressed
clock = 70000; tick();            // fires (>= 60 s passed, hidden)
""")
    assert out == [10000, 70000]


def test_three_feeds_wired_adaptive():
    # every periodic fetch in the app goes through the gate (no bare setInterval
    # of a fetch remains), and the visibility refresh is wired
    import re
    live = SRC[SRC.index("connectWs();"):]
    bare = re.findall(r"setInterval\(\s*\(\)\s*=>\s*(refreshGrid|refreshNodes|checkHealth)", SRC)
    assert bare == []
    assert SRC.count("setInterval(makeAdaptive") == 3
    assert 'document.addEventListener("visibilitychange"' in live
    assert "refreshGrid(); refreshNodes(); checkHealth();" in live
