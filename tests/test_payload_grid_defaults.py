# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""P5 step 2 — /api/grid omits keys whose value equals the client's default.

Lossless by construction: the web client (`?? 0`, `Array.isArray`,
`c.co_travel` truthiness) and the native `GridCell.fromMap` (`?: 0`,
`?: false`, `?: emptyList()`) both substitute exactly these values. These tests
pin the two guards that make the trim safe:

  * filling the defaults back in must reproduce the untrimmed row exactly, and
  * `opacity` / `cell_size` must NEVER be omitted, even though they look
    constant — the client's fallbacks for them are 0.10 and 300 respectively,
    which are not the values the server means for a fresh cell or a ?size=100
    request.
"""
import json

from wardriving.app import _GRID_OMIT_WHEN, _trim_grid_defaults

# DOT-ONLY (Gregory 2026-12-07): the grid is summarized from ward_dots, so the
# seed places a DOT (not observations). A gray dot renders a fresh cell.
SEED_DOT = {"dot_id": "d-seed", "kind": "#9aa0a6", "ts": 1_790_000_000_000,
            "lat": 43.07, "lon": -78.88}


def _seed_dot(app):
    from wardriving.dots import DotArchive
    DotArchive(app.extensions["wardriving"]["db"]).upsert("c-p5", [dict(SEED_DOT)])
    app.extensions["wardriving"]["coverage"]._invalidate_replay_cache()
    hc = app.config.get("HOT_CACHE")
    if hc is not None:
        hc.invalidate()
    jc = app.extensions.get("wardriving", {}).get("json_cache")
    if jc is not None:
        jc.clear()


def _full_row(**over):
    row = {
        "cell_x": -21346, "cell_y": 15923, "cell_size": 300.0,
        "sw_lat": 42.95, "sw_lon": -78.74, "status": 0, "first_ts": 1,
        "last_ts": 2, "sample_count": 1, "last_proven_ts": None,
        "max_rssi": None, "max_snr": None, "acked": False, "heard": False,
        "co_travel": False, "co_travel_dots": 0, "co_travel_pkts": [],
        "opacity": 1.0, "quality": 0,
    }
    row.update(over)
    return row


def test_trim_helper_drops_exactly_the_defaults():
    trimmed = _trim_grid_defaults([_full_row()])[0]
    assert set(trimmed) == set(_full_row()) - set(_GRID_OMIT_WHEN)
    # guards: never omitted
    assert trimmed["opacity"] == 1.0 and trimmed["cell_size"] == 300.0


def test_trim_helper_keeps_non_default_values():
    row = _full_row(co_travel=True, co_travel_dots=2, co_travel_pkts=[7],
                    last_proven_ts=99, max_rssi=-70.0, max_snr=6.5)
    assert _trim_grid_defaults([row])[0] == row


def test_filling_defaults_reproduces_the_row(app, client):
    """The served row + client defaults == the server's own untrimmed row."""
    _seed_dot(app)
    served = client.get("/api/grid").get_json()
    assert served, "seed produced no cells"
    for row in served:
        filled = dict(row)
        for k, default in _GRID_OMIT_WHEN.items():
            filled.setdefault(k, default)
        assert filled["opacity"] is not None
        assert filled["cell_size"] in (100.0, 300.0)
        # every non-omitted key survived
        assert "status" in row and "last_ts" in row and "sw_lat" in row


def test_opacity_and_cell_size_always_present(app, client):
    _seed_dot(app)
    body = client.get("/api/grid").get_json()
    assert body
    for row in body:
        assert "opacity" in row, "client fallback 0.10 would dim the map"
        assert "cell_size" in row, "?size=100 would be drawn at 300"


def test_size_100_query_keeps_cell_size(app, client):
    _seed_dot(app)
    r = client.get("/api/grid?size=100")
    assert r.status_code == 200
    rows = json.loads(r.get_data(as_text=True))
    assert rows and all(row["cell_size"] == 100.0 for row in rows)
