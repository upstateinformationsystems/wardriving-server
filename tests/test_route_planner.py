# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Route planner (/plan/) — offline unit + API tests.

Headless and OFFLINE by construction: the planner's router, geocoder and
collected-cell set are injected (FakeRouter / fake geocode / explicit sets),
so nothing here touches the network. The live path (real OSRM + Census +
served grid) is covered by the evidence-file gates in
gates/route-planner-web.md against the DEV instance.
"""

import threading
import time

import pytest

from wardriving import routeplanner


# ---------------------------------------------------------------- fakes

class FakeRouter:
    """Straight-line synthetic router: distance = factor * great-circle path;
    geometry = dense straight samples ([lon, lat], like OSRM GeoJSON).
    Counts calls so cache tests can prove the router was never touched."""

    def __init__(self, factor=1.25):
        self.factor = factor
        self.calls = 0
        self.table_calls = 0
        self.cache_hits = 0

    def table(self, pts):
        """Synthetic /table: pairwise great-circle * factor, like route()."""
        self.table_calls += 1
        n = len(pts)
        distances = [[0.0] * n for _ in range(n)]
        for i in range(n):
            for j in range(n):
                if i != j:
                    distances[i][j] = routeplanner.hav_m(pts[i], pts[j]) * self.factor
        return {"distances": distances, "durations": None}

    def route(self, pts, steps=False):
        self.calls += 1
        total = 0.0
        geometry = []
        for a, b in zip(pts, pts[1:]):
            d = routeplanner.hav_m(a, b) * self.factor
            total += d
            n = max(2, int(d / 150))
            for i in range(n + 1):
                t = i / n
                geometry.append([a[1] + (b[1] - a[1]) * t,
                                 a[0] + (b[0] - a[0]) * t])
        return {"distance_m": total, "geometry": geometry,
                "steps": ([{"name": "Fake Road", "distance_m": total}] if steps else None)}


GEO = {"home": (42.965, -78.778), "shop": (43.031, -78.697)}


def fake_geocode(addr):
    if str(addr).strip().lower() in GEO:
        return GEO[str(addr).strip().lower()]
    raise routeplanner.PlanError("geocode failed for %r" % addr)


def boom_geocode(addr):
    raise AssertionError("geocoder must not be called for 'lat,lon' input")


def _plan(router=None, budget_pct=10.0, collected=frozenset(), **kw):
    kw.setdefault("geocode_fn", fake_geocode)
    kw.setdefault("router", router or FakeRouter())
    return routeplanner.plan("home", "shop", budget_pct, collected=collected, **kw)


def _strip(res):
    r = dict(res)
    r.pop("generated_utc", None)
    return r


# ---------------------------------------------------------------- unit

def test_grid_parity_with_coverage():
    """Planner cell keys/centers must equal the authoritative coverage.py math."""
    from wardriving.coverage import latlon_to_cell
    g = routeplanner.Grid(300.0)
    for lat, lon in [(42.965210501777, -78.778450684834),
                     (43.031294874216, -78.697013516753),
                     (0.0, 0.0), (-45.5, 170.2)]:
        assert g.cell(lat, lon) == latlon_to_cell(lat, lon, 300.0)
    cx, cy = -21355, 15925
    assert g.cell(*g.center(cx, cy)) == (cx, cy)  # center round-trips


def test_plan_basic_shape_and_budget(tmp_path):
    r = _plan(cache_dir=str(tmp_path), use_cache=False)
    assert r["within_budget"] is True
    assert r["miles"] <= r["budget_mi"] + 0.01
    assert r["new_cells"] >= 1
    assert r["cells_touched"] >= r["new_cells"]
    url = r["google_maps_url"]
    assert "google.com/maps/dir" in url
    # loop link: the SAME start string is both origin and destination
    assert url.count("origin=") == 1 and "destination=" in url
    kinds = {f["properties"]["kind"] for f in r["geojson"]["features"]}
    assert {"route", "new_cell", "waypoint", "origin", "destination"} <= kinds
    # new-cell polygons are closed rings of 5 [lon, lat] pairs
    poly = next(f for f in r["geojson"]["features"]
                if f["properties"]["kind"] == "new_cell")
    ring = poly["geometry"]["coordinates"][0]
    assert len(ring) == 5 and ring[0] == ring[-1]


def test_plan_apple_maps_url_shape_and_loop(tmp_path):
    import urllib.parse
    r = _plan(cache_dir=str(tmp_path), use_cache=False)
    assert "apple_maps_url" in r
    url = r["apple_maps_url"]
    assert url.startswith("https://maps.apple.com/directions?")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    # loop: source == destination == origin coords
    assert q["source"] == q["destination"]
    assert q["source"][0] == "%.6f,%.6f" % tuple(r["origin"]["latlon"])
    assert q["mode"] == ["driving"]
    # waypoints = the plan's stops (all of waypoints_latlon, in route order)
    # PLUS geometry-sampled forcing points so the maps app follows the
    # surveyed path instead of re-routing its own; capped for URL limits
    wps = q["waypoint"]
    stops = ["%.6f,%.6f" % tuple(p) for p in r["waypoints_latlon"]]
    for s in stops:
        assert s in wps
    idx = [wps.index(s) for s in stops]
    assert idx == sorted(idx)  # route order preserved
    assert len(wps) >= len(stops)
    assert len(wps) <= routeplanner.MAPS_URL_MAX_WAYPOINTS


def test_maps_route_waypoints_sampling_and_order():
    """Geometry sampling adds forcing points between plan stops, route order."""
    geom = [[-78.9 + i * 0.002, 42.9] for i in range(51)]  # [lon, lat] eastward line
    pts = [(42.9, -78.9), (42.905, -78.8), (42.9, -78.7)]   # O, mid stop, O
    wps = routeplanner._maps_route_waypoints(pts, geom)
    assert (42.905, -78.8) in wps                     # plan stop kept
    assert len(wps) > 1                               # forcing points added
    assert len(wps) <= routeplanner.MAPS_URL_MAX_WAYPOINTS
    lons = [p[1] for p in wps]
    assert lons == sorted(lons)                       # ordered along the route


def test_maps_route_waypoints_keep_return_leg_duplicates():
    """Out-and-back loop: return-leg samples share coordinates with the
    outbound ones but sit at different route positions — they must be kept
    so the return leg is forced along the corridor (the first cut of the
    dedupe dropped them, leaving the 3.2-mi return leg waypoint-free)."""
    out = [[-78.9 + i * 0.002, 42.9] for i in range(26)]   # -78.9 -> -78.85
    geom = out + out[-2::-1]                               # mirror back to start
    pts = [(42.9, -78.9), (42.9, -78.85), (42.9, -78.9)]  # O, apex stop, O
    wps = routeplanner._maps_route_waypoints(pts, geom)
    coords = ["%.6f,%.6f" % p for p in wps]
    assert len(coords) != len(set(coords))  # return-leg duplicates kept
    assert (42.9, -78.85) in wps            # apex stop kept
    assert len(wps) <= routeplanner.MAPS_URL_MAX_WAYPOINTS


def test_maps_route_waypoints_no_geometry_falls_back():
    pts = [(42.9, -78.9), (42.905, -78.8), (42.9, -78.7)]
    assert routeplanner._maps_route_waypoints(pts, None) == [(42.905, -78.8)]
    assert routeplanner._maps_route_waypoints(pts, []) == [(42.905, -78.8)]


def test_maps_route_waypoints_cap_prefers_plan_stops():
    geom = [[-78.9 + i * 0.001, 42.9] for i in range(101)]
    pts = ([(42.9, -78.9)] + [(42.9, -78.9 + i * 0.001) for i in range(1, 11)]
           + [(42.9, -78.7)])
    wps = routeplanner._maps_route_waypoints(pts, geom)
    assert len(wps) == 10  # 10 plan stops > cap 8: all kept, no samples


def test_maps_route_waypoints_deterministic():
    geom = [[-78.9 + i * 0.002, 42.9] for i in range(51)]
    pts = [(42.9, -78.9), (42.905, -78.8), (42.9, -78.7)]
    assert (routeplanner._maps_route_waypoints(pts, geom)
            == routeplanner._maps_route_waypoints(pts, geom))


def test_maps_url_google_with_geometry_waypoints():
    import urllib.parse
    geom = [[-78.9 + i * 0.002, 42.9] for i in range(51)]
    pts = [(42.9, -78.9), (42.905, -78.8), (42.9, -78.7)]
    u = routeplanner.maps_url("65 Pearl St, Buffalo, NY", pts, geom)
    q = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
    wps = q["waypoints"][0].split("|")
    assert len(wps) <= routeplanner.MAPS_URL_MAX_WAYPOINTS
    assert "42.905000,-78.800000" in wps  # plan stop present


def test_apple_maps_url_builder_no_waypoints():
    import urllib.parse
    u = routeplanner.apple_maps_url((42.965, -78.778),
                                    [(42.965, -78.778), (43.031, -78.697)])
    q = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
    assert "waypoint" not in q
    assert q["source"] == q["destination"] == ["42.965000,-78.778000"]
    assert q["mode"] == ["driving"]


def test_plan_apple_maps_url_deterministic(tmp_path):
    r1 = _plan(cache_dir=str(tmp_path), use_cache=False)
    r2 = _plan(cache_dir=str(tmp_path), use_cache=False)
    assert r1["apple_maps_url"] == r2["apple_maps_url"]
    assert _strip(r1) == _strip(r2)


def test_plan_deterministic(tmp_path):
    r1 = _plan(cache_dir=str(tmp_path), use_cache=False)
    r2 = _plan(cache_dir=str(tmp_path), use_cache=False)
    assert _strip(r1) == _strip(r2)


def test_result_cache_short_circuits(tmp_path):
    router1 = FakeRouter()
    r1 = _plan(router=router1, cache_dir=str(tmp_path), use_cache=True)
    assert r1["cached"] is False and router1.calls > 0
    router2 = FakeRouter()
    r2 = _plan(router=router2, cache_dir=str(tmp_path), use_cache=True)
    assert r2["cached"] is True
    assert router2.calls == 0  # identical inputs+collected => router untouched
    assert r2["miles"] == r1["miles"] and r2["new_cells"] == r1["new_cells"]


def test_all_collected_means_zero_new(tmp_path):
    """Pre-collect a wide box around the corridor => no targets => 0 new."""
    big = {(cx, cy) for cx in range(-21400, -21300)
           for cy in range(15880, 15990)}
    r = _plan(collected=big, cache_dir=str(tmp_path), use_cache=False)
    assert r["new_cells"] == 0
    assert r["within_budget"] is True


def test_latlon_inputs_skip_geocoder(tmp_path):
    r = routeplanner.plan("42.965,-78.778", "43.031,-78.697", 10.0,
                          collected=set(), router=FakeRouter(),
                          geocode_fn=boom_geocode,
                          cache_dir=str(tmp_path), use_cache=False)
    assert r["within_budget"] is True
    assert r["origin"]["latlon"] == [42.965, -78.778]


def test_tight_budget_gate_holds(tmp_path):
    r = _plan(cache_dir=str(tmp_path), use_cache=False, budget_pct=5.0)
    assert r["miles"] <= r["ideal_mi"] * 1.05 + 0.02


def test_unknown_search_param_rejected(tmp_path):
    with pytest.raises(routeplanner.PlanError):
        _plan(cache_dir=str(tmp_path), use_cache=False, bogus_param=1)


def test_geocode_failure_raises_plan_error(tmp_path):
    with pytest.raises(routeplanner.PlanError):
        routeplanner.plan("nowhere-special-xyz", "shop", 10.0, collected=set(),
                          router=FakeRouter(), geocode_fn=fake_geocode,
                          cache_dir=str(tmp_path), use_cache=False)


def test_search_zero_network_calls(tmp_path):
    """Matrix search: exactly ONE /table call and <=3 /route calls total
    (winner geometry + road names), regardless of search size."""
    router = FakeRouter()
    r = _plan(router=router, cache_dir=str(tmp_path), use_cache=False)
    assert r["within_budget"] is True
    assert router.table_calls == 1, router.table_calls
    assert r["table_calls"] == 1
    assert router.calls <= 3, router.calls
    assert router.calls >= 1


# ---------------------------------------------------------------- budget re-gate

class DeltaRouter(FakeRouter):
    """/table legs systematically BELOW /route geometry (via-routing delta):
    table factor 1.25, real-route factor 1.3125 (+5%). The matrix search
    gates on the table estimate, so pre-fix the winner's real geometry
    leaks over the cap (within_budget False) even when within-cap
    candidates exist."""

    def __init__(self, table_factor=1.25, route_factor=1.3125):
        super().__init__(factor=table_factor)
        self.route_factor = route_factor

    def _route_factor(self, pts):
        return self.route_factor

    def route(self, pts, steps=False):
        saved = self.factor
        self.factor = self._route_factor(pts)
        try:
            return super().route(pts, steps=steps)
        finally:
            self.factor = saved


class WaypointPenaltyRouter(DeltaRouter):
    """Detour loops (pts > 3, i.e. via a waypoint) measure 8% over the
    table factor in real geometry; the bare ideal loop only 1% over."""

    def _route_factor(self, pts):
        return 1.3375 if len(pts) > 3 else 1.2625  # table 1.25


def test_regate_table_route_delta_stays_within_budget(tmp_path):
    router = DeltaRouter()
    r = _plan(router=router, cache_dir=str(tmp_path), use_cache=False,
              budget_pct=10.0)
    assert r["within_budget"] is True
    assert r["miles"] <= r["budget_mi"] + 0.01
    # re-gate rescored extra candidates on real geometry
    assert router.calls > 3, router.calls


def test_regate_falls_back_to_ideal_loop(tmp_path):
    # Every detour loop leaks on real geometry; only the ideal loop fits.
    r = _plan(router=WaypointPenaltyRouter(), cache_dir=str(tmp_path),
              use_cache=False, budget_pct=10.0)
    assert r["within_budget"] is True
    # fell back to the ideal loop [O, D, O]: its only mid point is D
    assert r["waypoints_latlon"] == [r["destination"]["latlon"]]


def test_regate_measured_minimum_is_honest_leak(tmp_path):
    # Uniform +12% real-vs-table delta: even the ideal loop measures
    # over a +10% cap, so the only permitted leak is the
    # measured-minimum candidate, honestly flagged.
    r = _plan(router=DeltaRouter(route_factor=1.40), cache_dir=str(tmp_path),
              use_cache=False, budget_pct=10.0)
    assert r["within_budget"] is False
    assert r["miles"] > r["budget_mi"]


def test_regate_deterministic(tmp_path):
    r1 = _plan(router=DeltaRouter(), cache_dir=str(tmp_path), use_cache=False,
               budget_pct=10.0)
    r2 = _plan(router=DeltaRouter(), cache_dir=str(tmp_path), use_cache=False,
               budget_pct=10.0)
    assert _strip(r1) == _strip(r2)


def test_table_matrix_unreachable_leg_is_none(tmp_path):
    """A None (unreachable) entry in the table rejects that leg, not 0."""
    class NullRouter(FakeRouter):
        def table(self, pts):
            d = super().table(pts)
            d["distances"][0][1] = None
            return d

    # O->D unreachable in the table => ideal leg fails => PlanError
    with pytest.raises(routeplanner.PlanError):
        _plan(router=NullRouter(), cache_dir=str(tmp_path), use_cache=False)


# ---------------------------------------------------------------- PlanJobs

def _wait(jobs, jid, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        j = jobs.get(jid)
        if j and j["state"] in ("done", "error"):
            return j
        time.sleep(0.01)
    raise AssertionError("job %s never finished" % jid)


def test_jobs_done_with_progress():
    def fn(params, progress=None):
        if progress:
            progress("stub phase")
        return {"ok": 1, "echo": params}

    jobs = routeplanner.PlanJobs(fn)
    jid, deduped = jobs.submit({"a": 1})
    assert deduped is False
    j = _wait(jobs, jid)
    assert j["state"] == "done"
    assert j["result"]["ok"] == 1 and j["result"]["echo"] == {"a": 1}
    assert j["progress"] == "stub phase"
    assert "_key" not in j  # internal key never leaks through get()


def test_jobs_error_isolated():
    def fn(params, progress=None):
        raise ValueError("boom")

    jobs = routeplanner.PlanJobs(fn)
    jid, _ = jobs.submit({"a": 1})
    j = _wait(jobs, jid)
    assert j["state"] == "error" and "boom" in j["error"]
    assert jobs.get("rpj-nope") is None


def test_jobs_dedupe_and_queue_cap():
    gate = threading.Event()

    def slow(params, progress=None):
        gate.wait(5)
        return {"ok": 1}

    jobs = routeplanner.PlanJobs(slow, max_queued=2)
    j1, _ = jobs.submit({"n": 1})
    time.sleep(0.05)  # let the worker pick j1 up
    j1b, deduped = jobs.submit({"n": 1})
    assert deduped is True and j1b == j1
    jobs.submit({"n": 2})  # second slot
    with pytest.raises(routeplanner.QueueFull):
        jobs.submit({"n": 3})
    gate.set()


# ---------------------------------------------------------------- API

def test_plan_page_served(client):
    r = client.get("/plan/")
    assert r.status_code == 200
    assert b'id="plan-form"' in r.data


def test_plan_api_validation(client):
    base = "/api/route/plan"
    assert client.post(base, json={"origin": "x"}).status_code == 400
    assert client.post(base, json={"destination": "y"}).status_code == 400
    assert client.post(base, json={"origin": "", "destination": "y"}).status_code == 400
    assert client.post(base, json={"origin": "x", "destination": "y",
                                   "budget_pct": 99}).status_code == 400
    assert client.post(base, json={"origin": "x", "destination": "y",
                                   "budget_pct": -1}).status_code == 400
    assert client.post(base, json={"origin": "x", "destination": "y",
                                   "budget_pct": "abc"}).status_code == 400
    assert client.post(base, json={"origin": "x" * 201,
                                   "destination": "y"}).status_code == 400
    assert client.post(base, data="not json",
                       content_type="text/plain").status_code == 400


def test_plan_api_flow_with_stub(app, client):
    jobs = app.extensions["wardriving"]["plan_jobs"]

    def stub(params, progress=None):
        if progress:
            progress("stub phase")
        return {"miles": 1.0, "new_cells": 2, "within_budget": True,
                "google_maps_url": "https://example.invalid/loop",
                "geojson": {"type": "FeatureCollection", "features": []}}

    jobs.plan_fn = stub
    r = client.post("/api/route/plan",
                    json={"origin": "home", "destination": "shop", "budget_pct": 10})
    assert r.status_code == 202
    jid = r.get_json()["job_id"]
    j = _wait(jobs, jid)
    assert j["state"] == "done"
    assert j["result"]["new_cells"] == 2
    assert j["progress"] == "stub phase"
    assert client.get("/api/route/plan/" + jid).status_code == 200
    assert client.get("/api/route/plan/rpj-nope").status_code == 404


# ---------------------------------------------------------------- WARD_OSRM_URL

def test_osrm_url_unset_defaults_public(monkeypatch):
    monkeypatch.delenv("WARD_OSRM_URL", raising=False)
    assert routeplanner.osrm_base_from_env() == routeplanner.OSRM_DEFAULT
    assert routeplanner.Router().base == routeplanner.OSRM_DEFAULT


def test_osrm_url_set_uses_env(monkeypatch):
    monkeypatch.setenv("WARD_OSRM_URL", "http://127.0.0.1:5000/")
    assert routeplanner.osrm_base_from_env() == "http://127.0.0.1:5000"
    assert routeplanner.Router().base == "http://127.0.0.1:5000"


def test_osrm_url_empty_falls_back(monkeypatch):
    monkeypatch.setenv("WARD_OSRM_URL", "   ")
    assert routeplanner.osrm_base_from_env() == routeplanner.OSRM_DEFAULT


def test_osrm_url_explicit_arg_wins_over_env(monkeypatch, tmp_path):
    monkeypatch.setenv("WARD_OSRM_URL", "http://127.0.0.1:5000")
    r = routeplanner.Router("http://example.invalid")
    assert r.base == "http://example.invalid"
    # plan() with an injected router still resolves (cache key) without error
    out = _plan(cache_dir=str(tmp_path), use_cache=False)
    assert out["within_budget"] is True