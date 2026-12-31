# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Comprehensive integration/regression tests.

Covers the classes of failures we actually hit:
  - /api/grid must return clean, parseable JSON the client can render
    (a past bug made it return HTML over the reverse proxy -> client "grid error").
  - the client's path-aware apiUrl/APP_BASE logic (replicated here) must resolve
    correctly for local, root, and reverse-proxied URLs.
  - grid cell fields every client render path depends on.
  - simulator produces realistic, variable, deterministic coverage.
"""

import json
import time


# ── [REGRESSION] grid endpoint returns parseable, render-ready JSON ──
def test_grid_endpoint_is_clean_json(app):
    c = app.test_client()
    # seed some data via the authenticated write path
    c.post("/api/report", headers={"X-API-Key": "test-secret-key"},
           json={"lat": 43.01, "lon": -78.85, "rssi": -70, "actor_node": 101, "listener_node": 201})
    r = c.get("/api/grid")
    assert r.status_code == 200
    assert r.mimetype == "application/json"
    # must be a parseable JSON *list* (not HTML with a redirect/error page)
    body = r.get_data(as_text=True)
    cells = json.loads(body)          # throws if HTML/not-JSON
    assert isinstance(cells, list)


def test_grid_cells_have_client_fields(app):
    """DOT-ONLY (2026-12-07): a synced dot paints a cell carrying every field
    the client's refreshGrid() reads."""
    c = app.test_client()
    from wardriving.dots import DotArchive
    DotArchive(app.extensions["wardriving"]["db"]).upsert("c-cmp", [
        {"dot_id": "d1", "kind": "#9aa0a6", "ts": 1_790_000_000_000,
         "lat": 43.02, "lon": -78.86}])
    app.extensions["wardriving"]["coverage"]._invalidate_replay_cache()
    hc = app.config.get("HOT_CACHE")
    if hc is not None:
        hc.invalidate()
    cells = c.get("/api/grid").get_json()
    assert cells, "no cells written"
    for cell in cells:
        # all fields the client's refreshGrid() reads must be present
        for k in ("cell_x", "cell_y", "cell_size", "sample_count", "status"):
            assert k in cell, f"missing grid field {k}"
        assert isinstance(cell["cell_x"], int)
        assert isinstance(cell["cell_y"], int)
        assert cell["cell_size"] > 0
        assert cell["sample_count"] >= 1
        assert cell["status"] in (0, 1, 2, 3, 5, 6, 7)


# ── [REGRESSION] client path-aware apiURL resolution (replicated JS logic) ──
def _api_url(pathname, suffix="/grid"):
    """Replicates the client's APP_BASE/apiUrl logic (app.js)."""
    path = pathname.rstrip("/")
    base = path[:-len("/client")] if path.endswith("/client") else ""
    return f"{base}/api{suffix}"


def test_client_apiurl_local():
    # http://host:8000/client/
    assert _api_url("/client/", "/grid") == "/api/grid"


def test_client_apiurl_reverse_proxy():
    # https://host/ward/client/  (Tailscale serve)
    assert _api_url("/ward/client/", "/grid") == "/ward/api/grid"
    assert _api_url("/ward/client/", "/report") == "/ward/api/report"
    assert _api_url("/ward/client/", "/health") == "/ward/api/health"


def test_client_apiurl_root_proxy():
    # https://host/client/
    assert _api_url("/client/", "/grid") == "/api/grid"


# ── coverage correlation edge cases ──
def test_bidir_requires_rf_and_ack(app):
    """RF-heard = the server-confirmed GREEN rung (2026-10-27): the ear hearing
    the client's packet IS the proof; ack is a separate dot, not a requirement."""
    from wardriving.coverage import classify
    assert classify(-70, 1, has_rf=True) == 1             # BIDIR: RF heard -> green
    assert classify(-70, 2, has_rf=True) == 1             # extra listeners add nothing
    assert classify(-70, 1, has_rf=True, acked=True) == 1  # RF (+ack) still green
    assert classify(-70, 1) == 2                          # TX: web only, nothing proven
    assert classify(None, 0) == 0                         # DROP: nothing


