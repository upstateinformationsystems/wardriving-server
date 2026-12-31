# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Terrain-aware coverage projection — Site-Planner-lite (kanban t_23c75ab0).

PREDICTION-ONLY: observed coverage stays truth. This module projects a
*predicted* reach envelope around one site — the planning counterpart to the
measured grid — by sampling the terrain on radials and applying the SAME
Fresnel/link-budget math as the LOS tool:

- wardriving/linkbudget.py is the reference RF implementation (fspl_db,
  rx_power_dbm, margin_db, wavelength_m, first_fresnel_radius_m,
  clearance_fraction, verdict_from_clearance) — reused verbatim, never
  duplicated, and its verdict thresholds are NOT re-decided here.
- wardriving/los.py supplies haversine_m and the ElevationCache-backed
  `elevations_for` callable (injected as a parameter so this module stays
  pure and testable with a mocked fetcher — house rule: tests NEVER hit the
  network; cf. tests/test_linkbudget.py::flat_fetch).

Model
-----
For each of `radials` evenly spaced bearings, sample `samples_per_radial`
points out to `max_range_m`. ONE batched elevation fetch resolves every
sample through the injected callable (los.LOSService.elevations_for chunks
at 100 points/request and dedupes at ~11 m via ElevationCache — a projection
never hammers the API per sample, and the 7-day cache makes repeat
projections over the same area free).

Each candidate distance along a radial is scored exactly like a /api/los
path: straight chord between the two antenna heights (house reference line —
no curvature term, per linkbudget.py's "reuse, don't reinvent" note),
per-sample obstruction against the first-Fresnel zone, verdict via
verdict_from_clearance, plus FSPL/RX/margin reported SEPARATELY from the
terrain verdict (a terrain-clear link can still be budget-short — Feature C
semantics carried into the projection).

A candidate is *predicted reachable* when terrain verdict != "obstructed"
AND link margin >= 0 dB ("marginal" counts as reachable-but-degraded —
MeshMonitor parity). Per-radial reach is the CONTIGUOUS distance to the
last reachable sample: a blocked sample ends the radial there (a ridge
shadow beyond a wall is not reachable even if terrain would open up past
it). Where a radial has no reach its ring vertex pinches to the site.

Degrades exactly like /api/los: when the elevation source is unreachable
and the cache is empty, returns {"ok": False,
"error": "elevation_unavailable"} and the endpoint answers 503 — the PWA
shows "elevation unavailable" instead of drawing a wrong ring.
"""
from __future__ import annotations

import math

from .linkbudget import (
    clearance_fraction,
    first_fresnel_radius_m,
    fspl_db,
    margin_db,
    rx_power_dbm,
    verdict_from_clearance,
    wavelength_m,
)
from .los import haversine_m

_EARTH_R = 6371000.0  # same convention as los._EARTH_R / coverage.py

# ---- bounded parameter ranges (scale caution) ------------------------------
# radials x samples_per_radial IS the elevation-sample budget. The clamps
# keep one projection at most 72*64+1 = 4609 points = 47 batched fetches
# through the 7-day ElevationCache in the absolute worst case; the defaults
# (36 radials x 24 samples = 865 points = 9 fetches) stay brisk.
MIN_RADIALS, MAX_RADIALS = 4, 72
MIN_SAMPLES, MAX_SAMPLES = 4, 64
MIN_RANGE_M, MAX_RANGE_M = 100.0, 50000.0
DEFAULT_RADIALS = 36
DEFAULT_SAMPLES_PER_RADIAL = 24
DEFAULT_MAX_RANGE_M = 5000.0
MAX_ELEVATION_SAMPLES = MAX_RADIALS * MAX_SAMPLES + 1  # 4609

# RF budget defaults mirror the client LOS form (index.html losB* fields,
# kanban t_fa2b030d) so the projection answers "the same radio, from here".
DEFAULT_BUDGET = {
    "tx_dbm": 20.0,
    "tx_gain": 3.0,
    "tx_cable": 0.5,
    "rx_gain": 3.0,
    "rx_cable": 0.5,
    "rx_sens": -118.0,
    "f_mhz": 915.0,
}

_BUDGET_RANGE = {
    "tx_dbm": (-10.0, 60.0),
    "tx_gain": (-20.0, 30.0),
    "tx_cable": (0.0, 30.0),
    "rx_gain": (-20.0, 30.0),
    "rx_cable": (0.0, 30.0),
    "rx_sens": (-160.0, -30.0),
    "f_mhz": (1.0, 6000.0),
}


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _fin(v, default: float) -> float:
    """Finite-or-default: an empty client form field serializes as NaN/"" —
    never let it silently clamp to a range edge (or crash int())."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def destination_point(lat: float, lon: float, bearing_deg: float,
                      dist_m: float) -> tuple[float, float]:
    """Great-circle destination from (lat, lon) traveling `bearing_deg`
    (degrees from north, clockwise) for `dist_m` metres. Closed form — the
    tests pin the 1-degree cases exactly (1 deg = pi*R/180 m) and round-trip
    every bearing/distance through los.haversine_m."""
    if dist_m == 0:
        return (lat, lon)
    dr = dist_m / _EARTH_R
    br = math.radians(bearing_deg)
    la1 = math.radians(lat)
    lo1 = math.radians(lon)
    sin_la2 = (math.sin(la1) * math.cos(dr)
               + math.cos(la1) * math.sin(dr) * math.cos(br))
    la2 = math.asin(max(-1.0, min(1.0, sin_la2)))
    lo2 = lo1 + math.atan2(math.sin(br) * math.sin(dr) * math.cos(la1),
                           math.cos(dr) - math.sin(la1) * sin_la2)
    # normalize longitude into [-180, 180]
    lo2 = (math.degrees(lo2) + 540.0) % 360.0 - 180.0
    return (math.degrees(la2), lo2)


