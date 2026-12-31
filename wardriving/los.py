# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Line-of-Sight terrain profiling.

Given two or more points, sample an elevation profile along the path and
determine whether each segment is terrain-clear between antenna heights.

Elevation source: the Open-Elevation public API (no key required), cached
per rounded coordinate in-process (and optionally on disk under WARD_STATE_DIR)
so repeated profiles over the same area don't re-hit the network. When the
service is unreachable (offline tailnet), endpoints degrade gracefully:
the profile returns elevations=None and a clear `error` field rather than a
500, so the PWA can show "elevation unavailable".
"""
from __future__ import annotations

import itertools
import math
import time

import requests

ELEVATION_API = "https://api.open-elevation.com/api/v1/lookup"
CACHE_TTL_S = 7 * 86400          # elevation never changes; cache a week
SAMPLES_DEFAULT = 64             # points sampled along the path
_MAX_POINTS_PER_REQ = 100        # open-elevation batch cap

# earth radius (metres) — same convention as coverage.py
_EARTH_R = 6371000.0


class ElevationCache:
    """TTL cache for point elevations keyed by ~11m-rounded coordinates."""

    def __init__(self, ttl_s: float = CACHE_TTL_S):
        self.ttl_s = ttl_s
        self._cache: dict[tuple[int, int], tuple[float, float]] = {}  # key -> (msl, ts)

    @staticmethod
    def _key(lat: float, lon: float) -> tuple[int, int]:
        # ~0.0001 deg ≈ 11 m; stable enough to dedupe samples, fine enough for LOS
        return (int(round(lat, 4) * 10000), int(round(lon, 4) * 10000))

    def get(self, lat: float, lon: float) -> float | None:
        k = self._key(lat, lon)
        hit = self._cache.get(k)
        if hit and time.time() - hit[1] < self.ttl_s:
            return hit[0]
        return None

    def put(self, lat: float, lon: float, elev_m: float | None) -> None:
        if elev_m is None:
            return
        if len(self._cache) > 50_000:   # hard cap; elevation lookups are bounded anyway
            self._cache.clear()
        self._cache[self._key(lat, lon)] = (float(elev_m), time.time())


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * _EARTH_R * math.asin(math.sqrt(a))


def interpolate_points(a: dict, b: dict, n: int = SAMPLES_DEFAULT) -> list[dict]:
    """Great-circle-ish linear interpolation of n points between two lat/lon."""
    out = []
    for i in range(n):
        f = i / max(1, n - 1)
        out.append({
            "lat": a["lat"] + (b["lat"] - a["lat"]) * f,
            "lon": a["lon"] + (b["lon"] - a["lon"]) * f,
        })
    return out


def _fetch_elevations(pts: list[dict], timeout: float = 10.0) -> list[float | None]:
    """Batch-fetch elevations. Returns None per-point on failure."""
    try:
        r = requests.post(
            ELEVATION_API,
            json={"locations": [{"latitude": p["lat"], "longitude": p["lon"]} for p in pts]},
            timeout=timeout,
        )
        r.raise_for_status()
        results = r.json().get("results", [])
        return [x.get("elevation") for x in results]
    except Exception:
        return [None] * len(pts)


class LOSService:
    """Line-of-sight analysis over the elevation cache."""

    def __init__(self, cache: ElevationCache | None = None):
        self.cache = cache or ElevationCache()

    def elevations_for(self, pts: list[dict]) -> list[float | None] | None:
        """Resolve elevations for points (cache-first). Returns None when the
        network source was unreachable AND any point missed the cache."""
        missing = []
        out: list[float | None] = []
        for p in pts:
            e = self.cache.get(p["lat"], p["lon"])
            out.append(e)
            if e is None:
                missing.append((p, len(out) - 1))
        if not missing:
            return out
        # batch the misses (respect API chunk size)
        ok_any = False
        for i in range(0, len(missing), _MAX_POINTS_PER_REQ):
            chunk = missing[i:i + _MAX_POINTS_PER_REQ]
            fetched = _fetch_elevations([p for p, _ in chunk])
            for (p, idx), e in zip(chunk, fetched, strict=False):
                if e is not None:
                    self.cache.put(p["lat"], p["lon"], e)
                    out[idx] = e
                    ok_any = True
        if not ok_any:
            return None       # network down and no cache → caller degrades
        return out

    def profile(self, waypoints: list[dict], samples: int = SAMPLES_DEFAULT,
                h_a: float = 2.0, h_b: float = 2.0) -> dict:
        """Terrain profile + per-sample clearance across a multi-point path.

        waypoints: [{lat, lon}, ...] in order (≥2). Antenna heights above
        ground (metres) at first/last waypoint via h_a/h_b.

        Per-sample obstruction_m (ADDITIVE, kanban t_fa2b030d) = terrain
        above the LOS line in metres (+ = blocking), for the client link-
        budget / first-Fresnel math (wardriving/linkbudget.py is the
        reference implementation). The LOS line stays the existing straight
        chord between the antenna heights — no curvature term is introduced
        here; that would shift the verdict/pct_clear/worst_margin_m numbers
        existing consumers pin.
        """
        if len(waypoints) < 2:
            return {"ok": False, "error": "need_at_least_two_points"}

        path: list[dict] = []
        seg_len = [0.0]
        total = 0.0
        for a, b in itertools.pairwise(waypoints):
            seg = interpolate_points(a, b, samples)
            path.extend(seg if not path else seg[1:])
            d = haversine_m(a["lat"], a["lon"], b["lat"], b["lon"])
            seg_len.append(total + d)
            total += d

        elevs = self.elevations_for(path)
        if elevs is None:
            return {"ok": False, "error": "elevation_unavailable",
                    "message": "elevation service unreachable and no cache for this area"}

        n = len(path)
        cum = [0.0]
        for i in range(1, n):
            cum.append(cum[-1] + haversine_m(
                path[i - 1]["lat"], path[i - 1]["lon"], path[i]["lat"], path[i]["lon"]))

        # antenna ground heights (fallback to nearest sample when null)
        g_a = elevs[0] if elevs[0] is not None else next((e for e in elevs if e is not None), 0)
        g_b = elevs[-1] if elevs[-1] is not None else g_a
        tx_h = (g_a or 0) + h_a
        rx_h = (g_b or 0) + h_b

        profile_pts = []
        blocked_count = 0
        worst_margin = None     # most-negative clearance along the path
        for i, e in enumerate(elevs):
            f = cum[i] / total if total else 0.0
            los_h = tx_h + (rx_h - tx_h) * f
            ground = e if e is not None else min(g_a or 0, g_b or 0)
            margin = los_h - ground      # metres of Fresnel-ish headroom
            cleared = margin >= 0
            if not cleared:
                blocked_count += 1
            if worst_margin is None or margin < worst_margin:
                worst_margin = margin
            profile_pts.append({
                "lat": round(path[i]["lat"], 6),
                "lon": round(path[i]["lon"], 6),
                "dist_m": round(cum[i], 1),
                "ground_m": round(ground, 1),
                "los_m": round(los_h, 1),
                # ADDITIVE (t_fa2b030d): terrain above the LOS line (+ =
                # blocking) — the client Fresnel/link-budget math consumes
                # it. Same chord as los_m above; no curvature term (would
                # shift the existing verdict/pct_clear consumers).
                "obstruction_m": round(ground - los_h, 1),
                "clear": cleared,
            })

        pct_clear = round(100.0 * (n - blocked_count) / max(1, n), 1)
        return {
            "ok": True,
            "total_distance_m": round(total, 1),
            "tx_height_masl": round(tx_h, 1),
            "rx_height_masl": round(rx_h, 1),
            "samples": n,
            "blocked_samples": blocked_count,
            "pct_clear": pct_clear,
            "verdict": "clear" if blocked_count == 0 else ("marginal" if pct_clear >= 80 else "obstructed"),
            "worst_margin_m": round(worst_margin if worst_margin is not None else 0.0, 1),
            "profile": profile_pts,
        }


def build_los_service() -> LOSService:
    return LOSService()
