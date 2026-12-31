# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Simulated coverage suite for the SMART_PING spec (docs/SMART_PING.md).

We cannot generate enough real mesh traffic locally to exercise the
channel-utilization gate or the green/aging cell logic, so functional coverage is
proven by SIMULATION. This module is the ACCEPTANCE MATRIX: a table-driven set of
scenarios, one+ per requirement (R1..R14), including boundary and negative cases.

Two kinds of test here:
  * META tests (run NOW, no implementation needed): they prove the matrix itself
    has NO LOGICAL GAPS — every requirement has >=1 scenario, every scenario maps
    to a known requirement, ids are unique, and rows are well-formed.
  * SCENARIO tests (skipped until the feature is implemented): each row becomes a
    named, skipped test so CI shows the coverage checklist today and turns it into
    real assertions as the smart-ping engine lands.

When the engine is implemented, replace the skipped body with a simulation driver
that (a) injects synthetic channelUtilization / airUtilTX telemetry, (b) drives a
deterministic clock (fake timers), (c) feeds a synthetic cell state, and (d)
asserts which cells ping and the transmit COUNT per window. Reuse the existing
node harness (tests/test_survey_*.py) and server simulator (tests/test_simulator.py)
— do not invent a parallel framework.
"""

import pytest

# ── Requirements (mirror docs/SMART_PING.md §2) ───────────────────────────────
REQUIREMENTS = {
    "R1": "Opportunity-driven ping: fire only for non-green or aging/incomplete-green cells",
    "R2": "Dwell exclusion: a full-green cell is skipped",
    "R3": "Discovery floor: an all-unknown area is never starved",
    "R4": "Interval floor: never ping faster than the floor",
    "R5": "Manual 'Ping now' unchanged and still re-arms the active poll",
    "R6": "Passive unchanged: no auto TX, still gathers, dots still collect",
    "R7": "Channel-utilization gate: pause auto pings at/above the threshold",
    "R8": "Hysteresis: resume only below the lower bound; no flapping",
    "R9": "Metric source: local node vs strongest-neighbour average (hops 0-7)",
    "R10": "Unknown/stale metric: defined fail-open fallback + log",
    "R11": "Tapback throttling: reduce RF Tapbacks when chUtil is high",
    "R12": "Config surface: thresholds/floors/aging configurable with defaults",
    "R13": "Observability: every skip/allow decision logs why",
    "R14": "Non-regression: fixed-interval fallback mode still available",
}

# ── Acceptance matrix: {id, req, given, when, then} ───────────────────────────
SCENARIOS = [
    # R1 — the core trigger
    {"id": "S01", "req": "R1", "given": "cell INCOMPLETE, chUtil low, floor elapsed",
         "when": "smart tick", "then": "exactly 1 ping fires"},
    {"id": "S02", "req": "R1", "given": "cell AGING GREEN (green but stale)",
         "when": "smart tick", "then": "1 refresh ping fires"},
    {"id": "S03", "req": "R1", "given": "cell FULL GREEN (fresh) and no neighbour needs refresh",
         "when": "smart tick", "then": "0 pings fire"},
    # R2 — dwell exclusion
    {"id": "S04", "req": "R2", "given": "10 consecutive ticks over a FULL GREEN cell",
         "when": "10 smart ticks", "then": "0 pings total"},
    # R3 — discovery floor
    {"id": "S05", "req": "R3", "given": "all-unknown area (nothing observed), floor elapsed",
         "when": "discovery-floor tick", "then": "exactly 1 ping fires"},
    {"id": "S06", "req": "R3", "given": "all-unknown area, discovery floor NOT elapsed",
         "when": "smart tick", "then": "0 pings fire"},
    # R4 — interval floor
    {"id": "S07", "req": "R4", "given": "needs-refresh, two ticks closer than the floor",
         "when": "two smart ticks", "then": "only the first tick pings"},
    # R5 — manual ping (delegates to the survey contract tests)
    {"id": "S08", "req": "R5", "given": "active mode, connected",
         "when": "manual Ping now", "then": "1 probe sent AND auto-poll re-armed (countdown restarts)"},
    {"id": "S09", "req": "R5", "given": "passive mode, connected",
         "when": "manual Ping now", "then": "1 probe sent, NO timer armed"},
    # R6 — passive unchanged
    {"id": "S10", "req": "R6", "given": "passive mode, N elapsed ticks",
         "when": "N smart ticks", "then": "0 auto TX; incoming dots still accumulate"},
    # R7 — chUtil gate
    {"id": "S11", "req": "R7", "given": "chUtil 10% (< pause threshold), needs-refresh",
         "when": "smart tick", "then": "ping allowed"},
    {"id": "S12", "req": "R7", "given": "chUtil exactly == pause threshold",
         "when": "smart tick", "then": "ping PAUSED (>= is inclusive)"},
    {"id": "S13", "req": "R7", "given": "chUtil 40% (above threshold)",
         "when": "smart tick", "then": "ping PAUSED, logged reason=utilization"},
    # R8 — hysteresis
    {"id": "S14", "req": "R8", "given": "paused at 30%; chUtil drops to 20% (inside band 18..25)",
         "when": "smart tick", "then": "stays PAUSED (no resume until <=18%)"},
    {"id": "S15", "req": "R8", "given": "paused; chUtil oscillates 24<->26 across ticks",
         "when": "many ticks", "then": "exactly one state transition, no flapping"},
    # R9 — metric source
    {"id": "S16", "req": "R9", "given": "source=local, local chUtil low, neighbours high",
         "when": "smart tick", "then": "uses LOCAL reading -> ping allowed"},
    {"id": "S17", "req": "R9", "given": "source=neighbours(hops=1), neighbour avg high",
         "when": "smart tick", "then": "uses NEIGHBOUR average -> ping paused"},
    # R10 — unknown/stale metric
    {"id": "S18", "req": "R10", "given": "no chUtil within staleness window",
         "when": "smart tick", "then": "fail OPEN: ping on floor + logged reason=metric-unknown"},
    # R11 — tapback throttling
    {"id": "S19", "req": "R11", "given": "chUtil high, a Tapback is queued (server/observer)",
         "when": "tapback dispatch", "then": "Tapback suppressed/deferred; position traffic unaffected"},
    {"id": "S20", "req": "R11", "given": "chUtil low, a Tapback is queued",
         "when": "tapback dispatch", "then": "Tapback sent"},
    # R12 — config
    {"id": "S21", "req": "R12", "given": "pause threshold overridden to 50%",
         "when": "chUtil 40% smart tick", "then": "ping allowed (override honoured)"},
    # R13 — observability
    {"id": "S22", "req": "R13", "given": "a paused decision",
         "when": "smart tick", "then": "a ping-skip log with reason + metric value is emitted"},
    # R14 — non-regression
    {"id": "S23", "req": "R14", "given": "mode=fixed",
         "when": "N ticks", "then": "legacy every-interval pings fire (smart trigger off)"},
    # Negative / boundary cases
    {"id": "S24", "req": "R7", "given": "metric is NaN or negative",
         "when": "smart tick", "then": "treated as unknown -> fail-open, never crashes"},
    {"id": "S25", "req": "R12", "given": "hysteresis band inverted (resume > pause)",
         "when": "config load", "then": "config REJECTED / clamped, defaults kept"},
    {"id": "S26", "req": "R4", "given": "interval floor = 0 or negative",
         "when": "config load", "then": "clamped to a safe minimum"},
    {"id": "S27", "req": "R1", "given": "empty cell set (no cells known yet)",
         "when": "smart tick", "then": "no crash; treated as unknown -> discovery-floor behaviour"},
    # Resolved open items (O1/O4/O5)
    {"id": "S28", "req": "R10", "given": "last telemetry broadcast is >30 min old (stale)",
         "when": "smart tick needs chUtil", "then": "client issues a throttled ON-DEMAND telemetry request (not permanent unknown)"},
    {"id": "S29", "req": "R11", "given": "server has NO stored chUtil (pre-O4 gap)",
         "when": "tapback dispatch", "then": "throttle degrades fail-open (sends) and reports dependency-unmet; never crashes"},
    {"id": "S30", "req": "R1", "given": "cell aging comes from ONE server freshness value",
         "when": "map fade + pinger evaluate same cell", "then": "both read identical age -> map and pinger agree"},
]

_REQ_KEYS = ("id", "req", "given", "when", "then")


# ── META tests: prove the matrix has no logical gaps (run NOW) ────────────────

def test_requirements_nonempty():
    assert REQUIREMENTS, "requirement list must not be empty"


def test_scenarios_nonempty():
    assert SCENARIOS, "scenario matrix must not be empty"


def test_scenario_rows_well_formed():
    for s in SCENARIOS:
        missing = [k for k in _REQ_KEYS if k not in s or not str(s[k]).strip()]
        assert not missing, f"scenario {s.get('id')} missing/blank fields: {missing}"


def test_scenario_ids_unique():
    ids = [s["id"] for s in SCENARIOS]
    dupes = {i for i in ids if ids.count(i) > 1}
    assert not dupes, f"duplicate scenario ids: {sorted(dupes)}"


def test_every_scenario_targets_a_known_requirement():
    unknown = sorted({s["req"] for s in SCENARIOS} - set(REQUIREMENTS))
    assert not unknown, f"scenarios target unknown requirements: {unknown}"


def test_every_requirement_has_at_least_one_scenario():
    # THE no-logical-gaps guard: no requirement may be left without a scenario.
    covered = {s["req"] for s in SCENARIOS}
    uncovered = sorted(set(REQUIREMENTS) - covered)
    assert not uncovered, f"requirements with NO scenario (coverage gap): {uncovered}"


# ── SCENARIO tests: skipped until the feature is implemented ─────────────────
# Marked `spec` so the default regression run (addopts = -m "not spec") stays a
# clean "all green, 0 skips" signal. Run them explicitly with `pytest -m spec`:
# today they are the executable acceptance checklist (30 scenarios, R1..R14);
# when the smart-ping engine lands, delete the skip() body and the marker and
# each becomes a real assertion in the default suite.

@pytest.mark.spec
@pytest.mark.parametrize("scenario", SCENARIOS, ids=[s["id"] for s in SCENARIOS])
def test_smart_ping_scenario(scenario):
    pytest.skip(
        "pending smart-ping implementation — scenario defines the acceptance "
        f"matrix: [{scenario['id']}/{scenario['req']}] given={scenario['given']!r} "
        f"when={scenario['when']!r} then={scenario['then']!r}"
    )