def radial_bearings(n: int) -> list[float]:
    """`n` evenly spaced bearings, first at 0 (north), clockwise."""
    return [i * (360.0 / n) for i in range(n)]


def project_envelope(site: dict, elevations_for, *,
                     radials: int = DEFAULT_RADIALS,
                     samples_per_radial: int = DEFAULT_SAMPLES_PER_RADIAL,
                     max_range_m: float = DEFAULT_MAX_RANGE_M,
                     ha: float = 2.0, hb: float = 2.0,
                     budget: dict | None = None) -> dict:
    """Predicted reach envelope around `site` {"lat","lon"}.

    `elevations_for` is the injected elevation resolver (production:
    los.LOSService.elevations_for — ElevationCache-backed, batched at
    100/request; tests: a mocked fetcher, house rule). Returns
    {"ok": False, "error": "elevation_unavailable"} when it resolves to
    None, exactly like LOSService.profile().

    Per-radial dict: bearing_deg, reach_m (CONTIGUOUS reach — a blocked or
    budget-short sample ends the radial there), reachable, reach_margin_db
    and reach_clearance at the reach point, stop_verdict / stop_reason at
    the first unreachable candidate ("terrain" | "budget" | "range_end" |
    None when every candidate is reachable). `ring` is a closed GeoJSON
    [lon, lat] vertex list (empty when NO radial has reach — nothing to
    draw), `stats` carries the sample budget actually used.
    """
    radials = int(_fin(_clamp(radials, MIN_RADIALS, MAX_RADIALS), DEFAULT_RADIALS))
    samples = int(_fin(_clamp(samples_per_radial, MIN_SAMPLES, MAX_SAMPLES),
                       DEFAULT_SAMPLES_PER_RADIAL))
    max_range_m = _fin(_clamp(max_range_m, MIN_RANGE_M, MAX_RANGE_M),
                       DEFAULT_MAX_RANGE_M)
    ha = _fin(_clamp(ha, 0.0, 200.0), 2.0)
    hb = _fin(_clamp(hb, 0.0, 200.0), 2.0)
    b = dict(DEFAULT_BUDGET)
    for k, v in (budget or {}).items():
        if k in b and v is not None:
            b[k] = _fin(v, b[k])
    for k, (lo, hi) in _BUDGET_RANGE.items():
        b[k] = _clamp(b[k], lo, hi)
    lam = wavelength_m(b["f_mhz"])

    site_lat, site_lon = float(site["lat"]), float(site["lon"])
    bearings = radial_bearings(radials)
    step = max_range_m / samples

    # One batched sample list: the site + every (radial, distance) point.
    # elevations_for chunks at 100 and dedupes via ElevationCache — a single
    # projection is at most MAX_ELEVATION_SAMPLES points (47 fetches worst
    # case, 9 at defaults).
    points: list[dict] = [{"lat": site_lat, "lon": site_lon}]
    grid: list[list[int]] = []  # grid[radial][k] -> index into points
    for brg in bearings:
        row = [0]  # k=0 is the shared site point
        for k in range(1, samples + 1):
            la, lo = destination_point(site_lat, site_lon, brg, k * step)
            points.append({"lat": la, "lon": lo})
            row.append(len(points) - 1)
        grid.append(row)

    elevs = elevations_for(points)
    if elevs is None:
        return {"ok": False, "error": "elevation_unavailable",
                "message": ("elevation service unreachable and no cache "
                            "for this area")}

    # antenna ground heights — los.profile() fallback semantics
    g_tx = elevs[0]
    if g_tx is None:
        g_tx = next((e for e in elevs if e is not None), 0.0)
    tx_h = g_tx + ha

    ring: list[list[float]] = []
    radials_out: list[dict] = []
    n_reachable = 0
    for r, brg in enumerate(bearings):
        row = grid[r]
        reach_m = 0.0
        reach_margin = None
        reach_clearance = None
        stop_verdict = None
        stop_reason = None
        for k in range(1, samples + 1):
            d = k * step
            g_k = elevs[row[k]]
            if g_k is None:
                g_k = g_tx
            rx_h = g_k + hb
            # worst clearance along the chord site -> candidate, scored with
            # the Feature C reference functions at every sample distance
            worst = None
            for j in range(0, k + 1):
                dj = j * step
                gj = g_tx if j == 0 else elevs[row[j]]
                if gj is None:
                    gj = min(g_tx, g_k)
                los_h = tx_h + (rx_h - tx_h) * (dj / d)
                obstruction = gj - los_h
                r1 = first_fresnel_radius_m(lam, dj, d)
                c = clearance_fraction(obstruction, r1)
                if worst is None or c < worst:
                    worst = c
            verdict = verdict_from_clearance(worst)
            fspl = fspl_db(d / 1000.0, b["f_mhz"])
            rx = rx_power_dbm(b["tx_dbm"], b["tx_gain"], b["tx_cable"],
                              b["rx_gain"], b["rx_cable"], fspl)
            margin = margin_db(rx, b["rx_sens"])
            if verdict != "obstructed" and margin >= 0.0:
                reach_m = d
                reach_margin = margin
                reach_clearance = worst
            else:
                stop_verdict = verdict
                stop_reason = "budget" if verdict != "obstructed" else "terrain"
                break
        if stop_reason is None:
            stop_reason = "range_end"
        if reach_m > 0:
            n_reachable += 1
        la_r, lo_r = destination_point(site_lat, site_lon, brg, reach_m)
        ring.append([round(lo_r, 6), round(la_r, 6)])
        radials_out.append({
            "bearing_deg": round(brg, 1),
            "reach_m": round(reach_m, 1),
            "reachable": reach_m > 0,
            "reach_margin_db": (round(reach_margin, 1)
                                if reach_margin is not None else None),
            "reach_clearance": (round(reach_clearance, 3)
                                if reach_clearance is not None else None),
            "stop_verdict": stop_verdict,
            "stop_reason": stop_reason,
        })

    if n_reachable == 0:
        ring = []  # nothing predicted anywhere — client draws no polygon
    else:
        ring.append(list(ring[0]))  # close the polygon (GeoJSON)

    reaches = [x["reach_m"] for x in radials_out]
    return {
        "ok": True,
        "predicted": True,  # machine-readable PREDICTION-ONLY contract flag
        "site": {"lat": round(site_lat, 6), "lon": round(site_lon, 6)},
        "params": {"radials": radials, "samples_per_radial": samples,
                   "max_range_m": round(max_range_m, 1),
                   "ha": ha, "hb": hb,
                   **{k: round(v, 3) for k, v in b.items()}},
        "radials": radials_out,
        "ring": ring,
        "stats": {
            "max_reach_m": round(max(reaches), 1),
            # mean over ALL radials (zero-reach radials count as 0 — a
            # budget-short site must not look good by excluding them)
            "mean_reach_m": round(sum(reaches) / len(reaches), 1),
            "reachable_radials": n_reachable,
            "total_radials": radials,
            "elevation_samples": len(points),
        },
    }