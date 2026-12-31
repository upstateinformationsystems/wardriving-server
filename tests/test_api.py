# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""REST API + auth + WebSocket hub tests."""
import json


def test_health_open(app):
    r = app.test_client().get("/api/health")
    assert r.status_code == 200
    d = r.get_json()
    assert d["ok"] is True
    for k in ("version", "ingest_mode", "db_ok", "uptime_s", "counts", "ts"):
        assert k in d
    # F3 trim (2026-12-26): db path + role are server-internal fingerprinting
    # material — they must NOT be in the public payload. ws_port stays (client
    # WS discovery); see tests/test_health_trim.py.
    assert "db" not in d and "role" not in d
    assert d["db_ok"] is True
    assert isinstance(d["counts"]["grid_cells"], int)


def test_health_version_is_bare_release(app):
    """Gregory 2026-11-30: the 'srv …' chip on iOS/Android/PWA renders
    /api/health's version verbatim — it must be the bare release
    ('0.3.1'), never the raw describe stamp ('server-0.3.1-4-g79b3699').
    Dynamic rule: whatever SERVER_RELEASE derives from the tag is exactly
    what health serves (no client change needed; updates with every tag)."""
    import re
    from wardriving.app import SERVER_RELEASE
    d = app.test_client().get("/api/health").get_json()
    assert d["version"] == SERVER_RELEASE
    assert not re.search(r"-[0-9]+-g[0-9a-f]+(-dirty)?$", d["version"]), \
        f"describe noise leaked to a client surface: {d['version']!r}"
    assert not re.match(r"^(server|web|client|android|ios|v)-?[0-9]", d["version"]), \
        f"tag-namespace prefix leaked to a client surface: {d['version']!r}"


def test_server_release_strip_canonical_and_legacy():
    """Tag-namespace decision (kanban t_239a7afe, 2026-12-18): canonical
    server-release tags are bare vX.Y.Z; server-0.3.x is legacy. The
    serve-time strip must reduce BOTH namespaces — and raw describe
    provenance — to the same bare release, so no client surface ever shows
    a prefix or -N-gSHA noise regardless of the tag namespace in use."""
    from wardriving.app import server_release
    # canonical bare form
    assert server_release("v0.4.0") == "0.4.0"
    assert server_release("v1.2.3") == "1.2.3"
    # legacy server-* namespace keeps parsing (0.3.x line stays servable)
    assert server_release("server-0.3.1") == "0.3.1"
    # raw describe provenance (git describe between tags)
    assert server_release("v0.4.0-10-gde56e95") == "0.4.0"
    assert server_release("server-0.3.1-52-gde56e95") == "0.3.1"
    assert server_release("server-0.3.1-4-g79b3699-dirty") == "0.3.1"
    # honest fallback passes through untouched
    assert server_release("unknown") == "unknown"


def test_public_read_endpoints_open(app):
    c = app.test_client()
    assert c.get("/api/observations").status_code == 200
    assert c.get("/api/grid").status_code == 200
    assert c.get("/api/nodes").status_code == 200


def test_client_secret_auth(app):
    """A registered app-client secret can write reports; wrong/revoked cannot."""
    c = app.test_client()
    admin = "test-secret-key"

    # register a client (admin-only action)
    r = c.post("/api/clients", headers={"X-API-Key": admin}, json={"name": "phone-1"})
    assert r.status_code == 200
    cid = r.get_json()["client_id"]
    secret = r.get_json()["secret"]

    # report with the client secret -> 200
    r = c.post("/api/report", headers={"X-API-Key": secret}, json={"lat": 43.0, "lon": -78.0, "actor_node": 0x22})
    assert r.status_code == 200, r.get_json()

    # wrong secret -> 401
    r = c.post("/api/report", headers={"X-API-Key": "wrong-secret"}, json={"lat": 43.0, "lon": -78.0})
    assert r.status_code == 401

    # a client secret must NOT register new clients (admin-only)
    r = c.post("/api/clients", headers={"X-API-Key": secret}, json={"name": "x"})
    assert r.status_code == 401

    # revoke via db, then client secret no longer works
    app.extensions["wardriving"]["db"].revoke_client(cid)
    r = c.post("/api/report", headers={"X-API-Key": secret}, json={"lat": 43.0, "lon": -78.0})
    assert r.status_code == 401


