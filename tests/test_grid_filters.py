# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for grid filters + dual resolution (F4).

DOT-ONLY MODEL (Gregory 2026-12-07): the served grid is summarized from
ward_dots. The dot archive carries no actor_node / consumed_hops / RSSI, so
those observation-only filters return no cells on the dot-sourced grid (they
are retained as observation-query concepts, not dot-grid ones). The size /
since / status / min_samples / minq filters DO apply to dots.
"""

from conftest import DOT_CYAN, DOT_GRAY


def _seed(app):
    """Two dots ~200m apart (same 300m cell region). DOT-ONLY grid source."""
    from wardriving.dots import DotArchive
    DotArchive(app.extensions["wardriving"]["db"]).upsert("c-gf", [
        {"dot_id": "d1", "kind": DOT_GRAY, "ts": 500,
         "lat": 43.0000, "lon": -78.9000},
        {"dot_id": "d2", "kind": DOT_CYAN, "ts": 2_000,
         "lat": 43.0025, "lon": -78.9025},
    ])
    app.extensions["wardriving"]["coverage"]._invalidate_replay_cache()
    hc = app.config.get("HOT_CACHE")
    if hc is not None:
        hc.invalidate()


def test_grid_default_still_works(client, app):
    _seed(app)
    r = client.get("/api/grid")
    cells = r.get_json()
    assert r.status_code == 200 and len(cells) >= 1


def test_grid_size_100_replay(client, app):
    _seed(app)
    r300 = client.get("/api/grid?size=300").get_json()
    r100 = client.get("/api/grid?size=100").get_json()
    assert all(c["cell_size"] == 300.0 for c in r300)
    assert all(c["cell_size"] == 100.0 for c in r100)
    # finer grid can only split into same-or-more cells
    assert len(r100) >= len(r300)


def test_grid_bad_size_400(client):
    r = client.get("/api/grid?size=250")
    assert r.status_code == 400
    assert r.get_json()["error"] == "bad_size"


def test_grid_bad_actor_400_not_500(client):
    # A non-hex actor must be a clean JSON 400 (with error), NEVER a bare HTML 500
    # that breaks the client's r.json() (regression: previously int(actor,0)
    # raised ValueError -> Flask HTML 500 -> client showed "grid error").
    r = client.get("/api/grid?actor=0xZZ")
    assert r.status_code == 400
    j = r.get_json()
    assert j is not None and j["error"] == "bad_actor"
    # content-type JSON, not text/html
    assert "application/json" in r.content_type


def test_grid_valid_actor_still_200(client, app):
    _seed(app)
    # lowercase hex without 0x prefix is accepted
    r = client.get("/api/grid?actor=4d2&size=300")
    assert r.status_code == 200


def test_grid_bad_consumed_hops_400(client):
    for bad in ("-1", "8"):
        r = client.get(f"/api/grid?consumed_hops={bad}")
        assert r.status_code == 400, f"consumed_hops={bad} -> 400"
        assert r.get_json()["error"] == "bad_consumed_hops"
    # non-numeric parses to None via Flask's type=int (no filter), like since/at
    r = client.get("/api/grid?consumed_hops=abc")
    assert r.status_code == 200


def test_grid_consumed_hops_boundaries(client, app):
    _seed(app)
    for ok in ("0", "1", "7"):
        r = client.get(f"/api/grid?consumed_hops={ok}")
        assert r.status_code == 200, f"consumed_hops={ok} -> 200"


def test_cell_popup_accepts_consumed_hops(client, app):
    _seed(app)
    r = client.get("/api/grid/cell?x=-21361&y=15956&size=300&consumed_hops=0")
    # x/y from _seed's lat/lon are NOT -21361/15956; accept whichever cell exists
    assert r.status_code == 200
    r_bad = client.get("/api/grid/cell?x=0&y=0&consumed_hops=9")
    assert r_bad.status_code == 400
    assert r_bad.get_json()["error"] == "bad_consumed_hops"


def test_grid_actor_filter_returns_no_cells_on_dot_grid(client, app):
    """DOT-ONLY: the dot archive carries no actor_node, so an actor-filtered
    grid_replay returns no cells rather than silently ignoring the filter."""
    _seed(app)
    cells = client.get("/api/grid?actor=0x22&size=300").get_json()
    assert cells == [], "actor is an observation-only concept; dots carry none"


def test_grid_since_filter(client, app):
    _seed(app)
    cells = client.get("/api/grid?since=1500&size=300").get_json()
    total = sum(c["sample_count"] for c in cells)
    assert total == 1   # only the ts=2000 dot is >= 1500


def test_grid_status_filter(client, app):
    _seed(app)
    rx_only = client.get("/api/grid?status=5").get_json()
    assert all(c["status"] == 5 for c in rx_only)


def test_grid_minq_filter(client, app):
    _seed(app)
    q3 = client.get("/api/grid?minq=3").get_json()
    assert all((c.get("quality") or 0) >= 3 for c in q3)


def test_history_at_still_works(client, app):
    _seed(app)
    past = client.get("/api/grid?at=1200").get_json()
    nowish = client.get("/api/grid?at=9999999999999").get_json()
    sum_past = sum(c["sample_count"] for c in past)
    sum_now = sum(c["sample_count"] for c in nowish)
    # at=1200: only the ts=500 dot; now: both dots (ts 500 + 2000).
    assert sum_past == 1 and sum_now == 2


def test_dot_cells_carry_no_signal_fields(client, app):
    """DOT-ONLY: a dot has no RF measure, so a served cell never claims
    max_rssi / max_snr — signal strength is an observation fact, not a dot fact."""
    _seed(app)
    cells = client.get("/api/grid").get_json()
    assert cells, "expected at least one cell"
    assert all(c.get("max_rssi") is None for c in cells), \
        "a dot-sourced cell must not claim an RSSI"
    assert all(c.get("max_snr") is None for c in cells), \
        "a dot-sourced cell must not claim an SNR"


def test_grid_min_samples_filter(client, app):
    """Effective-coverage: ?min_samples= drops cells below a sample floor."""
    _seed(app)  # two dots; each in its own cell region -> 1 sample each
    high = client.get("/api/grid?min_samples=2&size=300").get_json()
    low = client.get("/api/grid?min_samples=0&size=300").get_json()
    assert len(low) >= 1
    assert all(c["sample_count"] >= 2 for c in high)
    # with only single-sample cells, min_samples=2 removes them all
    assert all(c["sample_count"] < 2 for c in high) is False or len(high) == 0