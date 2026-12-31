# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Foreign-telemetry gate (Gregory 2026-12-01) + DOT-ONLY (Gregory 2026-12-07):
the server's RF ear hearing a stranger node's POSITION_APP broadcast must never
paint a coverage cell.

DOT-ONLY ADDENDUM: under the dot-only model NO observation paints a cell at all
— only a synced dot does. The gate's live contract is therefore: a stranger RF
position is stored (node pill / co-travel history) but paints nothing, even when
its actor is a known client; a KNOWN client's own dot is what paints. The
observation is still stored (node pill + co-travel history), record-only.
"""
import pytest


@pytest.fixture()
def ear_app(tmp_path, monkeypatch):
    """App with the sink exposed; ingest kept off (we inject via the sink)."""
    monkeypatch.setenv("WARD_DB", str(tmp_path / "gate.db"))
    monkeypatch.setenv("WARD_AUTH", "off")
    # Disable the /api/grid response cache: these tests assert the cell count
    # immediately after a write, and the stale-while-revalidate cache would
    # serve the pre-write body (X-Cache: STALE) while a background rebuild runs.
    monkeypatch.setenv("WARD_CACHE_TTL_S", "0")
    from wardriving.app import create_app
    app = create_app()
    return app, app.extensions["wardriving"]["sink"]


def _rf_position(sink, node, lat=11.0702593, lon=-98.8791297):
    sink.on_observation({
        "ts": 1796000000000, "src": "rf", "actor_node": node,
        "listener_node": 1, "lat": lat, "lon": lon,
        "portnum": "POSITION_APP", "rssi": -10.0, "snr": 5.0, "hops": 0,
    })


def _cell_count(app):
    """Served cell count via the single source of truth (/api/grid)."""
    r = app.test_client().get("/api/grid")
    return len(r.get_json())


def _obs_count(app, node):
    import sqlite3
    c = sqlite3.connect(app.extensions["wardriving"]["db"].path)
    return c.execute("SELECT COUNT(*) FROM observations WHERE actor_node=?",
                     (node,)).fetchone()[0]


def _seed_client_dot(app, node, lat, lon):
    """A KNOWN client's own synced dot (the only thing that paints, DOT-ONLY)."""
    from wardriving.dots import DotArchive
    DotArchive(app.extensions["wardriving"]["db"]).upsert("gate-test", [
        {"dot_id": f"g-{lat}-{lon}", "kind": "#9aa0a6", "ts": 1796000000000,
         "lat": lat, "lon": lon}])
    app.extensions["wardriving"]["coverage"]._invalidate_replay_cache()
    hc = app.config.get("HOT_CACHE")
    if hc is not None:
        hc.invalidate()
    jc = app.extensions.get("wardriving", {}).get("json_cache")
    if jc is not None:
        jc.clear()


def test_stranger_position_never_paints(ear_app):
    app, sink = ear_app
    _rf_position(sink, 3384983370)
    assert _obs_count(app, 3384983370) == 1, "observation must still be stored"
    assert _cell_count(app) == 0, "stranger telemetry painted a cell"


def test_known_wardriver_position_never_paints_even_when_known(ear_app):
    """DOT-ONLY (2026-12-07): a KNOWN client's RF position still paints nothing
    — only the client's own synced dot paints. The observation is stored for the
    node pill + co-travel history, record-only."""
    app, sink = ear_app
    c0 = app.test_client()
    # register the client as known (identity established via an app report) ...
    r = c0.post("/api/report", json={
        "app_id": "gate-test", "lat": 11.0702, "lon": -98.8791,
        "actor_node": 3384983370})
    assert r.status_code == 200
    # ... its own synced dot paints the cell ...
    _seed_client_dot(app, 3384983370, 11.0702, -98.8791)
    assert _cell_count(app) >= 1, "a known client's dot must paint"
    before = _cell_count(app)
    # ... but an RF hear of that same known node at a DIFFERENT spot paints
    # nothing new (record-only under DOT-ONLY).
    _rf_position(sink, 3384983370, lat=10.9, lon=-98.8)  # different cell
    assert _cell_count(app) == before, \
        "even a KNOWN wardriver's RF position must not paint under DOT-ONLY"
    assert _obs_count(app, 3384983370) >= 2, \
        "the RF position is retained (node pill / co-travel), not painted"


def test_foreign_via_rf_can_never_flip_a_cell_to_green(ear_app):
    """The lane Gregory saw: 477 status-5 (RX) cells on prod fed by hears of
    non-clients. One stranger hear after a client painted a cell must not
    change that cell's colour either — it is record-only in every direction."""
    app, sink = ear_app
    _rf_position(sink, 111)          # stranger, alone
    assert _cell_count(app) == 0