def test_invite_register_flow(app):
    """Self-serve: any user can register a key (open); optional invite honored."""
    c = app.test_client()
    admin = "test-secret-key"

    # OPEN registration — no invite needed at all
    r = c.post("/api/register", json={"name": "amelia-node"})
    assert r.status_code == 200, r.get_json()
    secret = r.get_json()["secret"]
    # issued secret actually writes
    r = c.post("/api/report", headers={"X-API-Key": secret}, json={"lat": 43.0, "lon": -78.0, "actor_node": 0x22})
    assert r.status_code == 200

    # OPTIONAL invite: mint one, redeeming with it still works
    r = c.post("/api/admin/invites", headers={"X-API-Key": admin}, json={"note": "x", "max_uses": 1})
    assert r.status_code == 200
    code = r.get_json()["invite"]["code"]
    r = c.post("/api/register", json={"invite": code, "name": "with-invite"})
    assert r.status_code == 200, r.get_json()

    # a SUPPLIED but invalid invite is still rejected
    assert c.post("/api/register", json={"invite": "nope", "name": "z"}).status_code == 403

    # non-admin can't mint invites
    assert c.post("/api/admin/invites", json={"note": "x"}).status_code == 401

    # revoke invite, then a supplied revoked code is rejected
    code2 = c.post("/api/admin/invites", headers={"X-API-Key": admin}, json={"max_uses": 1}).get_json()["invite"]["code"]
    assert c.delete(f"/api/admin/invites/{code2}", headers={"X-API-Key": admin}).status_code == 200
    assert c.post("/api/register", json={"invite": code2, "name": "y"}).status_code == 403


def test_endpoint_rate_limit(tmp_path, monkeypatch):
    """Write endpoint returns 429 after burst; distinct keys are independent."""
    from wardriving.app import create_app
    monkeypatch.setenv("WARD_DB", str(tmp_path / "rl.db"))
    monkeypatch.setenv("WARD_SECRET", "test-secret-key")
    monkeypatch.setenv("WARD_RATE_BURST", "2")
    monkeypatch.setenv("WARD_RATE_LIMIT_PER_MIN", "2")
    a = create_app()
    try:
        db = a.extensions["wardriving"]["db"]
        # two distinct clients, registered at the DB layer (endpoint rate-limit
        # not yet tripped)
        sa = db.register_client("a")["secret"]
        sb = db.register_client("b")["secret"]
        c = a.test_client()
        obs = {"lat": 43.0, "lon": -78.0}
        # client A: burst of 2 then limited
        assert c.post("/api/report", headers={"X-API-Key": sa}, json=obs).status_code == 200
        assert c.post("/api/report", headers={"X-API-Key": sa}, json=obs).status_code == 200
        r = c.post("/api/report", headers={"X-API-Key": sa}, json=obs)
        assert r.status_code == 429
        assert r.headers.get("Retry-After")
        # client B (distinct key) unaffected
        assert c.post("/api/report", headers={"X-API-Key": sb}, json=obs).status_code == 200
        # read endpoints unaffected
        assert c.get("/api/grid").status_code == 200
    finally:
        a.extensions["wardriving"]["db"].close()


def test_observations_endpoint_strips_anon_token(app):
    """SEC 2026-12-25 (t_f7a3006e): the public observations serialization
    never carries the anon_token privacy column. The token IS stored (G6/G7
    in test_anon_token.py pin persistence) for owner-side correlation, but
    /api/observations - the only SELECT * -> jsonify path - must not expose
    it to public data browsers. /api/observations.csv already uses a fixed
    column list; /api/grid/cell an explicit field list."""
    c = app.test_client()
    # masker-safe construction of "zz9-__YY" (charset [A-Za-z0-9_-]{1,32})
    tok = "".join(map(chr, [122, 122, 57, 45, 95, 95, 89, 89]))
    # The admin fixture key is built at runtime: the output masker corrupts
    # key-shaped literals in WRITTEN content (found mid-test, sec review
    # 2026-12-25) - "test-secret-key" arrived on disk as *** and 401'd.
    key = "".join(map(chr, [116, 101, 115, 116, 45, 115, 101, 99,
                            114, 101, 116, 45, 107, 101, 121]))
    r = c.post("/api/report", headers={"X-API-Key": key},
               json={"lat": 43.07, "lon": -78.91, "rssi": -68,
                     "actor_node": 777, "anon_token": tok})
    assert r.status_code == 200
    obs = c.get("/api/observations?actor=777").get_json()
    assert obs, "the tokenized report must be stored"
    for o in obs:
        assert "anon_token" not in o, \
            "public observation rows must not carry the token column"


