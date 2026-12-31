# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Ride bucketing + stats over observations.

A "ride" is a time-bucketed wardriving session for one actor: contiguous
observations (same actor) with no gap larger than RIDE_GAP_MS, so coverage can
be analysed per session.
"""
from __future__ import annotations

RIDE_GAP_MS = 120_000  # 2 minutes silence ends a ride


def bucket_rides(rows, gap_ms: int = RIDE_GAP_MS):
    """Group observation rows (dicts with 'actor_node' + 'ts') into rides.

    Returns list of rides: {actor_node, start_ts, end_ts, count, id(hash)}.
    """
    # stable sort by (actor, ts)
    rows = sorted(rows, key=lambda r: (r.get("actor_node") or 0, r.get("ts", 0)))
    rides = []
    cur = None
    for r in rows:
        actor = r.get("actor_node")
        ts = r.get("ts", 0)
        if cur and cur["actor_node"] == actor and (ts - cur["end_ts"]) <= gap_ms:
            cur["end_ts"] = max(cur["end_ts"], ts)
            cur["count"] += 1
        else:
            if cur:
                rides.append(cur)
            cur = {"actor_node": actor, "start_ts": ts, "end_ts": ts, "count": 1,
                   "id": f"{actor}-{ts}"}
    if cur:
        rides.append(cur)
    return rides


def compute_stats(rows, grid_count: int, node_count: int):
    """Aggregate high-level stats over observation rows."""
    n = len(rows)
    if n == 0:
        return {"observations": 0, "grid_cells": grid_count, "nodes": node_count,
                "distinct_drivers": 0, "drops": 0, "hop_counts": {},
                "avg_rssi": None, "avg_snr": None, "rides": 0}
    rssis = [r["rssi"] for r in rows if r.get("rssi") is not None]
    snrs = [r["snr"] for r in rows if r.get("snr") is not None]
    drops = sum(1 for r in rows if r.get("rssi") is None)
    hops = {}
    for r in rows:
        h = r.get("hops")
        if h is not None:
            hops[int(h)] = hops.get(int(h), 0) + 1
    rides = bucket_rides(rows)
    return {
        "observations": n,
        "grid_cells": grid_count,
        "nodes": node_count,
        "distinct_drivers": len({r.get("actor_node") for r in rows if r.get("actor_node")}),
        "drops": drops,
        "hop_counts": {str(k): v for k, v in sorted(hops.items())},
        "avg_rssi": round(sum(rssis) / len(rssis), 1) if rssis else None,
        "avg_snr": round(sum(snrs) / len(snrs), 1) if snrs else None,
        "rides": len(rides),
    }
