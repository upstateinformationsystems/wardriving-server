# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Inferred dead-zone (coverage gap) segments between consecutive ride fixes.

MeshMonitor gap rule (kanban t_2b477a4d): between two CONSECUTIVE fixes of
one actor in one ride/session, a GAP is inferred when ALL of:

  dt  > SPACING_FACTOR * cadence   (default 2.5x the actor's fix cadence)
  dt  > MIN_GAP_S                  (default 60 s — short silences are noise)
  dt  <= MAX_GAP_S                 (default 1800 s — beyond that the ride
                                    ended / the actor went dark, not a gap)
  moved >= MIN_MOVE_M              (default 200 m — loitering in place is
                                    not a coverage gap)

CADENCE is the median of the consecutive-fix dt values within the actor's
group (median, not mean: robust to one outlier silence). Two guard rails,
chosen per the design contract and documented here:

  * FLOOR (CADENCE_FLOOR_S = 10 s): bursty ingest — the same packet heard by
    N listeners, or a rapid re-report burst — can drive consecutive dts to
    ~0. A zero/near-zero cadence would divide by ~0 in missing_est and make
    the spacing test meaningless, so the median is floored at 10 s. 10 s is
    far below any deliberate reporting cadence, so the floor never masks a
    real rhythm; MIN_GAP_S (60 s) dominates it in any case.
  * CEILING: none on purpose. A large median cadence only makes gap
    detection STRICTER (dt must exceed 2.5x cadence AND stay <= MAX_GAP_S),
    and MAX_GAP_S already caps the upper end; a ceiling would be a knob with
    no failure mode to prevent.

MISSING_EST — the estimated number of fixes that would have landed INSIDE
the gap at the observed cadence:

    missing_est = max(1, floor(dt_s / cadence_s) - 1)

The "-1" drops the fix that ENDS the gap (the ``to`` fix is observed); the
clamp to >= 1 keeps a declared gap at "at least one fix missing" even when
the spacing factor is overridden below its default.

Pure functions only — no Flask, no map code. Geodesy reuses
``los.haversine_m`` (the single haversine in the package; coverage.py has
none — verified by grep, do not duplicate it).
"""
from __future__ import annotations

import itertools
import math
from statistics import median

from .los import haversine_m

SPACING_FACTOR = 2.5      # dt must exceed this multiple of the cadence...
MIN_GAP_S = 60.0          # ...and be longer than this (seconds)...
MAX_GAP_S = 1800.0        # ...but not longer (30 min = ride end, not gap)...
MIN_MOVE_M = 200.0        # ...and the sender must have actually moved
CADENCE_FLOOR_S = 10.0    # burst guard for the median cadence (docstring above)


def _ts_ms(fix: dict) -> int:
    return int(fix["ts"])


def median_cadence_s(fixes: list[dict], *, floor_s: float = CADENCE_FLOOR_S) -> float | None:
    """Median consecutive-fix dt (seconds) for one actor's fixes, floored.

    ``fixes`` need not be pre-sorted (sorted here; ties keep input order —
    stable sort). Fewer than 2 fixes -> None: there is no rhythm to infer,
    so no gap can be declared. The floor guards bursty/zero-dt ingest —
    see the module docstring for why 10 s and why there is no ceiling.
    """
    if len(fixes) < 2:
        return None
    ordered = sorted(fixes, key=_ts_ms)
    dts = [(_ts_ms(b) - _ts_ms(a)) / 1000.0 for a, b in itertools.pairwise(ordered)]
    return max(median(dts), floor_s)


def missing_fix_estimate(dt_s: float, cadence_s: float) -> int:
    """max(1, floor(dt_s / cadence_s) - 1) — see the module docstring."""
    return max(1, math.floor(dt_s / cadence_s) - 1)


def find_gaps(fixes: list[dict], *, cadence_s: float | None = None,
              spacing_factor: float = SPACING_FACTOR,
              min_gap_s: float = MIN_GAP_S,
              max_gap_s: float = MAX_GAP_S,
              min_move_m: float = MIN_MOVE_M) -> list[dict]:
    """Gap segments between consecutive fixes of ONE actor.

    ``fixes``: dicts with ts (unix ms), lat, lon — sorted internally, so
    input order does not matter. ``cadence_s`` overrides the computed
    median (the endpoint's ?cadence= / tests); when None it is derived
    (and < 2 fixes -> no gaps). All rule constants are overridable per
    call for boundary tests. Returns a list of dicts with keys:
    from_lat, from_lon, from_ts, to_lat, to_lon, to_ts, dt_s, dist_m,
    missing_est. Boundary semantics: dt == min_gap_s is NOT a gap (strict
    >), dt == max_gap_s IS the last acceptable gap (<=), dt == spacing
    factor x cadence is NOT a gap (strict >), move == min_move_m IS a gap
    (>=, inclusive).
    """
    if len(fixes) < 2:
        return []
    if cadence_s is None:
        cadence_s = median_cadence_s(fixes)
        if cadence_s is None:
            return []
    ordered = sorted(fixes, key=_ts_ms)
    gaps: list[dict] = []
    for a, b in itertools.pairwise(ordered):
        dt_s = (_ts_ms(b) - _ts_ms(a)) / 1000.0
        if dt_s <= spacing_factor * cadence_s:
            continue
        if dt_s <= min_gap_s:
            continue
        if dt_s > max_gap_s:
            continue
        dist_m = haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
        if dist_m < min_move_m:
            continue
        gaps.append({
            "from_lat": a["lat"], "from_lon": a["lon"], "from_ts": _ts_ms(a),
            "to_lat": b["lat"], "to_lon": b["lon"], "to_ts": _ts_ms(b),
            "dt_s": round(dt_s, 1),
            "dist_m": round(dist_m, 1),
            "missing_est": missing_fix_estimate(dt_s, cadence_s),
        })
    return gaps


def compute_gaps(observations: list[dict], *, cadence_s: float | None = None,
                 spacing_factor: float = SPACING_FACTOR,
                 min_gap_s: float = MIN_GAP_S,
                 max_gap_s: float = MAX_GAP_S,
                 min_move_m: float = MIN_MOVE_M) -> dict:
    """Full per-actor gap payload for one ride/session's observation set.

    ``observations``: dicts with at least ts (unix ms), actor_node, lat,
    lon. Rows with NULL actor_node / lat / lon are SKIPPED — a fix without
    a sender or a position can neither anchor nor end a segment (documented
    behavior; the DEV db reality check 2026-12-24 found 2/133 such rows).

    Returns {"cadence_s": {str(actor_node): seconds | None},
             "actors": [{"actor_node", "fixes", "cadence_s",
                         "gaps": [...]}, ...]} with actors sorted by
    actor_node for a stable payload. ``cadence_s`` (when given) overrides
    the per-actor median for every actor.
    """
    groups: dict = {}
    for obs in observations:
        actor = obs.get("actor_node")
        if actor is None or obs.get("lat") is None or obs.get("lon") is None:
            continue
        groups.setdefault(actor, []).append(obs)
    actors_out: list[dict] = []
    cadence_map: dict = {}
    for actor in sorted(groups):
        fixes = groups[actor]
        cad = cadence_s if cadence_s is not None else median_cadence_s(fixes)
        gaps = find_gaps(fixes, cadence_s=cad, spacing_factor=spacing_factor,
                         min_gap_s=min_gap_s, max_gap_s=max_gap_s,
                         min_move_m=min_move_m)
        cadence_map[str(actor)] = cad
        actors_out.append({"actor_node": actor, "fixes": len(fixes),
                           "cadence_s": cad, "gaps": gaps})
    return {"cadence_s": cadence_map, "actors": actors_out}
