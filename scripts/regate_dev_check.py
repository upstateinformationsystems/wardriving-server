#!/usr/bin/env python3
"""DEV-only verification for the budget re-gate (t_35d3624a).

Plans the three PROD reproduction pairs (65 Pearl St -> 1020 Humboldt Pkwy,
Buffalo) against the local self-hosted OSRM (WARD_OSRM_URL=http://127.0.0.1:5000)
at +20/+30/+50% and asserts every result is within budget. Requires the
local OSRM container and Census geocoder reachability; DEV only, never
against PROD. Usage: .venv/bin/python scripts/regate_dev_check.py
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from wardriving import routeplanner as rp


def main():
    cache = tempfile.mkdtemp()
    geo = os.path.join(cache, "geo.json")

    def gf(a):
        return rp.census_geocode(a, geo)

    for pct in (20.0, 30.0, 50.0):
        router = rp.Router("http://127.0.0.1:5000",
                           os.path.join(cache, "osrm%s.json" % pct),
                           pacing=0.0, max_calls=500)
        r = rp.plan("65 Pearl St, Buffalo, NY", "1020 Humboldt Pkwy, Buffalo, NY",
                    pct, collected=set(), router=router, geocode_fn=gf,
                    cache_dir=cache, use_cache=False)
        print("pct=%.0f miles=%.2f budget_mi=%.2f ideal=%.2f within=%s new=%d calls=%d"
              % (pct, r["miles"], r["budget_mi"], r["ideal_mi"],
                 r["within_budget"], r["new_cells"], router.calls))
        assert r["within_budget"] is True, "budget +%s%% leaked: %s" % (pct, r)
        assert r["miles"] <= r["budget_mi"] + 0.01
    print("REGATE-DEV-OK")


if __name__ == "__main__":
    main()
