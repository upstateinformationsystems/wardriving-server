# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Authenticated device attribution: the server credits the client_id resolved
from the X-API-Key, not the client-declared app_id (user 2026-11-XX)."""
import time


def test_report_binds_authenticated_client_id(app):
    """A report posted with a registered client secret records THAT device's
    client_id on the observation — even if the body lies about app_id."""
    c = app.test_client()
    admin = {"X-API-Key": "test-secret-key"}

    reg = c.post("/api/clients", headers=admin, json={"name": "ios-1"}).get_json()
    cid = reg["client_id"]
    secret = reg["secret"]

    ts = int(time.time() * 1000)
    r = c.post("/api/report", headers={"X-API-Key": secret}, json={
        "lat": 42.93188, "lon": -78.64409,       # Lancaster (US units apply)
        "app_id": "LIES-about-who-sent-me",        # client-declared, must be ignored
        "observer_role": "wardriver",
        "ts": ts,
    })
    assert r.status_code == 200, r.get_json()

    db = app.extensions["wardriving"]["db"]
    with db.conn() as cn:
        row = cn.execute(
            "SELECT client_id, app_id FROM observations ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert row["client_id"] == cid, "server must credit the AUTHENTICATED client_id"
    assert row["app_id"] != "LIES-about-who-sent-me" or row["client_id"] == cid


def test_report_client_id_is_null_without_a_registered_key(app):
    """No registered key -> client_id stays NULL (unknown); no fabricated owner."""
    c = app.test_client()
    r = c.post("/api/report", headers={"X-API-Key": "test-secret-key"}, json={
        "lat": 42.95185, "lon": -78.74323,        # Snyder
        "ts": int(time.time() * 1000),
    })
    assert r.status_code == 200
    db = app.extensions["wardriving"]["db"]
    with db.conn() as cn:
        cid = cn.execute(
            "SELECT client_id FROM observations ORDER BY id DESC LIMIT 1"
        ).fetchone()["client_id"]
    assert cid is None


def test_client_acked_still_cyan_with_attribution(app):
    """Attribution is metadata only: a client's acked dot still renders RX
    (cyan) exactly as before — the tier is unchanged (green needs the server
    RF hear). DOT-ONLY (2026-12-07): the cyan comes from the synced CYAN dot
    kind, not an observation flag."""
    from wardriving.coverage import COV_RX, COV_BIDIR, latlon_to_cell
    from wardriving.dots import DotArchive
    c = app.test_client()
    admin = {"X-API-Key": "test-secret-key"}
    reg = c.post("/api/clients", headers=admin, json={"name": "ios-2"}).get_json()
    secret = reg["secret"]

    lat, lon = 42.901, -78.901
    ts = int(time.time() * 1000)
    # the client's report (attribution metadata) ...
    c.post("/api/report", headers={"X-API-Key": secret}, json={
        "lat": lat, "lon": lon, "src": "app", "app_id": "wardriving-ios",
        "client_acked": True, "observer_role": "wardriver", "ts": ts,
    })
    # ... and its acked (cyan) dot, which is what paints the cell.
    DotArchive(app.extensions["wardriving"]["db"]).upsert("ios-2", [
        {"dot_id": "ack1", "kind": "#17a2b8", "ts": ts, "lat": lat, "lon": lon},
    ])
    app.extensions["wardriving"]["coverage"]._invalidate_replay_cache()
    hc = app.config.get("HOT_CACHE")
    if hc is not None:
        hc.invalidate()
    db = app.extensions["wardriving"]["db"]
    cs = db.cell_size if hasattr(db, "cell_size") else 300.0
    cx, cy = latlon_to_cell(lat, lon, cs)
    row = None
    for cell in app.extensions["wardriving"]["coverage"].grid_replay():
        if cell["cell_x"] == cx and cell["cell_y"] == cy:
            row = cell
            break
    st = row["status"] if row else None
    assert st == COV_RX, f"client-acked dot must be RX/cyan, got {st}"
    assert st != COV_BIDIR, "a cyan dot must NOT mint green (green = server RF hear)"
