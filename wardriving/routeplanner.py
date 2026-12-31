# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Server-side cell-collection route planner — deterministic loop optimizer.

Plans a driving loop (origin -> destination -> origin) that touches the most
UNCOLLECTED grid cells (cells absent from the wardriving server's served map)
while staying within a distance budget over the ideal round trip. This is the
library port of the validated ``cell_route.py`` utility (same algorithm, same
proven defaults: corridor 1600 m, pool 60, 5 climb rounds); cell math is
IMPORTED from :mod:`wardriving.coverage` so keys and polygons render exactly
where the served map puts them — no drift.

Deterministic: no randomness; every tie-break is a fixed sort key; geocode,
OSRM and whole results are cached to disk, so identical inputs + identical
collected set reproduce the identical route.

Public surface:
  plan(origin, destination, budget_pct, collected, ...) -> result dict
  PlanJobs(plan_fn, max_queued)                          -> job queue
  QueueFull                                               -> raised on cap

Testability: the router, geocoder and collected-cell set are all injectable;
the unit suite runs headless and OFFLINE against fakes (no network).

External services (defaults, NOT user-configurable per request — no SSRF
surface): OSRM router and the US Census geocoder. Both are disk-cached
and paced; a single PlanJobs worker means at most one plan hits them at a
time, server-wide. The OSRM base URL is operator-controlled only: the
process env var ``WARD_OSRM_URL`` (set via the systemd unit's
``Environment=``), defaulting to the public demo router when unset. No
request parameter, header or query string ever influences it.
"""

import argparse
import bisect
import hashlib
import itertools
import json
import math
import os
import queue
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from wardriving.coverage import (DEFAULT_CELL_SIZE_M, EARTH_R, GRID_REF_LAT,
                                 _cell_to_latlon, cell_polygon,
                                 latlon_to_cell)

MI = 1609.34
SIDEWAYS_M = 0.75 * MI  # plateau-escape allowance for equal-new-cell moves
OSRM_DEFAULT = "https://router.project-osrm.org"


def osrm_base_from_env():
    """Operator-controlled OSRM base URL: ``$WARD_OSRM_URL`` if set and
    non-empty, else the public demo router. Read from the process
    environment only (systemd ``Environment=``) — never from request input,
    so flipping to a self-hosted OSRM is a unit edit, not an API surface.
    """
    v = os.environ.get("WARD_OSRM_URL")
    if v and v.strip():
        return v.strip().rstrip("/")
    return OSRM_DEFAULT
UA = {"User-Agent": "wardriving-routeplanner/1.0 (deterministic cell-collection planner)"}
CENSUS_URL = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"

# Search defaults — the PROVEN configuration (wider corridors dilute the pool
# and were measured worse; do not widen without re-validating).
DEFAULTS = dict(
    corridor_m=1600.0,
    endpoint_m=900.0,
    max_detour_m=4000.0,
    pool_cap=60,
    rounds=5,
    cands_per_round=8,
    max_calls=500,
    pacing=0.2,
    no_climb=False,
)


class PlanError(Exception):
    """Planning could not produce a route (bad input, geocode miss, ...)."""


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _repo_cache_dir():
    env = os.environ.get("WARD_ROUTE_CACHE")
    if env:
        return env
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(root, "cache", "routeplanner")


# ---------------------------------------------------------------- http

def http_json(url, timeout=30, retries=3, backoff=2.0):
    last = None
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001 - report and retry
            last = e
            time.sleep(backoff * (i + 1))
    raise PlanError("HTTP failed %s: %s" % (url, last))


# ---------------------------------------------------------------- geometry

class Grid:
    """Thin wrapper over the AUTHORITATIVE cell math in wardriving.coverage.

    cell()/center() delegate to latlon_to_cell()/_cell_to_latlon() so planner
    keys and cell centers match the served map bit-for-bit.
    """

    def __init__(self, cell_size=DEFAULT_CELL_SIZE_M, ref_lat=GRID_REF_LAT):
        if ref_lat != GRID_REF_LAT:
            raise PlanError("cell reference latitude is fixed at %s (coverage.py)" % GRID_REF_LAT)
        self.size = float(cell_size)
        self.mlat = math.pi * EARTH_R / 180.0
        self.mlon = self.mlat * math.cos(math.radians(GRID_REF_LAT))

    def cell(self, lat, lon):
        return latlon_to_cell(lat, lon, self.size)

    def center(self, cx, cy):
        sw_lat, sw_lon = _cell_to_latlon(cx, cy, self.size)
        return (sw_lat + 0.5 * self.size / self.mlat,
                sw_lon + 0.5 * self.size / self.mlon)


def hav_m(a, b):
    lat1, lon1 = a
    lat2, lon2 = b
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_R * math.asin(math.sqrt(h))


def _xy(lat, lon, ref):
    return (lon * math.pi * EARTH_R / 180.0 * math.cos(math.radians(ref)),
            lat * math.pi * EARTH_R / 180.0)


def pt_seg_m(a, b, p):
    """Distance from point p to segment a-b (local equirectangular)."""
    ref = (a[0] + b[0]) / 2.0
    ax, ay = _xy(a[0], a[1], ref)
    bx, by = _xy(b[0], b[1], ref)
    px, py = _xy(p[0], p[1], ref)
    dx, dy = bx - ax, by - ay
    if dx == 0 and dy == 0:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


# ---------------------------------------------------------------- anchors

def census_geocode(address, cache_path):
    """Address -> (lat, lon) via the US Census geocoder, disk-cached."""
    cache = {}
    if cache_path and os.path.exists(cache_path):
        with open(cache_path) as f:
            cache = json.load(f)
    key = str(address).strip().lower()
    if key in cache:
        return float(cache[key][0]), float(cache[key][1])
    d = http_json(CENSUS_URL + "?" + urllib.parse.urlencode(
        {"address": address, "benchmark": "Public_AR_Current", "format": "json"}))
    matches = d.get("result", {}).get("addressMatches", [])
    if not matches:
        raise PlanError("geocode failed for %r (try 'lat,lon' form)" % address)
    c = matches[0]["coordinates"]
    pt = (c["y"], c["x"])
    if cache_path:
        cache[key] = [pt[0], pt[1]]
        os.makedirs(os.path.dirname(cache_path), exist_ok=True)
        tmp = cache_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cache, f, indent=1)
        os.replace(tmp, cache_path)
    return pt


def resolve_point(s, geocode_fn=None, cache_path=None):
    """Return ((lat, lon), label). Accepts 'lat,lon' or an address string."""
    s = str(s).strip()
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)", s)
    if m:
        return (float(m.group(1)), float(m.group(2))), s
    fn = geocode_fn or (lambda a: census_geocode(a, cache_path))
    return fn(s), s


# ---------------------------------------------------------------- routing

class Router:
    """OSRM route client with on-disk cache, pacing and a call cap."""

    def __init__(self, base=None, cache_path=None, pacing=0.2, max_calls=500):
        self.base = (str(base).rstrip("/") if base else osrm_base_from_env())
        self.cache_path = cache_path
        self.cache = {}
        if cache_path and os.path.exists(cache_path):
            with open(cache_path) as f:
                self.cache = json.load(f)
        self.pacing = pacing
        self.max_calls = max_calls
        self.calls = 0
        self.table_calls = 0
        self.cache_hits = 0
        self._last = 0.0

    def _save(self):
        if not self.cache_path:
            return
        os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
        tmp = self.cache_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.cache, f)
        os.replace(tmp, self.cache_path)

    def _key(self, pts, steps):
        # Include the base: a cached response from one OSRM (public demo)
        # must never be served when the operator points WARD_OSRM_URL at a
        # different server (e.g. the local Buffalo clip).
        return json.dumps({"b": self.base, "p": [[round(la, 6), round(lo, 6)] for la, lo in pts],
                           "s": bool(steps)})

    def route(self, pts, steps=False):
        key = self._key(pts, steps)
        if key in self.cache:
            self.cache_hits += 1
            return self.cache[key]
        if self.calls >= self.max_calls:
            return None
        coord = ";".join("%.6f,%.6f" % (lo, la) for la, lo in pts)
        url = "%s/route/v1/driving/%s?overview=full&geometries=geojson" % (self.base, coord)
        if steps:
            url += "&steps=true&overview=false"
        wait = time.time() - self._last
        if wait < self.pacing:
            time.sleep(self.pacing - wait)
        self._last = time.time()
        self.calls += 1
        try:
            d = http_json(url)
        except PlanError:
            # Transient/persistent router failure: tolerate per-call (the proven
            # utility's behavior) — evaluate() skips None routes and the search
            # continues; a failed IDEAL route still fails the whole plan.
            return None
        if d.get("code") != "Ok" or not d.get("routes"):
            return None
        rt = d["routes"][0]
        out = {"distance_m": rt["distance"],
               "geometry": (rt.get("geometry") or {}).get("coordinates", []),
               "steps": ([{"name": s.get("name", ""), "distance_m": s["distance"]}
                          for s in rt["legs"][0]["steps"]] if steps else None)}
        self.cache[key] = out
        self._save()
        return out

    def table(self, pts):
        """One /table call -> {'distances': NxN, 'durations': NxN} or None.

        Base-agnostic: the URL is built from self.base exactly like route(),
        so a self-hosted OSRM (different base) works unchanged. The full
        matrix is requested (no sources/targets) — the search needs every
        pair. Unreachable pairs come back as null -> Python None in the
        returned rows; callers must treat None as 'no such leg', never 0.
        """
        if self.calls >= self.max_calls:
            return None
        coord = ";".join("%.6f,%.6f" % (lo, la) for la, lo in pts)
        url = ("%s/table/v1/driving/%s?annotations=distance,duration"
               % (self.base, coord))
        wait = time.time() - self._last
        if wait < self.pacing:
            time.sleep(self.pacing - wait)
        self._last = time.time()
        self.calls += 1
        self.table_calls += 1
        try:
            d = http_json(url)
        except PlanError:
            return None
        if d.get("code") != "Ok" or not d.get("distances"):
            return None
        return {"distances": d["distances"],
                "durations": d.get("durations")}


def fetch_collected(server):
    """Collected-cell set from a wardriving server's served grid (CLI use)."""
    g = http_json(str(server).rstrip("/") + "/api/grid")
    cells = g if isinstance(g, list) else g.get("cells", [])
    return set((int(c["cell_x"]), int(c["cell_y"])) for c in cells)


def evaluate(router, grid, collected, pts):
    r = router.route(pts)
    if not r:
        return None
    touched = set(grid.cell(lat, lon) for lon, lat in r["geometry"])
    new = touched - collected
    return {"pts": [tuple(p) for p in pts], "dist": r["distance_m"],
            "cells_set": touched, "cells": len(touched),
            "new": len(new), "new_list": sorted(new),
            "geometry": r["geometry"]}


class LegMatrix:
    """Pre-computed pairwise leg distances over the corridor node pool.

    Built from ONE Router.table() call over nodes = [O, D] + pool. The
    search then scores candidate loops as pure arithmetic on these leg
    distances (no network); cells touched by a leg are approximated by
    sampling the straight segment between its endpoints (cached per
    directed leg). Only the winning loop's real road geometry is fetched
    afterwards, via /route.
    """

    def __init__(self, nodes, table):
        self.nodes = [tuple(p) for p in nodes]
        self.distances = table["distances"]
        self.index = {}
        for i, p in enumerate(self.nodes):
            self.index.setdefault((round(p[0], 6), round(p[1], 6)), i)
        self._leg_cells = {}

    def dist(self, a, b):
        i = self.index.get((round(a[0], 6), round(a[1], 6)))
        j = self.index.get((round(b[0], 6), round(b[1], 6)))
        if i is None or j is None:
            return None
        return self.distances[i][j]

    def leg_cells(self, grid, a, b):
        key = ((round(a[0], 6), round(a[1], 6)),
               (round(b[0], 6), round(b[1], 6)))
        if key not in self._leg_cells:
            d = hav_m(a, b)
            n = max(2, int(d / 150))
            self._leg_cells[key] = {
                grid.cell(a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t)
                for t in (i / n for i in range(n + 1))}
        return self._leg_cells[key]


def evaluate_matrix(matrix, grid, collected, pts):
    """Matrix-arithmetic twin of evaluate(): leg distances from the
    pre-computed table, cells from straight-segment sampling. Returns
    None if any leg is unreachable (None distance in the table)."""
    dist = 0.0
    touched = set()
    for a, b in zip(pts, pts[1:]):
        d = matrix.dist(a, b)
        if d is None:
            return None
        dist += d
        touched |= matrix.leg_cells(grid, a, b)
    new = touched - collected
    return {"pts": [tuple(p) for p in pts], "dist": dist,
            "cells_set": touched, "cells": len(touched),
            "new": len(new), "new_list": sorted(new)}


# ---------------------------------------------------------------- pool

def build_pool(grid, collected, O, D, sp):
    pad_lat = sp["corridor_m"] / grid.mlat * 1.2
    pad_lon = sp["corridor_m"] / grid.mlon * 1.2
    lat0 = min(O[0], D[0]) - pad_lat
    lat1 = max(O[0], D[0]) + pad_lat
    lon0 = min(O[1], D[1]) - pad_lon
    lon1 = max(O[1], D[1]) + pad_lon
    cx0, cy0 = grid.cell(lat0, lon0)
    cx1, cy1 = grid.cell(lat1, lon1)
    od = hav_m(O, D)
    pool = []
    for cx in range(cx0, cx1 + 1):
        for cy in range(cy0, cy1 + 1):
            if (cx, cy) in collected:
                continue
            c = grid.center(cx, cy)
            near_line = pt_seg_m(O, D, c) <= sp["corridor_m"]
            near_end = min(hav_m(O, c), hav_m(D, c)) <= sp["endpoint_m"]
            if not (near_line or near_end):
                continue
            if hav_m(O, c) + hav_m(c, D) - od > sp["max_detour_m"]:
                continue
            pool.append((cx, cy, c))

    def density(cx, cy):
        n = 0
        for dx in range(-2, 3):
            for dy in range(-2, 3):
                if (cx + dx, cy + dy) not in collected:
                    n += 1
        return n

    scored = [(-density(cx, cy), cy, cx, c) for cx, cy, c in pool]
    scored.sort()  # deterministic: density desc, then y, then x
    return [s[3] for s in scored[:sp["pool_cap"]]]


# ---------------------------------------------------------------- search

def climb(eval_pts, grid, collected, pool, best, budget, sp, consider, progress):
    """Hill-climb. `best` only ever improves (strict); `cur` (the exploration
    point) may take bounded sideways moves to escape plateaus. Every feasible
    trial goes to consider(), so the caller's global max sees everything
    explored. Returns `best` (the best strictly-improving route found)."""
    cur = best                      # exploration point, a result dict
    tried = {tuple(cur["pts"])}
    tried_ins = set(map(tuple, cur["pts"]))
    for rnd in range(1, sp["rounds"] + 1):
        cands = [p for p in pool if p not in tried_ins][:sp["cands_per_round"]]
        if not cands:
            break
        trials = []
        for p in cands:
            if p in cur["pts"]:
                continue
            for i in range(1, len(cur["pts"]) - 1):
                q = cur["pts"][:i] + [p] + cur["pts"][i:]
                k = tuple(q)
                if k not in tried:
                    tried.add(k)
                    trials.append(q)
        if not trials:
            break
        progress("search: climb round %d (%d trials)" % (rnd, len(trials)))
        results = [r for r in (eval_pts(q) for q in trials) if r]
        if not results:
            progress("search: router call cap / failures — stopping climb")
            break
        tried_ins.update(cands)
        feas = [r for r in results if r["dist"] <= budget]
        for r in feas:
            consider(r)
        if not feas:
            progress("search: round %d no feasible trial (best stands at %d new)"
                     % (rnd, best["new"]))
            break
        # best trial this round by (most new cells, then shortest)
        tb = min(feas, key=lambda r: (-r["new"], r["dist"]))
        # 1) strict improvement of the reported best?
        if (tb["new"] > best["new"] or
                (tb["new"] == best["new"] and tb["dist"] < best["dist"] - 1)):
            best = tb
            cur = tb
            progress("search: BEST -> %d new cells @ %.2f mi" % (best["new"], best["dist"] / MI))
            continue
        # 2) plateau escape: advance exploration to an equal-or-better route
        if ((tb["new"], -tb["dist"]) >= (cur["new"], -cur["dist"])
                and tuple(tb["pts"]) != tuple(cur["pts"])):
            cur = tb
            progress("search: exploring from %d new cells @ %.2f mi (best stays %d)"
                     % (tb["new"], tb["dist"] / MI, best["new"]))
            continue
        # 3) stuck
        progress("search: no improvement (best stands at %d new)" % best["new"])
        break
    return best


def search(eval_pts, grid, collected, O, D, pool, budget, sp, progress):
    """Returns (best_loop, all_feasible, stats). eval_pts(pts) -> result|None:
    matrix-arithmetic during the search (no network), or the legacy
    router-based evaluate() when no /table matrix is available."""
    loops = []          # feasible loop results (global-best pool)
    seen_pts = set()
    evaluated = []      # every loop evaluated, feasible or not (shrink source)

    def consider(r):
        if not r or r["dist"] > budget:  # hard budget gate: loops = feasible only
            return None
        k = tuple(r["pts"])
        if k in seen_pts:
            return None
        seen_pts.add(k)
        loops.append(r)
        return r

    def eval_loop(pts):
        r = eval_pts(pts)
        if r:
            evaluated.append(r)
        return r

    # -- a. loop seeds
    progress("search: seeding loop candidates")
    seeds = [[O, D, O]]
    for p in pool[:8]:
        seeds.append([O, p, D, O])
        seeds.append([O, D, p, O])
    for p1, p2 in itertools.combinations(pool[:5], 2):
        seeds.append([O, p1, p2, D, O])
    for s in seeds:
        consider(eval_loop(s))

    # -- b. leg pairing: independent outbound/return legs, union the cells
    progress("search: pairing outbound/return legs")
    legs_o = [eval_pts([O, D])]
    legs_r = [eval_pts([D, O])]
    for p in pool[:12]:
        legs_o.append(eval_pts([O, p, D]))
        legs_r.append(eval_pts([D, p, O]))
    legs_o = [r for r in legs_o if r]
    legs_r = [r for r in legs_r if r]
    pairs = 0
    for o in legs_o:
        for rr in legs_r:
            if o["dist"] + rr["dist"] > budget:
                continue
            pts = o["pts"] + rr["pts"][1:]  # [O,...,D] + [D,...,O][1:]
            touched = o["cells_set"] | rr["cells_set"]
            new = touched - collected
            r = {"pts": pts, "dist": o["dist"] + rr["dist"],
                 "cells_set": touched, "cells": len(touched),
                 "new": len(new), "new_list": sorted(new)}
            if consider(r):
                pairs += 1
    progress("search: %d outbound x %d return legs -> %d feasible loops"
             % (len(legs_o), len(legs_r), pairs))

    # -- c. shrink promising over-budget loops
    over = sorted([r for r in evaluated if r["dist"] > budget and r["new"] >= 5],
                  key=lambda r: (-r["new"], r["dist"]))[:4]
    shrunk = 0
    for s in over:
        pts = s["pts"]
        d_idx = pts.index(D)
        droppable = [i for i in range(1, len(pts) - 1) if i != d_idx]
        for size in (1, 2):
            for drop in itertools.combinations(droppable, size):
                q = [p for i, p in enumerate(pts) if i not in drop]
                r = eval_loop(q)
                if r and r["dist"] <= budget and consider(r):
                    shrunk += 1
    progress("search: shrink %d over-budget seeds -> %d newly feasible" % (len(over), shrunk))

    if not loops:
        raise PlanError("no feasible loop found (direct route should always fit)")

    # -- d. climb from the global best
    # max() key: maximize new cells, then minimize dist (verified fix: the
    # sign-flipped (-new, dist) variant selected the FEWEST cells).
    best = max(loops, key=lambda r: (r["new"], -r["dist"]))
    progress("search: pre-climb best %d new cells @ %.2f mi" % (best["new"], best["dist"] / MI))
    if pool and not sp["no_climb"]:
        best = climb(eval_pts, grid, collected, pool, best, budget, sp, consider, progress)

    # -- global best over everything feasible seen
    final = max(loops, key=lambda r: (r["new"], -r["dist"]))
    stats = {"loops_evaluated": len(evaluated), "feasible": len(loops)}
    return final, loops, stats


# ---------------------------------------------------------------- output

def roads(router, pts):
    r = router.route(pts, steps=True)
    if not r or not r["steps"]:
        return []
    agg = {}
    for s in r["steps"]:
        if s["name"]:
            agg[s["name"]] = agg.get(s["name"], 0) + s["distance_m"]
    top = sorted(agg.items(), key=lambda kv: (-kv[1], kv[0]))[:6]
    return [{"name": n, "miles": round(m / MI, 2)} for n, m in top]


MAPS_URL_MAX_WAYPOINTS = 8  # Google Maps URL waypoint cap; origin/destination separate


def _haversine_m(a, b):
    """Great-circle meters between (lat, lon) pairs."""
    la1, lo1 = math.radians(a[0]), math.radians(a[1])
    la2, lo2 = math.radians(b[0]), math.radians(b[1])
    h = (math.sin((la2 - la1) / 2) ** 2
         + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2)
    return 2 * EARTH_R * math.asin(math.sqrt(h))


def _maps_route_waypoints(pts, geometry, max_total=MAPS_URL_MAX_WAYPOINTS):
    """Waypoints that force the mapping service to follow the surveyed path.

    The plan's own stops (pts[1:-1], route order — detours + target) are kept;
    extra points are sampled evenly along the real route geometry so Google /
    Apple cannot re-route their own shortcut between them (Gregory, 2026-12-31:
    "the Google Maps route ends up a bit different... add more waypoints to
    help force the route"). Points are ordered along the route; samples that
    sit on a plan stop are dropped (no consecutive duplicates there), but
    samples at equal coordinates on a DIFFERENT route position are kept — on
    an out-and-back loop they force the return leg along the corridor. The
    total is capped at max_total and plan stops always win the slots.
    ``geometry`` is OSRM GeoJSON order ([lon, lat]); falls back to the plan
    stops alone when geometry is missing.
    """
    mids = [tuple(p) for p in pts[1:-1]]
    if not geometry or len(geometry) < 2:
        return mids
    glat = [(p[1], p[0]) for p in geometry]  # [lon, lat] -> (lat, lon)
    cum = [0.0]
    for i in range(1, len(glat)):
        cum.append(cum[-1] + _haversine_m(glat[i - 1], glat[i]))
    total = cum[-1]
    if total <= 0:
        return mids

    def pos_of(p):
        """Route position (m) of the geometry vertex nearest to p."""
        i = min(range(len(glat)),
                key=lambda j: (glat[j][0] - p[0]) ** 2 + (glat[j][1] - p[1]) ** 2)
        return cum[i]

    kept = [(pos_of(p), p) for p in mids]
    stop_positions = [q for _, q in kept]  # plan stops only — dedupe target
    n_fill = max(0, max_total - len(kept))
    for k in range(1, n_fill + 1):
        target = total * k / (n_fill + 1)
        i = max(1, min(bisect.bisect_left(cum, target), len(glat) - 1))
        seg = cum[i] - cum[i - 1]
        f = 0.0 if seg <= 0 else (target - cum[i - 1]) / seg
        sp = (glat[i - 1][0] + f * (glat[i][0] - glat[i - 1][0]),
              glat[i - 1][1] + f * (glat[i][1] - glat[i - 1][1]))
        # Drop only samples that sit on a PLAN STOP (avoids consecutive
        # duplicates there). Samples at equal coordinates but different route
        # positions are KEPT: on an out-and-back loop the return leg retraces
        # the same corridor, and those samples are what force the return home
        # along the surveyed streets instead of Google's own shortcut.
        if all(not (abs(sp[0] - q[0]) <= 0.001 and abs(sp[1] - q[1]) <= 0.001)
               for q in stop_positions):
            kept.append((target, sp))
    kept.sort(key=lambda t: t[0])
    return [p for _, p in kept]


def maps_url(origin_str, pts, geometry=None):
    """Loop link: origin AND destination = start, waypoints = the surveyed
    path (plan stops + geometry-sampled forcing points, route order)."""
    wps = _maps_route_waypoints(pts, geometry)
    u = ("https://www.google.com/maps/dir/?api=1&travelmode=driving&origin=" +
         urllib.parse.quote(origin_str) + "&destination=" + urllib.parse.quote(origin_str))
    if wps:
        u += "&waypoints=" + urllib.parse.quote(
            "|".join("%.6f,%.6f" % (la, lo) for la, lo in wps), safe="|,")
    return u


def apple_maps_url(origin_latlon, pts, geometry=None):
    """Apple Maps loop link (unified /directions URL): source AND
    destination = start, one repeated `waypoint=` per surveyed-path point
    (same waypoint data as maps_url), mode=driving. Requires iOS 18.4+ /
    macOS 15.4+ / watchOS 11.4+ (Apple unified Maps URLs)."""
    o = "%.6f,%.6f" % origin_latlon
    u = ("https://maps.apple.com/directions?source=" + urllib.parse.quote(o) +
         "&destination=" + urllib.parse.quote(o))
    for la, lo in _maps_route_waypoints(pts, geometry):
        u += "&waypoint=" + urllib.parse.quote("%.6f,%.6f" % (la, lo))
    return u + "&mode=driving"


def _geojson(best, O, D, cell_size, geometry):
    """Render-ready FeatureCollection: route line, target cells, waypoints, anchors."""
    feats = []
    if geometry:
        feats.append({"type": "Feature", "properties": {"kind": "route"},
                      "geometry": {"type": "LineString", "coordinates": geometry}})
    for cx, cy in best["new_list"]:
        feats.append({"type": "Feature",
                      "properties": {"kind": "new_cell", "cell": [cx, cy]},
                      "geometry": {"type": "Polygon",
                                   "coordinates": [cell_polygon(cx, cy, cell_size)]}})
    for i, p in enumerate(best["pts"][1:-1]):
        feats.append({"type": "Feature", "properties": {"kind": "waypoint", "index": i},
                      "geometry": {"type": "Point", "coordinates": [p[1], p[0]]}})
    feats.append({"type": "Feature", "properties": {"kind": "origin"},
                  "geometry": {"type": "Point", "coordinates": [O[1], O[0]]}})
    feats.append({"type": "Feature", "properties": {"kind": "destination"},
                  "geometry": {"type": "Point", "coordinates": [D[1], D[0]]}})
    return {"type": "FeatureCollection", "features": feats}


# ---------------------------------------------------------------- plan

def _cache_key(origin, destination, budget_pct, cell_size, osrm_base, sp, collected):
    payload = {
        "origin": origin, "destination": destination,
        "budget_pct": round(float(budget_pct), 3),
        "cell_size": cell_size, "osrm_base": osrm_base,
        "search": {k: sp[k] for k in sorted(sp)},
        "collected": sorted(collected),
    }
    blob = json.dumps(payload, sort_keys=True, default=str).encode()
    return hashlib.sha256(blob).hexdigest()[:32]


def plan(origin, destination, budget_pct=10.0, collected=None, *,
         router=None, geocode_fn=None, cache_dir=None, use_cache=True,
         osrm_base=None, cell_size=DEFAULT_CELL_SIZE_M,
         progress=None, log=None, **over):
    """Plan one cell-collection loop. Returns the result dict (see module docs).

    origin/destination: address strings or 'lat,lon'. collected: set of
    (cx, cy) served cells (targets = everything else). router/geocode_fn are
    injectable for offline tests. progress(str)/log(str) are optional hooks.
    Search overrides via **over (keys of DEFAULTS).
    osrm_base=None (the web/PlanJobs path) resolves the operator env var
    WARD_OSRM_URL, defaulting to the public demo router — request input
    never carries a base URL.
    """
    if not osrm_base:
        osrm_base = osrm_base_from_env()
    progress = progress or (lambda _m: None)
    log = log or (lambda _m: None)
    collected = set(collected or ())
    sp = dict(DEFAULTS)
    for k in over:
        if k not in sp:
            raise PlanError("unknown search parameter %r" % k)
        sp[k] = over[k]
    budget_pct = float(budget_pct)

    cache_dir = cache_dir or _repo_cache_dir()
    os.makedirs(cache_dir, exist_ok=True)
    geo_cache = os.path.join(cache_dir, "geocode_cache.json")
    osrm_cache = os.path.join(cache_dir, "osrm_cache.json")
    results_dir = os.path.join(cache_dir, "results")

    # whole-result cache: identical inputs + identical collected set -> identical route
    o_norm = str(origin).strip()
    d_norm = str(destination).strip()
    key = _cache_key(o_norm, d_norm, budget_pct, cell_size, osrm_base, sp, collected)
    result_path = os.path.join(results_dir, key + ".json")
    if use_cache and os.path.exists(result_path):
        with open(result_path) as f:
            cached = json.load(f)
        cached["cached"] = True
        progress("result cache hit")
        return cached

    progress("geocoding anchors")
    O, o_str = resolve_point(o_norm, geocode_fn=geocode_fn, cache_path=geo_cache)
    D, d_str = resolve_point(d_norm, geocode_fn=geocode_fn, cache_path=geo_cache)

    if router is None:
        router = Router(osrm_base, osrm_cache, sp["pacing"], sp["max_calls"])

    progress("building candidate pool")
    grid = Grid(cell_size)
    pool = build_pool(grid, collected, O, D, sp)
    log("candidate pool: %d uncollected cells" % len(pool))

    # Pre-compute the leg matrix with ONE /table call over [O, D] + pool;
    # the search below is then pure arithmetic on the matrix (no network).
    # Falls back to the legacy per-loop /route evaluation only if the
    # router has no table() or the table call fails.
    matrix = None
    if hasattr(router, "table"):
        nodes = [O, D] + [p for p in pool]
        deduped = []
        seen_nodes = set()
        for p in nodes:
            k = (round(p[0], 6), round(p[1], 6))
            if k not in seen_nodes:
                seen_nodes.add(k)
                deduped.append(p)
        table = router.table(deduped)
        if table is not None:
            matrix = LegMatrix(deduped, table)
    if matrix is not None:
        od = matrix.dist(O, D)
        do = matrix.dist(D, O)
        if od is None or do is None:
            raise PlanError("ideal leg unreachable in OSRM table")
        ideal = od + do
    else:
        progress("computing ideal loop")
        ideal_r = router.route([O, D, O])
        if not ideal_r:
            raise PlanError("ideal route computation failed")
        ideal = ideal_r["distance_m"]
    budget = ideal * (1 + budget_pct / 100.0)
    log("ideal round trip %.2f mi | budget %.2f mi (+%.0f%%)"
        % (ideal / MI, budget / MI, budget_pct))

    if matrix is not None:
        eval_pts = lambda pts: evaluate_matrix(matrix, grid, collected, pts)
    else:
        eval_pts = lambda pts: evaluate(router, grid, collected, pts)
    progress("searching")
    best, loops, stats = search(eval_pts, grid, collected, O, D, pool, budget, sp, progress)

    progress("finalizing")
    # Winning loop only: fetch real road geometry via /route (1 call for
    # geometry, 1 more for road names below). When the search ran on a
    # matrix, re-score the winner on real geometry so reported cells /
    # miles match what is drawn; fall back to the matrix score on failure.
    real = evaluate(router, grid, collected, best["pts"]) if matrix is not None else None
    if real and real["dist"] <= budget:
        best = real
        geometry = real.get("geometry", [])
    elif real:
        # Real-geometry rescore measured over the matrix (search) budget:
        # via-routing through detour waypoints can run slightly longer
        # than the sum of independent /table legs. Re-gate instead of
        # leaking an over-cap route: rescore the top-N feasible-pool
        # candidates on real geometry and take the best measured
        # within-budget one; if none measures within budget, fall back
        # to the rescored ideal loop; if that too exceeds, return the
        # measured-minimum candidate (honest within_budget=False — the
        # only permitted leak, when no measured candidate fits).
        progress("finalize: real geometry over budget — re-gating on measured distances")
        ranked = sorted(loops, key=lambda r: (r["new"], -r["dist"]), reverse=True)
        measured = [real]
        seen = {tuple(best["pts"])}
        for cand in ranked[:5]:
            k = tuple(cand["pts"])
            if k in seen:
                continue
            seen.add(k)
            r = evaluate(router, grid, collected, cand["pts"])
            if r:
                measured.append(r)
        within = [r for r in measured if r["dist"] <= budget]
        if within:
            best = max(within, key=lambda r: (r["new"], -r["dist"]))
        else:
            ideal_pts = [O, D, O]
            ideal_r = None
            if tuple(ideal_pts) in seen:
                ideal_r = next((r for r in measured if r["pts"] == ideal_pts), None)
            if ideal_r is None:
                ideal_r = evaluate(router, grid, collected, ideal_pts)
                if ideal_r:
                    measured.append(ideal_r)
            if ideal_r and ideal_r["dist"] <= budget:
                best = ideal_r
            else:
                # Measured-minimum: shortest real distance; tie-break on
                # most new cells, then pts, for determinism.
                best = min(measured,
                           key=lambda r: (r["dist"], -r["new"], tuple(r["pts"])))
        geometry = best.get("geometry", [])
    else:
        g = router.route(best["pts"])  # geometry for the map preview
        geometry = (g or {}).get("geometry", [])
    result = {
        "generated_utc": _now_iso(),
        "cached": False,
        "origin": {"label": o_str, "latlon": list(O)},
        "destination": {"label": d_str, "latlon": list(D)},
        "budget_pct": budget_pct,
        "ideal_mi": round(ideal / MI, 2),
        "budget_mi": round(budget / MI, 2),
        "miles": round(best["dist"] / MI, 2),
        "pct_of_ideal": round(100 * best["dist"] / ideal, 1),
        "within_budget": best["dist"] <= budget,
        "new_cells": best["new"],
        "cells_touched": best["cells"],
        "new_cell_list": [list(c) for c in best["new_list"]],
        "waypoints_latlon": [list(p) for p in best["pts"][1:-1]],
        "roads": roads(router, best["pts"]),
        "google_maps_url": maps_url(o_str, best["pts"], geometry),
        "apple_maps_url": apple_maps_url(tuple(O), best["pts"], geometry),
        "geojson": _geojson(best, O, D, cell_size, geometry),
        "collected_cells": len(collected),
        "router_calls": router.calls,
        "router_cache_hits": router.cache_hits,
        "table_calls": getattr(router, "table_calls", 0),
        "stats": stats,
        "search": {"corridor_m": sp["corridor_m"], "endpoint_m": sp["endpoint_m"],
                   "max_detour_m": sp["max_detour_m"], "pool_cap": sp["pool_cap"],
                   "rounds": sp["rounds"], "cands_per_round": sp["cands_per_round"],
                   "cell_size": cell_size},
    }
    if use_cache:
        os.makedirs(results_dir, exist_ok=True)
        tmp = result_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(result, f)
        os.replace(tmp, result_path)
    return result


# ---------------------------------------------------------------- job queue

class QueueFull(Exception):
    """Raised by PlanJobs.submit when the active queue is at capacity."""


class PlanJobs:
    """Single-worker in-memory job queue for route plans.

    plan_fn(params: dict, progress: callable) -> result dict. One worker means
    at most one plan hits the external routers at a time, server-wide;
    identical queued/running requests dedupe to the same job id. Jobs live
    only as long as the process (results are also disk-cached by plan()).
    """

    def __init__(self, plan_fn, max_queued=8, keep=100):
        self.plan_fn = plan_fn  # swappable (tests)
        self.max_queued = int(max_queued)
        self._keep = int(keep)
        self._jobs = {}
        self._q = queue.Queue()
        self._lock = threading.Lock()
        self._seq = 0
        self._worker = None

    def submit(self, params):
        """Returns (job_id, deduped). Raises QueueFull at capacity."""
        key = json.dumps(params, sort_keys=True, default=str)
        with self._lock:
            for jid, j in self._jobs.items():
                if j["_key"] == key and j["state"] in ("queued", "running"):
                    return jid, True
            active = sum(1 for j in self._jobs.values()
                         if j["state"] in ("queued", "running"))
            if active >= self.max_queued:
                raise QueueFull("plan queue full (%d active)" % active)
            self._seq += 1
            jid = "rpj-%d" % self._seq
            self._jobs[jid] = {"id": jid, "state": "queued", "params": dict(params),
                               "progress": None, "result": None, "error": None,
                               "created_utc": _now_iso(), "_key": key}
            self._q.put(jid)
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(target=self._run,
                                                name="plan-jobs", daemon=True)
                self._worker.start()
            return jid, False

    def get(self, job_id):
        with self._lock:
            j = self._jobs.get(job_id)
            if j is None:
                return None
            return {k: v for k, v in j.items() if k != "_key"}

    def _run(self):
        while True:
            jid = self._q.get()
            with self._lock:
                j = self._jobs.get(jid)
                if j is None or j["state"] != "queued":
                    continue
                j["state"] = "running"
                params = dict(j["params"])

            def progress(msg, _jid=jid):
                with self._lock:
                    jj = self._jobs.get(_jid)
                    if jj is not None:
                        jj["progress"] = str(msg)

            try:
                result = self.plan_fn(params, progress=progress)
            except Exception as e:  # noqa: BLE001 - job-level isolation
                with self._lock:
                    j["state"] = "error"
                    j["error"] = "%s: %s" % (type(e).__name__, e)
                continue
            with self._lock:
                j["state"] = "done"
                j["result"] = result
            self._prune()

    def _prune(self):
        with self._lock:
            if len(self._jobs) <= self._keep:
                return
            done = [jid for jid, j in self._jobs.items()
                    if j["state"] in ("done", "error")]
            done.sort(key=lambda jid: self._jobs[jid]["created_utc"])
            for jid in done[:len(self._jobs) - self._keep]:
                self._jobs.pop(jid, None)


# ---------------------------------------------------------------- CLI (ops)

def main(argv=None):
    ap = argparse.ArgumentParser(description="Deterministic cell-collection route optimizer.")
    ap.add_argument("origin", help="address or 'lat,lon'")
    ap.add_argument("destination", help="address or 'lat,lon'")
    ap.add_argument("--budget", type=float, default=10.0,
                    help="%% over ideal round-trip distance (default 10)")
    ap.add_argument("--server", default="http://127.0.0.1:8000",
                    help="wardriving server base URL (collected-cell source)")
    ap.add_argument("--osrm", default=None,
                    help="OSRM base URL (default: $WARD_OSRM_URL, else public demo router)")
    ap.add_argument("--out", default=None, help="optional JSON dump path")
    ap.add_argument("--no-cache", action="store_true", help="ignore the whole-result cache")
    for k, v in DEFAULTS.items():
        if isinstance(v, bool):
            ap.add_argument("--" + k.replace("_", "-"), action="store_true", default=v)
        else:
            ap.add_argument("--" + k.replace("_", "-"), type=type(v), default=v)
    args = ap.parse_args(argv)

    sp = {k: getattr(args, k) for k in DEFAULTS}
    collected = fetch_collected(args.server)
    print("collected cells: %d (targets = cells NOT in this set)" % len(collected))
    result = plan(args.origin, args.destination, args.budget, collected,
                  osrm_base=args.osrm, use_cache=not args.no_cache,
                  progress=print, log=print, **sp)
    if args.out:
        with open(args.out, "w") as f:
            json.dump(result, f, indent=1)
    print("=== ROUTE ===")
    print("  %.2f mi (%.1f%% of ideal %.2f mi; budget %.2f mi) — %s"
          % (result["miles"], result["pct_of_ideal"], result["ideal_mi"],
             result["budget_mi"],
             "WITHIN BUDGET" if result["within_budget"] else "OVER BUDGET"))
    print("  NEW cells: %d (of %d touched)" % (result["new_cells"], result["cells_touched"]))
    if result["roads"]:
        print("  roads: " + ", ".join("%s %.1fmi" % (r["name"], r["miles"])
                                      for r in result["roads"]))
    print("  Google Maps: %s" % result["google_maps_url"])
    if args.out:
        print("  JSON: %s" % args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())