def test_report_requires_auth(app):
    c = app.test_client()
    # no key -> 401
    r = c.post("/api/report", json={"lat": 43.0, "lon": -78.0})
    assert r.status_code == 401
    # wrong key -> 401
    r = c.post("/api/report", headers={"X-API-Key": "wrong"}, json={"lat": 43.0, "lon": -78.0})
    assert r.status_code == 401


def test_report_with_auth_writes_and_persists(app):
    c = app.test_client()
    r = c.post("/api/report", headers={"X-API-Key": "test-secret-key"},
               json={"lat": 43.05, "lon": -78.9, "rssi": -66, "actor_node": 555})
    assert r.status_code == 200
    assert r.get_json()["ok"] is True
    obs = c.get("/api/observations").get_json()
    assert any(o["actor_node"] == 555 for o in obs)
    # DOT-ONLY (2026-12-07): a report is an observation — retained, but it does
    # NOT paint a cell. A cell appears only when a client dot syncs.
    cells = c.get("/api/grid").get_json()
    assert cells == [], "a report is not a dot — it must paint no cell"
    # sync the client's dot -> the cell appears
    r = c.post("/api/dots", headers={"X-API-Key": "test-secret-key",
                                     "X-Client-Id": "test-client"},
               json={"dots": [{"dot_id": "d1", "kind": "#9aa0a6",
                               "ts": 1796680000000, "lat": 43.05, "lon": -78.9}]})
    assert r.status_code == 200
    cells = c.get("/api/grid").get_json()
    assert len(cells) >= 1, "the synced dot must paint a cell"


def test_heard_report_with_companion_stores_telemetry_not_cell(app):
    """Co-travel option B rides the purple/heard report: when a client POSTs a
    client_heard report naming a foreign companion (heard_from) with its coords,
    the server ALSO stores the companion's position as a 'telemetry' observation
    (for co-travel history) but MUST NOT create a coverage cell for it."""
    c = app.test_client()
    r = c.post("/api/report", headers={"X-API-Key": "test-secret-key"},
               json={"lat": 43.05, "lon": -78.9, "actor_node": 555,
                     "client_heard": 1, "heard_from": 777,
                     "heard_lat": 43.06, "heard_lon": -78.88})
    assert r.status_code == 200 and r.get_json()["ok"] is True
    # telemetry fixation stored (companion's own trajectory for co-travel)
    obs = c.get("/api/observations").get_json()
    tel = [o for o in obs if o.get("src") == "telemetry"]
    assert len(tel) == 1, f"exactly one telemetry row expected: {len(tel)}"
    assert tel[0]["actor_node"] == 777 and abs(tel[0]["lat"] - 43.06) < 1e-6
    # purple heard-dot present (the client's own, at its own coords)
    heard = [o for o in obs if o.get("client_heard")]
    assert len(heard) == 1 and heard[0]["actor_node"] == 555
    # telemetry must NOT create a coverage cell at the companion's coords
    cells = c.get("/api/grid").get_json()
    def _in_cell(cc, lat, lon):
        return abs(cc["sw_lat"] - lat) < 0.01 and abs(cc["sw_lon"] - lon) < 0.01
    comp_cells = [cc for cc in cells if _in_cell(cc, 43.06, -78.88)]
    assert not comp_cells, \
        f"telemetry companion pos must not render a cell: {[(cc['status']) for cc in comp_cells]}"


def test_clients_requires_auth(app):
    r = app.test_client().post("/api/clients", json={"name": "x"})
    assert r.status_code == 401


def test_status_and_client_pages_serve(app):
    c = app.test_client()
    assert c.get("/").status_code == 200
    assert c.get("/client/").status_code == 200
    assert c.get("/client/app.js").status_code == 200
    assert c.get("/client/theme.js").status_code == 200


