# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""RF link budget + first-Fresnel clearance math (kanban t_fa2b030d).

Pure functions and named constants — the reference implementation the PWA
mirrors client-side (losFsplDb & friends in app.js). tests/test_linkbudget.py
pins BOTH against the same hand-computed values, so the two can never drift.

MeshMonitor-parity verdict: Clear / Marginal / Obstructed on the fraction of
the first Fresnel zone that stays clear, with the 60%-of-first-Fresnel-zone
acceptance criterion as the documented default (the task body pins no tighter
thresholds). The link margin sign is reported SEPARATELY from the verdict: a
link can be terrain-clear but budget-short.

Conventions
-----------
- FSPL_dB   = 20*log10(d_km) + 20*log10(f_MHz) + 32.45
- RX_dBm    = TX_dBm + TX_gain_dBi - TX_cable_loss_dB
              + RX_gain_dBi - RX_cable_loss_dB - FSPL_dB
- margin_dB = RX_dBm - RX_sensitivity_dBm
- lambda_m  = 299792458 / (f_MHz * 1e6)
- first-Fresnel radius at d1 metres from the TX over a total path D:
      r1_m = sqrt(lambda_m * d1 * (D - d1) / D)
  d1 is clamped into [0, D]; the zone pinches to zero at both ends.
- per-sample obstruction = terrain_elev - los_line_elev, measured against the
  LOS line the /api/los profile already returns (los_m). The profile's line is
  the house reference (a straight chord between the two antenna heights in
  sample-elevation space); per the task's "reuse, don't reinvent" constraint
  no separate earth-bulge/curvature model is added here — that would change
  the existing verdict/pct_clear/worst_margin_m semantics. Positive
  obstruction = terrain ABOVE the line = blocking.
- clearance_frac = 1 - obstruction / r1, clamped as documented on
  clearance_fraction().
- verdict: min clearance >= 0.6 -> "clear"; 0 <= c < 0.6 -> "marginal";
  c < 0 -> "obstructed" (terrain breaking the LOS line).
"""
import math

FSPL_K = 32.45                 # dB constant in the free-space path-loss formula
SPEED_OF_LIGHT = 299792458.0   # m/s (exact)
CLEAR_FRESNEL_FRAC = 0.6       # >= 60% of the first Fresnel zone clear -> Clear
MARGINAL_FRESNEL_FRAC = 0.0    # >= 0% (terrain at/below the line) -> Marginal


def fspl_db(d_km: float, f_mhz: float) -> float:
    """Free-space path loss in dB. Requires d_km > 0 and f_mhz > 0."""
    return 20.0 * math.log10(d_km) + 20.0 * math.log10(f_mhz) + FSPL_K


def rx_power_dbm(tx_dbm: float, tx_gain_dbi: float, tx_cable_loss_db: float,
                 rx_gain_dbi: float, rx_cable_loss_db: float,
                 fspl: float) -> float:
    """Received power in dBm at the RX input."""
    return (tx_dbm + tx_gain_dbi - tx_cable_loss_db
            + rx_gain_dbi - rx_cable_loss_db - fspl)


def margin_db(rx_dbm: float, rx_sensitivity_dbm: float) -> float:
    """Link margin in dB — reported SEPARATELY from the terrain verdict."""
    return rx_dbm - rx_sensitivity_dbm


def wavelength_m(f_mhz: float) -> float:
    """Wavelength in metres for a frequency given in MHz."""
    return SPEED_OF_LIGHT / (f_mhz * 1e6)


def first_fresnel_radius_m(wavelength: float, d1_m: float, total_m: float) -> float:
    """First-Fresnel radius (m) at d1 metres from the TX over a total path D.

    r1 = sqrt(lambda * d1 * (D - d1) / D). d1 is clamped into [0, D] (the
    zone pinches to zero at both ends); a non-positive total path yields 0.
    """
    if total_m <= 0:
        return 0.0
    d1 = min(max(d1_m, 0.0), total_m)
    return math.sqrt(wavelength * d1 * (total_m - d1) / total_m)


def clearance_fraction(obstruction_m: float, r1_m: float) -> float:
    """Fraction of the first Fresnel radius left clear at one sample.

    clearance = 1 - obstruction / r1, with the clamping documented here:
      - capped at 1.0: a sample can be at most 100% clear (terrain well below
        the line does not earn >100%);
      - UNBOUNDED below: deep obstruction stays negative so the Obstructed
        verdict (clearance < 0) remains reachable;
      - r1 <= 0 (pinched endpoints, d1 = 0 or d1 = D): 1.0 when the terrain is
        at/below the line, else 0.0 (a zero-radius zone cannot be "partially"
        clear; it is either not blocking or fully blocking).
    """
    if r1_m <= 0:
        return 1.0 if obstruction_m <= 0 else 0.0
    return min(1.0, 1.0 - obstruction_m / r1_m)


def verdict_from_clearance(min_clearance: float) -> str:
    """MeshMonitor-parity verdict from the WORST per-sample clearance.

    >= CLEAR_FRESNEL_FRAC (0.6, exactly included) -> "clear";
    >= MARGINAL_FRESNEL_FRAC (0.0, exactly included) -> "marginal";
    negative (terrain breaking the LOS line) -> "obstructed".
    """
    if min_clearance >= CLEAR_FRESNEL_FRAC:
        return "clear"
    if min_clearance >= MARGINAL_FRESNEL_FRAC:
        return "marginal"
    return "obstructed"