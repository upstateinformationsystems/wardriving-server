# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Link budget + Fresnel verdict (kanban t_fa2b030d).

Three layers, mirroring the feature:
  1. Pure math in wardriving/linkbudget.py — FSPL pins are CLOSED-FORM
     expected values computed IN-TEST via math.log10 (never a copied
     constant), asserted to 1e-6; RX/margin/wavelength/first-Fresnel/
     clearance-clamping/verdict boundaries exact (0.6 -> clear, just under
     -> marginal, <0 -> obstructed).
  2. The /api/los endpoint with the elevation fetcher monkeypatched (house
     pattern, cf. tests/test_los.py) — NEVER the Open-Elevation network:
     additive-only shape (every pre-existing key intact + obstruction_m per
     sample), verdict/pct_clear/worst_margin semantics unchanged, ha/hb
     flow-through the client height form rides.
  3. The client layer (app.js / index.html) — losFsplDb & friends extracted
     into node (house pattern, cf. tests/test_gaps.py; all PURE — they read
     no module-level vars — so no harness preamble is needed) pinned against
     the SAME hand-computed values as layer 1, plus wiring greps for the
     9-field form, in-memory recompute (input -> losRenderBudget, no fetch),
     height-change refetch (change -> losRefetchProfile -> losRunCheck), and
     the version bump.
