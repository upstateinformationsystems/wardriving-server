# Wardriving test suites

Two logical suites, one `pytest` config (see `../pytest.ini`).

## Default regression suite — `pytest`

```bash
pytest            # or: .venv/bin/python -m pytest
```

Runs the full regression suite: **is existing behavior intact?** This is the
suite the 4 AM cron and the promote gate run. It is configured for a clean
signal:

- `pythonpath = .` — makes cross-test imports (`from tests.test_x import ...`)
  resolve at collection time (tests/ is not a package).
- `testpaths = tests` — a bare `pytest` won't try to collect
  `tools/dev_regression_test.py` (a LIVE-SERVER data-flow script needing a
  running DEV instance; run it explicitly).
- `addopts = -m "not spec"` — excludes unbuilt-feature spec scenarios (below)
  so this run stays **"all green, 0 unexpected skips."**

A healthy run ends `N passed, 3 skipped, M deselected`. The 3 remaining skips
are deliberate and tracked (not noise):

| Skip | Why | Where it's really covered |
|---|---|---|
| `test_grid_parity` | needs a full/real schema, not the unit fixture | G6 integration gate (real DB) |
| `test_observer` route-line | waits for the client `app.js` marker | auto-unskips when the client rule lands |
| `test_ladder_shipping` age-restart | awaiting Gregory's product decision | — |

## Spec suite — `pytest -m spec`

```bash
pytest -m spec    # the written acceptance specs for UNBUILT features
```

Tests marked `@pytest.mark.spec` are **executable acceptance specifications**
for features that are not implemented yet (test-driven "red" phase). They are
excluded from the default run so it stays clean, and run on their own here.

Today this is the **smart-ping acceptance matrix** (`test_smart_ping_sim.py`):
30 scenarios (S01–S30) mapping `given/when/then` to requirements R1–R14, plus
boundary/negative cases. They `pytest.skip()` with the full scenario text today;
the value is the checklist, not a pass/fail.

**When a feature lands:** delete its `pytest.skip()` body, replace it with the
real simulation/assertion driver, and remove the `@pytest.mark.spec` marker —
the test then runs (and gates) in the default suite.

The smart-ping module also has 6 **meta-tests** that run in the DEFAULT suite
(unmarked): they prove the acceptance matrix has no logical gaps (every
requirement has ≥1 scenario, every scenario maps to a known requirement, ids
unique, rows well-formed). Those guards catch spec regressions now, before any
implementation exists.