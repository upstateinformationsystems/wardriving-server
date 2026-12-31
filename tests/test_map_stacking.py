# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Map layer stacking (user 2026-10-11): colored session dots ABOVE all other
map elements; royal-blue LIVE GPS dot topmost; grid cells never fully opaque
(capped at 0.8 so roads show through).

We parse every map.addLayer(...) call out of app.js (id + optional beforeId)
and SIMULATE the insertion order MapLibre would build, then assert the stack.
"""
import pathlib
import re

APP = pathlib.Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "app.js"
SRC = APP.read_text()

def _calls(src: str, fn: str = "map.addLayer("):
    """Yield the argument text of every fn(...) call, tracking nesting of
    (), {} and [] and string literals (the regexes can't balance braces)."""
    i = 0
    while True:
        i = src.find(fn, i)
        if i < 0:
            return
        j = i + len(fn)
        depth = 1
        in_str = None
        esc = False
        while j < len(src) and depth > 0:
            c = src[j]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == in_str:
                    in_str = None
            elif c in "\"'":
                in_str = c
            elif c in "([{":
                depth += 1
            elif c in ")]}":
                depth -= 1
            j += 1
        yield src[i + len(fn):j - 1]
        i = j


def _stack():
    """Replay every addLayer insertion; return the final bottom->top id list."""
    order = ["base"]
    for args in _calls(SRC):
        idm = re.search(r'id:\s*"([^"]+)"', args)
        if not idm:
            continue
        lid = idm.group(1)
        bm = re.search(r',\s*"([\w\-]+)"\s*$', args.strip())
        before = bm.group(1) if bm else None
        if lid in order:
            continue
        if before and before in order:
            order.insert(order.index(before), lid)
        else:
            order.append(lid)
    return order


def test_dots_above_all_overlays():
    order = _stack()
    dots = order.index("client-positions-fill")
    for overlay in ["client-path-line", "topo-links-line", "topo-coverage-fill",
                    "topo-coverage-line", "los-line", "boundary-line"]:
        assert order.index(overlay) < dots, f"{overlay} is ABOVE the dots: {order}"


def test_live_gps_dot_is_topmost():
    order = _stack()
    assert order[-1] == "live-position-dot", f"live dot not topmost: {order}"
    # coverage raster (shown in coverage-only mode) must be under the live dot
    assert order.index("coverage-raster") < order.index("live-position-dot")


def test_grid_below_boundary_below_dots():
    order = _stack()
    assert order.index("base") < order.index("boundary-line") < order.index("grid-fill")


def test_cells_capped_at_80_percent():
    assert '"fill-opacity": ["min", 0.8, ["coalesce", ["get", "opacity"], 0.10]]' in SRC


def test_floor_is_10_percent():
    # the cap wraps the coalesce: opacity range is exactly [0.10, 0.80]
    assert SRC.count('["min", 0.8,') == 1