"""
import json
import math
import pathlib
import re
import shutil
import subprocess

import pytest

from wardriving.linkbudget import (
    CLEAR_FRESNEL_FRAC,
    FSPL_K,
    MARGINAL_FRESNEL_FRAC,
    SPEED_OF_LIGHT,
    clearance_fraction,
    first_fresnel_radius_m,
    fspl_db,
    margin_db,
    rx_power_dbm,
    verdict_from_clearance,
    wavelength_m,
)

ROOT = pathlib.Path(__file__).resolve().parents[1]
CLIENT = ROOT / "wardriving" / "static" / "client"
APP_JS = (CLIENT / "app.js").read_text(encoding="utf-8")
HTML = (CLIENT / "index.html").read_text(encoding="utf-8")
NODE = shutil.which("node")

# The three hand-picked FSPL pins from the task: (d_km, f_MHz).
FSPL_CASES = [(1.0, 915.0), (10.0, 2400.0), (25.0, 433.0)]


def _expected_fspl(d_km, f_mhz):
    """Closed-form FSPL computed IN-TEST (the pin is the formula, not a copy)."""
    return 20.0 * math.log10(d_km) + 20.0 * math.log10(f_mhz) + 32.45


# ---------------------------------------------------------- 1 · pure math

def test_fspl_pins_hand_computed():
    for d, f in FSPL_CASES:
        assert abs(fspl_db(d, f) - _expected_fspl(d, f)) < 1e-6
    assert FSPL_K == 32.45
    assert SPEED_OF_LIGHT == 299792458.0


def test_rx_power_and_margin_signs():
    # 30 dBm TX, +6/-1 TX, +6/-1 RX, 100 dB FSPL -> 30+6-1+6-1-100 = -60 dBm
    rx = rx_power_dbm(30, 6, 1, 6, 1, 100.0)
    assert abs(rx - (-60.0)) < 1e-9
    # margin sign is reported SEPARATELY from the terrain verdict: a
    # terrain-clear link can still be budget-short.
    assert margin_db(-60.0, -100.0) == 40.0
    assert margin_db(-120.0, -100.0) == -20.0
    short = margin_db(rx_power_dbm(0, 0, 0, 0, 0, _expected_fspl(10.0, 915.0)), -100.0)
    assert verdict_from_clearance(1.0) == "clear"   # clear terrain …
    assert short < 0                                 # … yet short budget


def test_wavelength_pins():
    assert abs(wavelength_m(915.0) - 299792458.0 / 915e6) < 1e-12
    assert abs(wavelength_m(100.0) - 2.99792458) < 1e-12


def test_first_fresnel_radius_pins():
    # lambda=0.3 m, d1=1000, D=4000 -> sqrt(0.3*1000*3000/4000) = sqrt(225) = 15
    assert abs(first_fresnel_radius_m(0.3, 1000.0, 4000.0) - 15.0) < 1e-12
    # pinches to zero at both ends; d1 clamped into [0, D]; D<=0 -> 0
    assert first_fresnel_radius_m(0.3, 0.0, 4000.0) == 0.0
    assert first_fresnel_radius_m(0.3, 4000.0, 4000.0) == 0.0
    assert first_fresnel_radius_m(0.3, -5.0, 4000.0) == 0.0
    assert first_fresnel_radius_m(0.3, 5000.0, 4000.0) == 0.0
    assert first_fresnel_radius_m(0.3, 100.0, 0.0) == 0.0
    assert first_fresnel_radius_m(0.3, 100.0, -1.0) == 0.0


def test_clearance_fraction_clamping():
    assert clearance_fraction(0.0, 10.0) == 1.0               # terrain on the line
    assert clearance_fraction(-50.0, 10.0) == 1.0              # well below -> capped
    assert abs(clearance_fraction(5.0, 10.0) - 0.5) < 1e-12
    assert clearance_fraction(10.0, 10.0) == 0.0               # zone edge exactly
    assert abs(clearance_fraction(25.0, 10.0) - (-1.5)) < 1e-12  # unbounded below
    # pinched endpoints (r1 = 0): not blocking -> 1, blocking -> 0
    assert clearance_fraction(-1.0, 0.0) == 1.0
    assert clearance_fraction(1.0, 0.0) == 0.0


def test_verdict_threshold_boundaries():
    assert CLEAR_FRESNEL_FRAC == 0.6
    assert MARGINAL_FRESNEL_FRAC == 0.0
    assert verdict_from_clearance(0.6) == "clear"            # exactly 0.6 -> Clear
    assert verdict_from_clearance(1.0) == "clear"
    assert verdict_from_clearance(0.5999999) == "marginal"   # just under -> Marginal
    assert verdict_from_clearance(0.0) == "marginal"         # terrain on the line
    assert verdict_from_clearance(-1e-9) == "obstructed"     # breaks the LOS line


# ------------------------------------------------------- 2 · /api/los shape

@pytest.fixture
def flat_fetch(monkeypatch):
    """House pattern (cf. tests/test_los.py): NEVER touch Open-Elevation."""
    monkeypatch.setattr("wardriving.los._fetch_elevations",
                        lambda pts, timeout=10.0: [100.0] * len(pts))


def test_endpoint_additive_obstruction_m(client, flat_fetch):
    r = client.get("/api/los?pts=43.0,-78.9;43.05,-78.9&samples=16")
    assert r.status_code == 200
    j = r.get_json()
    # every pre-existing top-level key still present (additive-only)
    for k in ("ok", "total_distance_m", "tx_height_masl", "rx_height_masl",
              "samples", "blocked_samples", "pct_clear", "verdict",
              "worst_margin_m", "profile"):
        assert k in j, k
    assert j["ok"] is True and j["verdict"] == "clear" and j["pct_clear"] == 100.0
    assert len(j["profile"]) == 16
    for s in j["profile"]:
        for k in ("lat", "lon", "dist_m", "ground_m", "los_m", "clear"):
            assert k in s, k
        # ... plus exactly the one new additive key, nothing else
        assert set(s) == {"lat", "lon", "dist_m", "ground_m", "los_m",
                          "clear", "obstruction_m"}
        # flat 100 m plain, antennas at +2 m -> LOS line 102, obstruction -2
        assert abs(s["obstruction_m"] - (-2.0)) < 1e-9
        assert s["clear"] is True


def test_endpoint_verdict_semantics_unchanged(client, monkeypatch):
    def hilly(pts, timeout=10.0):
        return [300.0 if 42.97 < p["lat"] < 43.03 else 100.0 for p in pts]
    monkeypatch.setattr("wardriving.los._fetch_elevations", hilly)
    j = client.get("/api/los?pts=42.95,-78.9;43.05,-78.9&samples=48").get_json()
    assert j["ok"] is True
    # legacy verdict/pct/worst-margin semantics untouched ...
    assert j["verdict"] == "obstructed"
    assert j["blocked_samples"] > 0
    assert j["worst_margin_m"] < 0
    # ... and obstruction_m carries the SAME sign convention end-to-end:
    # positive = terrain above the LOS line = blocking.
    obs = [s["obstruction_m"] for s in j["profile"]]
    assert max(obs) > 100.0     # the 300 m ridge vs a ~102 m line
    assert min(obs) < 0          # the 100 m plains at the ends


def test_endpoint_height_params_flow_through(client, flat_fetch):
    # the client height form rides the pre-existing ha/hb params
    j = client.get("/api/los?pts=43.0,-78.9;43.05,-78.9&samples=8&ha=10&hb=5").get_json()
    assert abs(j["tx_height_masl"] - 110.0) < 1e-9
    assert abs(j["rx_height_masl"] - 105.0) < 1e-9
    assert abs(j["profile"][0]["obstruction_m"] - (-10.0)) < 1e-9  # 100 - 110


def test_endpoint_bad_points_still_400(client):
    r = client.get("/api/los?pts=notnumbers")
    assert r.status_code == 400
    assert r.get_json()["error"] == "bad_points"


# ---------------------------------------------------------- 3 · client layer

def _extract_fn(src: str, name: str) -> str:
    """Brace-match a top-level `function <name>(...) {...}` out of app.js
    (house pattern, cf. tests/test_gaps.py)."""
    i = src.index(f"function {name}")
    j = src.index("{", i)
    depth = 0
    for k in range(j, len(src)):
        c = src[k]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return src[i:k + 1]
    raise AssertionError(f"unbalanced braces in function {name}")


def _run_node(script: str):
    assert NODE, "node not on PATH (client JS harness tests need it)"
    p = subprocess.run([NODE, "--input-type=module", "-e", script],
                       capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, f"node failed: {p.stderr[-800:]}"
    return json.loads(p.stdout)


_LOS_PURE = ("losFsplDb", "losWavelengthM", "losRxDbm", "losMarginDb",
             "losFirstFresnelM", "losClearanceFrac", "losVerdictFromClearance",
             "losPillHTML", "losComputeBudget")


@pytest.mark.skipif(NODE is None, reason="node not available")
def test_client_fspl_pins_match_python():
    out = _run_node("\n".join(_extract_fn(APP_JS, n) for n in _LOS_PURE) + f"""