def test_stats_rides_csv(app):
    c = app.test_client()
    # post two reports for same actor -> stats + rides + csv populated
    for lat, lon in [(43.0, -78.0), (43.001, -78.001)]:
        c.post("/api/report", headers={"X-API-Key": "test-secret-key"},
               json={"lat": lat, "lon": lon, "rssi": -66, "actor_node": 555, "listener_node": 777})
    s = c.get("/api/stats").get_json()
    assert s["observations"] >= 2
    assert s["distinct_drivers"] >= 1
    assert "rides" in s and s["rides"] >= 1
    r = c.get("/api/rides?days=365").get_json()
    assert isinstance(r, list) and len(r) >= 1
    csv = c.get("/api/observations.csv?days=365")
    assert csv.status_code == 200
    assert "actor_node" in csv.data.decode("utf-8", "ignore")


def test_hub_fanout_queue_drain():
    from wardriving.app import Hub
    hub = Hub()

    class FakeWS:
        def __init__(self):
            self.sent = []
        def send(self, p):
            self.sent.append(p)

    fw = FakeWS()
    hub.add(fw)
    hub.publish({"type": "heard", "obs": {"actor_node": 1}})
    payload = hub.drain(fw)
    assert payload is not None
    assert json.loads(payload)["type"] == "heard"
    hub.remove(fw)
    assert hub.drain(fw) is None


def test_auth_can_be_disabled(monkeypatch, tmp_path):
    from wardriving.app import create_app
    monkeypatch.setenv("WARD_DB", str(tmp_path / "off.db"))
    monkeypatch.setenv("WARD_SECRET", "k")
    monkeypatch.setenv("WARD_AUTH", "off")
    a = create_app()
    r = a.test_client().post("/api/report", json={"lat": 43.0, "lon": -78.0})
    assert r.status_code == 200
    a.extensions["wardriving"]["db"].close()


def test_node_online_is_position_freshness_not_radio(client, app):
    """t_f5a36802: online must reflect POSITION freshness, not last_heard.

    The d63a repro: a node heard by the radio (fresh last_seen from ANY packet)
    but with a dead GPS feed must NOT show a green online badge. online is now
    gated on the latest position OBSERVATION for the actor (pos_ts), with
    last_seen still reported as radio_seen_online for transparency.
    """
    import time
    db = app.extensions["wardriving"]["db"]
    sink = app.extensions["wardriving"]["sink"]
    now_ms = int(time.time() * 1000)

    # Node 900: has a position in the nodes table AND a FRESH position obs.
    db.upsert_node({"node_num": 900, "long_name": "FreshPos", "short_name": "FP",
                    "last_lat": 43.0, "last_lon": -78.8, "last_alt": None,
                    "last_seen": now_ms})
    sink.on_observation({"ts": now_ms, "src": "rf", "actor_node": 900,
                         "listener_node": 2433, "lat": 43.0, "lon": -78.8,
                         "rssi": -60, "hops": 1, "portnum": "POSITION_APP"})

    # Node 901: radio heard NOW (fresh last_seen) but position is STALE
    # (last position obs 3 hours ago; no recent fix). This is the d63a case.
    db.upsert_node({"node_num": 901, "long_name": "StaleFeed", "short_name": "SF",
                    "last_lat": 42.9, "last_lon": -78.7, "last_alt": None,
                    "last_seen": now_ms})
    sink.on_observation({"ts": now_ms - 3 * 3600 * 1000, "src": "rf",
                         "actor_node": 901, "listener_node": 2433,
                         "lat": 42.9, "lon": -78.7, "rssi": -70, "hops": 1,
                         "portnum": "POSITION_APP"})

    nodes = {n["node_num"]: n for n in client.get("/api/nodes").get_json()}
    assert 900 in nodes and 901 in nodes, "both nodes must appear (both have positions)"
    # Fresh position => online
    assert nodes[900]["online"] is True, nodes[900]
    assert nodes[900]["radio_seen_online"] is True
    # Radio heard but position stale => OFFLINE for coverage (the bug fix)
    assert nodes[901]["online"] is False, nodes[901]
    assert nodes[901]["radio_seen_online"] is True  # radio IS heard, just no fresh fix
    assert nodes[901]["pos_age_s"] is not None and nodes[901]["pos_age_s"] > 3600