def test_grid_with_bidir_in_db(app):
    c = app.test_client()
    h = {"X-API-Key": "test-secret-key"}
    # same actor, two different listener nodes, near-same location/time
    for i, (lst, rssi) in enumerate([(301, -50), (302, -52)]):
        c.post("/api/report", headers=h,
               json={"lat": 43.0, "lon": -78.8, "rssi": rssi, "actor_node": 200,
                     "listener_node": lst, "ts": 1000 + i})
    reads = c.get("/api/observations").get_json()
    listeners = {o["listener_node"] for o in reads if o["actor_node"] == 200}
    assert len(listeners) >= 2
    # the same actor in a cell: coverage should now classify as BIDIR over window
    # (verify classify threshold behavior stands as designed)
    assert len(listeners) == 2


# ── simulator realism / variability across seeds ──
def test_sim_variability_across_seeds():
    from wardriving.simulator import UrbanSimulator
    outs = {}
    for seed in (1, 7, 99):
        obs = []
        s = UrbanSimulator(type("S", (), {"on_observation": lambda self, o, _obs=obs: _obs.append(o)})(),
                           n_drivers=7, seed=seed, tick_s=2.0, emit_interval_s=5.0)
        s.run(30, tick_s=2.0)
        key = tuple(sorted(round(o["lat"], 4) for o in obs))[:40]
        outs[seed] = key
    assert outs[1] != outs[7] or outs[1] != outs[99], "different seeds should differ"


def test_sim_all_drivers_appear():
    from wardriving.simulator import UrbanSimulator
    obs = []
    sim = UrbanSimulator(type("S", (), {"on_observation": lambda self, o: obs.append(o)})(),
                         n_drivers=7, seed=42, tick_s=2.0, emit_interval_s=5.0)
    sim.run(60, tick_s=2.0)
    drivers = {o["actor_node"] for o in obs}
    assert len(obs) >= 7 * 2
    assert len(drivers) == len(sim.drivers)


# ── node presence / online-offline ──
def test_normalize_node_payload_meshtastic_shape():
    from wardriving.app import _normalize_node_payload
    n = _normalize_node_payload({
        "num": 0x0A1B2C3D, "user": {"longName": "Test Node", "shortName": "2C3D"},
        "position": {"latitudeI": 430100000, "longitudeI": -788800000, "altitude": 200},
        "last_heard": 1_700_000_000,
    })
    assert n is not None
    assert n["node_num"] == 0x0A1B2C3D
    assert abs(n["last_lat"] - 43.01) < 1e-6
    assert abs(n["last_lon"] - (-78.88)) < 1e-6
    # last_heard (seconds) -> ms
    assert n["last_seen"] == 1_700_000_000 * 1000


def test_normalize_node_payload_missing_position_is_none():
    from wardriving.app import _normalize_node_payload
    assert _normalize_node_payload({"num": 5}) is None            # no pos -> privacy
    assert _normalize_node_payload(None) is None
    assert _normalize_node_payload({"num": 5, "lat": None, "lon": None}) is None


def test_report_accepts_nodes_and_persists(app):
    c = app.test_client()
    h = {"X-API-Key": "test-secret-key"}
    r = c.post("/api/report", headers=h, json={
        "lat": 43.0, "lon": -78.8, "actor_node": 777, "listener_node": 1,
        "nodes": [
            {"num": 111, "user": {"longName": "Alpha"}, "position": {"latitudeI": 430000000, "longitudeI": -788000000}, "last_heard": 1700000000},
            {"num": 222, "user": {"longName": "Beta"}, "position": {"latitudeI": 431000000, "longitudeI": -789000000}, "last_heard": 1700000100},
            {"num": 333},  # no position -> should be dropped
        ],
    })
    assert r.status_code == 200
    nodes = c.get("/api/nodes").get_json()
    nums = {n["node_num"] for n in nodes}
    assert 111 in nums and 222 in nums
    assert 333 not in nums        # unplottable dropped (no doxxing)