const cases = {json.dumps(FSPL_CASES)};
console.log(JSON.stringify(cases.map(([d, f]) => losFsplDb(d, f))));
""")
    for got, (d, f) in zip(out, FSPL_CASES):
        assert abs(got - _expected_fspl(d, f)) < 1e-6


@pytest.mark.skipif(NODE is None, reason="node not available")
def test_client_verdict_boundaries():
    out = _run_node("\n".join(_extract_fn(APP_JS, n) for n in _LOS_PURE) + """
console.log(JSON.stringify([
  losVerdictFromClearance(0.6), losVerdictFromClearance(0.5999999),
  losVerdictFromClearance(0.0), losVerdictFromClearance(-1e-9),
  losClearanceFrac(-50, 10), losClearanceFrac(10, 10), losClearanceFrac(25, 10),
  losClearanceFrac(-1, 0), losClearanceFrac(1, 0),
  losFirstFresnelM(0.3, 1000, 4000), losFirstFresnelM(0.3, 0, 4000),
  losWavelengthM(100),
]));
""")
    assert out[0] == "clear"           # exactly 0.6 -> Clear (boundary pinned)
    assert out[1] == "marginal"        # just under -> Marginal
    assert out[2] == "marginal"        # 0 -> Marginal
    assert out[3] == "obstructed"      # < 0 -> Obstructed
    assert out[4] == 1 and out[5] == 0 and abs(out[6] + 1.5) < 1e-12
    assert out[7] == 1 and out[8] == 0
    assert abs(out[9] - 15.0) < 1e-12 and out[10] == 0
    assert abs(out[11] - 2.99792458) < 1e-12


@pytest.mark.skipif(NODE is None, reason="node not available")
def test_client_compute_budget_end_to_end():
    lam = 299792458.0 / 915e6
    fspl_exp = _expected_fspl(10.0, 915.0)
    rx_exp = 30 + 6 - 1 + 6 - 1 - fspl_exp
    r1_mid = math.sqrt(lam * 5000 * 5000 / 10000)
    clear_mid = 1 - 48.0 / r1_mid
    profile = {"ok": True, "total_distance_m": 10000.0, "profile": [
        {"dist_m": 0.0, "ground_m": 100.0, "los_m": 102.0, "obstruction_m": -2.0},
        {"dist_m": 5000.0, "ground_m": 150.0, "los_m": 102.0, "obstruction_m": 48.0},
        {"dist_m": 10000.0, "ground_m": 100.0, "los_m": 102.0, "obstruction_m": -2.0},
    ]}
    budget = {"txDbm": 30, "txGain": 6, "txCable": 1, "rxGain": 6,
              "rxCable": 1, "rxSens": -110, "fMhz": 915}
    out = _run_node("\n".join(_extract_fn(APP_JS, n) for n in _LOS_PURE) + f"""
