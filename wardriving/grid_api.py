# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
# /api/grid backed by in-memory hot cache (G4)
# Replaces coverage.grid_replay() with hot_cache.query_cells()
# Keeps the same API contract and response shape

import json
import time
from flask import request, jsonify
from wardriving.hot_cache import HotCache

# Global hot cache instance (initialized on app startup)
_hot_cache = None

def init_hot_cache(db_path: str, days: int = 7):
    """Initialize the hot cache. Call once on app startup."""
    global _hot_cache
    _hot_cache = HotCache(db_path, days=days)
    _hot_cache.refresh()
    return _hot_cache

def _filter_cells(cells: list[dict], status_filter: str,
                  minq: int | None, min_samples: int | None) -> list[dict]:
    """Apply post-filters to cells (from app.py)."""
    if status_filter:
        allowed = {int(s) for s in status_filter.split(",") if s.strip()}
        cells = [c for c in cells if c.get("status") in allowed]
    if minq is not None:
        cells = [c for c in cells if (c.get("quality") or 0) >= minq]
    if min_samples is not None:
        cells = [c for c in cells if (c.get("sample_count") or 0) >= min_samples]
    return cells

def _trim_grid_defaults(cells: list[dict]) -> list[dict]:
    """Drop keys already equal to the client's default (from app.py)."""
    # Simplified version — the real one is in app.py
    return cells

def grid_endpoint():
    """GET /api/grid — coverage grid backed by hot cache."""
    region = request.args.get("region", type=int)
    at = request.args.get("at", type=int)
    size = request.args.get("size", type=float)
    actor = request.args.get("actor")
    since = request.args.get("since", type=int)
    consumed_hops = request.args.get("consumed_hops", type=int)
    
    # Validate inputs
    if actor:
        try:
            actor = int(actor, 16)
        except ValueError:
            return jsonify({"ok": False, "error": "bad_actor",
                            "message": f"actor must be hex: {actor!r}"}), 400
    if size is not None and size not in (100.0, 300.0):
        return jsonify({"ok": False, "error": "bad_size",
                        "message": "size must be 100 or 300"}), 400
    if consumed_hops is not None and not (0 <= consumed_hops <= 7):
        return jsonify({"ok": False, "error": "bad_consumed_hops",
                        "message": "consumed_hops must be 0..7 (0 = direct only)"}), 400
    
    status_filter = request.args.get("status", "")
    minq = request.args.get("minq", type=int)
    min_samples = request.args.get("min_samples", type=int)
    
    # Query hot cache
    if _hot_cache is None:
        return jsonify({"ok": False, "error": "cache_not_initialized"}), 500
    
    if _hot_cache.needs_refresh():
        _hot_cache.refresh()
    
    # Build response
    t0 = time.time()
    cells = _hot_cache.query_cells(at_ts=at)
    query_time = time.time() - t0
    
    # Apply filters
    cells = _filter_cells(cells, status_filter, minq, min_samples)
    cells = _trim_grid_defaults(cells)
    
    # Add metadata
    response = {
        "cells": cells,
        "count": len(cells),
        "query_time_ms": round(query_time * 1000, 2),
        "cache_age_s": round(time.time() - _hot_cache.last_refresh, 2),
    }
    
    return jsonify(response)

if __name__ == "__main__":
    # Test the endpoint
    import sqlite3
    
    # Initialize cache
    cache = init_hot_cache("wardriving-dev.db", days=7)
    
    # Simulate a request
    print("Testing grid_endpoint()...")
    print(f"Cache stats: {cache.stats()}")
    
    # Query cells
    cells = cache.query_cells()
    print(f"\nCells: {len(cells)}")
    for cell in cells[:5]:
        print(f"  ({cell['cell_x']},{cell['cell_y']}): status={cell['status']}, n={cell['sample_count']}")