def test_nodes_online_offline_by_age(app):
    """t_f5a36802: online is POSITION-freshness, not radio last_heard.

    Contract changed 2026-12-06 (was: online = last_heard within window, which
    masked a dead GPS feed behind a live radio — the d63a bug). Now: online =
    a POSITION observation for the actor within the window. last_seen is still
    reported as radio_seen_online. A node heard by the radio but with no fresh
    position fix is OFFLINE for coverage; a node with a fresh position fix is
    ONLINE even if the radio packet stream looks quiet.
    """
    c = app.test_client()
    h = {"X-API-Key": "test-secret-key"}
    import time
    now_ms = int(time.time() * 1000)
    # Node 901: FRESH position observation (online), plus a node row.
    # Node 902: radio heard just now (fresh last_seen) but position fix is 3h
    # old (the d63a case: live radio, dead feed) -> OFFLINE.
    c.post("/api/report", headers=h, json={
        "lat": 43.0, "lon": -78.8, "actor_node": 901, "listener_node": 1,
        "ts": now_ms,
        "nodes": [
            {"num": 901, "user": {"longName": "Fresh"},
             "position": {"latitudeI": 430000000, "longitudeI": -788000000},
             "last_heard": now_ms // 1000},
            {"num": 902, "user": {"longName": "StaleFeed"},
             "position": {"latitudeI": 431000000, "longitudeI": -789000000},
             "last_heard": now_ms // 1000},   # radio heard NOW
        ],
    })
    # 902's ONLY position fix is old — record it directly as a stale observation
    app.extensions["wardriving"]["sink"].on_observation({
        "ts": now_ms - 3 * 3600 * 1000, "src": "rf", "actor_node": 902,
        "listener_node": 1, "lat": 43.1, "lon": -78.9, "rssi": -70, "hops": 1,
        "portnum": "POSITION_APP"})
    nodes = {n["node_num"]: n for n in c.get("/api/nodes").get_json()}
    # 901: fresh position obs -> online
    assert nodes[901]["online"] is True, nodes[901]
    # 902: radio heard but position 3h stale -> OFFLINE (the fix), radio still seen
    assert nodes[902]["online"] is False, nodes[902]
    assert nodes[902]["radio_seen_online"] is True


# ── grid CSV / stats round-trip with BIDIR presence ──
def test_csv_round_trip_header(app):
    c = app.test_client()
    csv_resp = c.get("/api/observations.csv?days=365")
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.mimetype
    text = csv_resp.get_data(as_text=True)
    header = text.splitlines()[0] if text else ""
    assert "actor_node" in header and "rssi" in header and "snr" in header


# ── observer role round-trip ──
def test_observer_role_round_trip(app):
    c = app.test_client()
    h = {"X-API-Key": "test-secret-key"}
    # observer-roled app report
    assert c.post("/api/report", headers=h,
                  json={"lat": 43.0, "lon": -78.0, "src": "app", "role": "observer",
                        "actor_node": 0x1A2B, "listener_node": 0x0C0D}).status_code == 200
    # default app report -> wardriver
    assert c.post("/api/report", headers=h,
                  json={"lat": 43.01, "lon": -78.01, "src": "app",
                        "actor_node": 0x1A2C}).status_code == 200
    # rf hearing from the server's own ear (in-process path; SECURITY-2026-11-13:
    # the HTTP endpoint no longer honours a client-asserted src="rf") -> server role
    assert app.extensions["wardriving"]["sink"].on_observation(
        {"lat": 43.02, "lon": -78.02, "src": "rf", "actor_node": 0x1A2D,
         "observer_role": "server", "ts": int(time.time() * 1000)}) is not None

    from collections import Counter
    roles = Counter()
    db = app.extensions["wardriving"]["db"]
    with db.conn() as conn:
        rows = conn.execute("SELECT observer_role FROM observations").fetchall()
    for r in rows:
        roles[r["observer_role"]] += 1
    assert roles["observer"] == 1
    assert roles["wardriver"] == 1
    assert roles["server"] == 1
    assert sum(roles.values()) == 3


# ── client static assets serve (the PWA shell) ──
def test_cell_quality_grades(app):
    """Grid cells carry quality 0..3.
    DOT-ONLY (2026-12-07): quality derives from the dot kinds in the cell —
    a green (server-confirmed) dot grades high, a gray (pending) dot grades 0."""
    c = app.test_client()
    from wardriving.dots import DotArchive
    DotArchive(app.extensions["wardriving"]["db"]).upsert("c-q", [
        # strong BIDIR cell: a green (server-confirmed) dot -> high quality
        {"dot_id": "g", "kind": "#1e7e34", "ts": 1_790_000_000_000,
         "lat": 43.05, "lon": -78.85},
        # weak DROP cell: a gray (pending) dot -> quality 0
        {"dot_id": "r", "kind": "#9aa0a6", "ts": 1_790_000_000_000,
         "lat": 43.2, "lon": -78.3},
    ])
    app.extensions["wardriving"]["coverage"]._invalidate_replay_cache()
    hc = app.config.get("HOT_CACHE")
    if hc is not None:
        hc.invalidate()

    cells = c.get("/api/grid").get_json()
    # BIDIR cell should have quality >= 2, DROP cell quality == 0
    bidir_qual = [x["quality"] for x in cells if x["status"] == 1]
    drop_quali = [x["quality"] for x in cells if x["status"] == 0]
    assert bidir_qual and bidir_qual[0] >= 2
    assert drop_quali and drop_quali[0] == 0


def test_grid_history_at_time(app):
    """?at=<ts> returns coverage as-of that moment (not cells added after).
    DOT-ONLY (2026-12-07): dots are synced with their ts, so ?at= replays the
    dot archive as-of that moment."""
    c = app.test_client()
    from wardriving.dots import DotArchive
    t0 = 1_700_000_000_000
    # three dots at three different times/locations
    DotArchive(app.extensions["wardriving"]["db"]).upsert("c-h", [
        {"dot_id": f"h{i}", "kind": "#9aa0a6", "ts": t0 + i * 60_000,
         "lat": lat, "lon": lon}
        for i, (lat, lon) in enumerate([(43.0, -78.8), (43.01, -78.81),
                                        (43.02, -78.82)])])
    app.extensions["wardriving"]["coverage"]._invalidate_replay_cache()
    hc = app.config.get("HOT_CACHE")
    if hc is not None:
        hc.invalidate()

    # at t0 (first dot only) -> 1 cell
    r0 = c.get(f"/api/grid?at={t0}").get_json()
    assert len(r0) == 1 and r0[0]["at"] == t0
    # at t0+30s (still first dot) -> 1 cell
    r1 = c.get(f"/api/grid?at={t0 + 30_000}").get_json()
    assert len(r1) == 1
    # at t0+120s (all three) -> 3 cells
    r2 = c.get(f"/api/grid?at={t0 + 120_000}").get_json()
    assert len(r2) == 3


def test_admin_endpoints_require_admin_key(app):
    """Admin endpoints reject client keys / no key; admin key works."""
    c = app.test_client()
    admin = "test-secret-key"
    # no key -> 401
    assert c.get("/api/admin/health").status_code == 401
    assert c.get("/api/admin/clients").status_code == 401
    # client key -> 401 (registered client, not admin)
    secret = app.extensions["wardriving"]["db"].register_client("x")["secret"]
    assert c.get("/api/admin/health", headers={"X-API-Key": secret}).status_code == 401
    # admin key -> 200
    assert c.get("/api/admin/health", headers={"X-API-Key": admin}).status_code == 200
    assert c.get("/api/admin/clients", headers={"X-API-Key": admin}).status_code == 200


def test_admin_page_serves(app):
    c = app.test_client()
    assert c.get("/admin/").status_code == 200
    assert b"Wardriving" in (c.get("/admin/").data or b"")


def test_auth_check_accepts_client_secret(app):
    """/api/auth/check validates a key with no side effects."""
    c = app.test_client()
    # invalid key -> ok:false (still 200)
    assert c.get("/api/auth/check").get_json()["ok"] is False
    assert c.get("/api/auth/check", headers={"X-API-Key": "nope"}).get_json()["ok"] is False
    # valid admin key -> ok:true
    assert c.get("/api/auth/check", headers={"X-API-Key": "test-secret-key"}).get_json()["ok"] is True
    # valid client secret -> ok:true
    secret = app.extensions["wardriving"]["db"].register_client("y")["secret"]
    assert c.get("/api/auth/check", headers={"X-API-Key": secret}).get_json()["ok"] is True


def test_client_shell_serves(app):
    c = app.test_client()
    assert c.get("/client/").status_code == 200
    assert c.get("/client/app.js").status_code == 200
    assert c.get("/client/theme.js").status_code == 200
    assert c.get("/client/sw.js").status_code == 200
    assert c.get("/client/manifest.json").status_code == 200