const profile = {json.dumps(profile)};
const budget = {json.dumps(budget)};
const r = losComputeBudget(profile, budget);
// fallback: the same profile WITHOUT the additive obstruction_m (pre-restart
// dev server) must compute ground_m - los_m and agree
const legacy = JSON.parse(JSON.stringify(profile));
for (const s of legacy.profile) delete s.obstruction_m;
const r2 = losComputeBudget(legacy, budget);
console.log(JSON.stringify({{
  r: r, r2: r2,
  nulls: [losComputeBudget(null, budget),
          losComputeBudget({{ok: false}}, budget),
          losComputeBudget({{ok: true, total_distance_m: 0, profile: []}}, budget)],
}}));
""")
    r = out["r"]
    assert abs(r["fsplDb"] - fspl_exp) < 1e-6
    assert abs(r["rxDbm"] - rx_exp) < 1e-6
    assert abs(r["marginDb"] - (rx_exp + 110)) < 1e-6
    assert abs(r["minClearance"] - clear_mid) < 1e-9
    assert r["verdict"] == "obstructed"   # 48 m into a ~28.6 m radius zone
    assert len(r["samples"]) == 3
    assert abs(out["r2"]["minClearance"] - r["minClearance"]) < 1e-12
    assert out["r2"]["verdict"] == r["verdict"]
    assert out["nulls"] == [None, None, None]


@pytest.mark.skipif(NODE is None, reason="node not available")
def test_client_pill_html():
    out = _run_node(_extract_fn(APP_JS, "losPillHTML") + """
console.log(JSON.stringify([
  losPillHTML("clear"), losPillHTML("marginal"), losPillHTML("obstructed"),
  losPillHTML(undefined),
]));
""")
    assert "#4ade80" in out[0] and "CLEAR" in out[0]
    assert "#facc15" in out[1] and "MARGINAL" in out[1]
    assert "#f87171" in out[2] and "OBSTRUCTED" in out[2]
    assert "<span" in out[3]   # unknown verdict degrades, never throws


def test_client_budget_form_wiring():
    # the 9 editable fields: 7 RF (in-memory recompute) + 2 antenna heights
    # (the only refetch trigger — they ride the pre-existing ha/hb params)
    for fid in ("losBTxDbm", "losBTxGain", "losBTxCable", "losBRxGain",
                "losBRxCable", "losBRxSens", "losBFreq", "losBHtA", "losBHtB"):
        assert f'id="{fid}"' in HTML, fid
    assert 'id="losBudgetMsg"' in HTML
    assert 'class="losb-grid"' in HTML
    # RF fields: input -> losRenderBudget, and the render path contains NO
    # fetch (in-memory recompute — zero terrain refetch on budget edits)
    assert 'addEventListener("input", losRenderBudget)' in APP_JS
    assert "fetch(" not in _extract_fn(APP_JS, "losRenderBudget")
    # heights: change -> losRefetchProfile -> losRunCheck (the one refetch path)
    assert 'addEventListener("change", losRefetchProfile)' in APP_JS
    refetch = _extract_fn(APP_JS, "losRefetchProfile")
    assert "losRunCheck(losLastPts)" in refetch
    assert "fetch(" not in refetch
    # the profile + points are cached from the picker for the recompute
    assert "losLastProfile = j.ok ? j : null;" in APP_JS
    assert "losLastPts = pts;" in APP_JS
    # the ha/hb refetch params are actually sent
    assert "&ha=${" in APP_JS and "&hb=${" in APP_JS
    # existing LOS line drawing untouched (verdict-colored, UNDER the dots)
    assert 'id: "los-line"' in APP_JS
    assert '"client-positions-fill"' in APP_JS


def test_client_version_bumped():
    # house rule: ANY client asset change bumps the service-worker cache key
    m = re.search(r'CLIENT_VERSION\s*=\s*"(\d+)"',
                  (CLIENT / "version.js").read_text(encoding="utf-8"))
    assert m and int(m.group(1)) >= 180, "version.js must be bumped for client changes"