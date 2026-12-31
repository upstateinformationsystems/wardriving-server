# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Security regression tests (weekly review 2026-11-13).

Each test pins one hostile-client path that a drive-by with a self-service
registration key could previously walk through, per SECURITY.md:

  1. src="rf" forge         — an HTTP client must never assert a server RF
                              ear hearing (fabricated green cells, fabricated
                              best_rssi, fake live dots).
  2. coordinate bounds      — NaN/Infinity/out-of-range lat/lon rejected with
                              a 400; closed-range bounds (±180/±90 pass —
                              the -180==180 bug class).
  3. magnitude 500s         — >int64 numbers and junk node-id strings used to
                              answer HTTP 500 (sqlite OverflowError / int()
                              ValueError); now clean 400s.
  4. future-ts poisoning    — a far-future ts made a cell never age under
                              time-decay; now clamped to server time.
  5. node-name bloat        — megabyte long_name via the nodes[] payload is
                              truncated (DB bloat / WS-frame / popup DoS).
  6. unbounded bodies       — MAX_CONTENT_LENGTH answers 413.
  7. unbounded WS fan-out   — a stalled WS client's queue is bounded (drop
                              oldest); batch buffers bounded; connection cap
                              refuses further adds instead of growing memory.
  8. log injection          — /api/client-debug strips control chars before
                              logging (no forged multi-line journal entries).
"""
import json
import math
import queue

import pytest

H = {"X-API-Key": "test-secret-key"}


def _src_row(app, actor_node):
    db = app.extensions["wardriving"]["db"]
    with db.conn() as c:
        r = c.execute("SELECT src, ts FROM observations WHERE actor_node=?",
                      (actor_node,)).fetchone()
    return dict(r) if r else None


# ── 1. src="rf" forge ──────────────────────────────────────────────────
def test_http_report_cannot_forge_src_rf(app):
    c = app.test_client()
    r = c.post("/api/report", headers=H,
               json={"lat": 43.0, "lon": -78.8, "src": "rf", "rssi": -50,
                     "snr": 9, "actor_node": 5150, "listener_node": 1})
    assert r.status_code == 200
    row = _src_row(app, 5150)
    assert row is not None and row["src"] == "app", \
        "client-asserted src='rf' must be demoted to 'app' at the HTTP edge"


def test_forced_app_src_never_grants_has_rf_green(app):
    """A forged-RF report (now demoted) must NOT green a cell on its own.

    DOT-ONLY (Gregory 2026-12-07): a forged src='rf' report paints no cell at
    all — only a synced dot does — so the forged cell must never render, and
    certainly never reach BIDIR (green). Green comes only from the server's RF
    ear grading the client's own dot."""
    c = app.test_client()
    from wardriving.coverage import latlon_to_cell
    c.post("/api/report", headers=H,
           json={"lat": 43.01, "lon": -78.81, "src": "rf", "rssi": -50,
                 "actor_node": 5151, "app_id": "wardriver"})
    ax, ay = latlon_to_cell(43.01, -78.81)
    cells = [x for x in c.get("/api/grid").get_json()
             if x["cell_x"] == ax and x["cell_y"] == ay]
    # DOT-ONLY: a forged report is retained evidence, never a paintable cell.
    assert cells == [], \
        "a forged src='rf' report must not paint any cell (dot-only)"
    assert not any(x["status"] == 1 for x in cells), \
        "a client must not reach BIDIR (green) without a real RF leg"


# ── 2. coordinate bounds (closed ranges: ±180/±90 pass) ────────────────
@pytest.mark.parametrize("lat,lon,want", [
    (90, 0, 200), (-90, 0, 200), (0, 180, 200), (0, -180, 200),
    (90.0001, 0, 400), (0, 180.0001, 400), (0, 181, 400), (1e300, 0, 400),
])
def test_coord_bounds_closed_range(app, lat, lon, want):
    c = app.test_client()
    r = c.post("/api/report", headers=H,
               json={"lat": lat, "lon": lon, "actor_node": 5200})
    assert r.status_code == want


def test_nan_inf_coordinates_rejected(app):
    """Python's json parses NaN/Infinity — the bounds gate must use
    math.isfinite (NaN fails every comparison, so a naive range test waves
    it through)."""
    c = app.test_client()
    for body in ('{"lat": NaN, "lon": 0}', '{"lat": 0, "lon": Infinity}',
                 '{"lat": -Infinity, "lon": 0}'):
        r = c.post("/api/report", headers=H, data=body,
                   content_type="application/json")
        assert r.status_code == 400, body


def test_bool_not_accepted_as_coordinate(app):
    c = app.test_client()
    r = c.post("/api/report", headers=H,
               json={"lat": True, "lon": 0, "actor_node": 5201})
    assert r.status_code == 400


# ── 3. magnitude/type 500s -> 400s ─────────────────────────────────────
def test_huge_int_no_longer_500(app):
    c = app.test_client()
    r = c.post("/api/report", headers=H,
               json={"lat": 43.0, "lon": -78.8, "actor_node": 5202,
                     "rssi": 10**19})
    assert r.status_code == 400   # was: sqlite OverflowError -> 500


def test_junk_actor_node_no_longer_500(app):
    c = app.test_client()
    r = c.post("/api/report", headers=H,
               json={"lat": 43.0, "lon": -78.8, "actor_node": "!zzzz!!"})
    assert r.status_code == 400   # was: int('!zzzz!!', 0) ValueError -> 500


def test_meshtastic_hex_actor_node_still_accepted(app):
    c = app.test_client()
    for v in ("!deadbeef", "0xdeadbeef", "deadbeef"):
        r = c.post("/api/report", headers=H,
                   json={"lat": 43.0, "lon": -78.8, "actor_node": v,
                         "pkt_id": "0x1234"})
        assert r.status_code == 200, v
    row = _src_row(app, 0xdeadbeef)
    assert row is not None   # parsed to the same int for every spelling


def test_report_must_be_json_object(app):
    c = app.test_client()
    r = c.post("/api/report", headers=H, data="[1,2,3]",
               content_type="application/json")
    assert r.status_code == 400   # was: TypeError on list subscript -> 500


# ── 4. future-ts clamped ───────────────────────────────────────────────
def test_future_ts_clamped(app):
    import time as _t
    c = app.test_client()
    future = int((_t.time() + 86400 * 365 * 3) * 1000)   # +3 years
    r = c.post("/api/report", headers=H,
               json={"lat": 43.03, "lon": -78.83, "actor_node": 5203,
                     "ts": future})
    assert r.status_code == 200
    row = _src_row(app, 5203)
    assert row is not None and row["ts"] <= int(_t.time() * 1000), \
        "far-future ts must be clamped to server time (no immortal cells)"


# ── 5. node-name bloat ─────────────────────────────────────────────────
def test_node_names_truncated(app):
    c = app.test_client()
    huge = "A" * 5000
    r = c.post("/api/report", headers=H,
               json={"lat": 43.0, "lon": -78.8, "actor_node": 5204,
                     "nodes": [{"num": 0xABCDEF, "lat": 43.0, "lon": -78.8,
                                "long_name": huge, "short_name": huge}]})
    assert r.status_code == 200
    db = app.extensions["wardriving"]["db"]
    with db.conn() as conn:
        row = conn.execute("SELECT long_name, short_name FROM nodes "
                           "WHERE node_num=?", (0xABCDEF,)).fetchone()
    assert row is not None
    assert len(row["long_name"]) <= 64 and len(row["short_name"]) <= 16


def test_node_bogus_num_and_coords_dropped(app):
    from wardriving.app import _normalize_node_payload as norm
    assert norm({"num": 2**40, "lat": 43.0, "lon": -78.8}) is None       # > uint32
    assert norm({"num": 1, "lat": 91.0, "lon": -78.8}) is None           # bad lat
    assert norm({"num": "!zz", "lat": 43.0, "lon": -78.8}) is None       # junk id
    assert norm({"num": "!abcd", "lat": 43.0, "lon": -78.8}) is not None  # ok


# ── 6. body cap ────────────────────────────────────────────────────────
def test_oversized_body_rejected_413(app):
    c = app.test_client()
    big = json.dumps({"lat": 43.0, "lon": -78.8, "junk": "x" * (9 * 1024 * 1024)})
    r = c.post("/api/report", headers=H, data=big,
               content_type="application/json")
    assert r.status_code == 413


# ── 7. bounded WS fan-out ──────────────────────────────────────────────
def test_hub_queue_bounded_drop_oldest(monkeypatch):
    monkeypatch.setenv("WARD_WS_QUEUE_MAX", "8")
    from wardriving.app import Hub
    hub = Hub()

    class FakeWS:
        pass

    ws = FakeWS()
    assert hub.add(ws) is True
    for i in range(100):
        hub.publish({"n": i})
    q = hub._clients[ws]
    assert q.qsize() == 8
    # oldest dropped => freshest retained
    drained = []
    while True:
        try:
            drained.append(json.loads(q.get_nowait()))
        except queue.Empty:
            break
    assert drained[0]["n"] == 92 and drained[-1]["n"] == 99


def test_hub_batch_buffer_bounded(monkeypatch):
    monkeypatch.setenv("WARD_WS_BATCH_MAX", "16")
    from wardriving.app import Hub
    hub = Hub()

    class FakeWS:
        pass

    ws = FakeWS()
    hub.add(ws, batch=True)
    for i in range(1000):
        hub.publish({"n": i})
    assert len(hub._batches[ws]) <= 16


def test_hub_connection_cap(monkeypatch):
    monkeypatch.setenv("WARD_WS_MAX_CLIENTS", "3")
    from wardriving.app import Hub
    hub = Hub()

    class FakeWS:
        pass

    socks = [FakeWS() for _ in range(5)]
    adds = [hub.add(s) for s in socks]
    assert adds == [True, True, True, False, False]
    # caller-owned queues (observer tests) bypass the cap
    assert hub.add((FakeWS(), queue.Queue())) is True


# ── 8. client-debug log injection ──────────────────────────────────────
def test_client_debug_strips_newlines(app, caplog):
    c = app.test_client()
    with caplog.at_level("INFO"):
        r = c.post("/api/client-debug",
                   json={"event": "x\r\nFAKE JOURNAL LINE [CRITICAL] pwn",
                         "msg": "a\nb"})
    assert r.status_code == 200
    msgs = [rec.getMessage() for rec in caplog.records if "CLIENT-DEBUG" in rec.getMessage()]
    assert msgs, "debug line should still be logged"
    for m in msgs:
        assert "\n" not in m and "\r" not in m


# ── 9. registration invite gate (WARD_INVITE_CODE, unarmed by default) ──
def test_register_open_when_invite_gate_unset(app, monkeypatch):
    """Default (env unset): /api/register behaves exactly as before —
    self-serve key issuance with just a device name."""
    monkeypatch.delenv("WARD_INVITE_CODE", raising=False)
    c = app.test_client()
    r = c.post("/api/register", json={"name": "tailnet-phone"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] and body["client_id"] and body["secret"]


def test_register_403_when_gate_armed_and_invite_missing_or_wrong(app, monkeypatch):
    monkeypatch.setenv("WARD_INVITE_CODE", "s3cret-invite")
    c = app.test_client()
    r = c.post("/api/register", json={"name": "driveby"})
    assert r.status_code == 403 and r.get_json()["error"] == "invite_required"
    r = c.post("/api/register", headers={"X-Invite": "guessed"}, json={"name": "driveby"})
    assert r.status_code == 403 and r.get_json()["error"] == "invite_required"


def test_register_200_with_correct_invite_when_gate_armed(app, monkeypatch):
    monkeypatch.setenv("WARD_INVITE_CODE", "s3cret-invite")
    c = app.test_client()
    r = c.post("/api/register", headers={"X-Invite": "s3cret-invite"},
               json={"name": "guest-phone"})
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] and body["client_id"] and body["secret"]


# ── 42. node-id shapes on EVERY endpoint (2026-11-13 hotfix) ──────────────────
# The security sweep routed /api/report's own actor upsert around the tolerant
# parser; '!e239a164' (the MOST natural client spelling) crashed int(v,0) -> 500.
# Found by live prod probe, not the suite — these cases pin every surface.

class TestNodeIdSpellingEverywhere:
    def test_report_accepts_bang_hex_actor(self, client):
        r = client.post("/api/report", json={
            "lat": 43.0652, "lon": -78.8782,
            "actor_node": "!e239a164", "src": "app"}, headers=H)
        assert r.status_code == 200, r.get_json()

    def test_report_junk_actor_is_400_not_500(self, client):
        r = client.post("/api/report", json={
            "lat": 43.0652, "lon": -78.8782,
            "actor_node": "!zzzz", "src": "app"}, headers=H)
        assert r.status_code == 400

    def test_observations_actor_filter_spelling(self, client):
        for good in ("!e239a164", "0xe239a164", "3790475620"):
            assert client.get(f"/api/observations?actor={good}").status_code == 200
        assert client.get("/api/observations?actor=!zzzz").status_code == 400

    def test_topology_node_param_never_500s(self, client):
        for junk in ("!zzzz", "9"*30):
            assert client.get(f"/api/topology?node={junk}").status_code == 200


# ── 11. public GET query-param junk family (2026-11-17 review) ────────────────
# Same bug family the hotfix closed on node-ids, found by a seeded
# route-x-param-x-garbage sweep of every public GET: raw int() crashes,
# out-of-int64 magnitudes exploding SQLite bindings, NaN floats slipping past
# `or default` guards (NaN is truthy), and negative LIMIT meaning UNLIMITED.
# Every case below answered 500 before the fix.

def _seed(client, n=3, base_ts=1_700_000_000_000):
    for i in range(n):
        r = client.post("/api/report", headers=H, json={
            "ts": base_ts + i * 1000, "lat": 42.88 + 0.01 * i, "lon": -78.87,
            "src": "app", "actor_node": 1 + i, "listener_node": 9, "pkt_id": i})
        assert r.status_code == 200, r.get_json()


class TestLimitParam:
    def test_junk_limit_is_400_not_500(self, client):
        for junk in ("abc", "nan", "inf", "-inf", "1e999"):
            r = client.get(f"/api/observations?limit={junk}")
            assert r.status_code == 400, f"limit={junk} -> {r.status_code}"
            assert r.get_json()["error"] == "bad_limit"

    def test_negative_limit_no_longer_unlimited(self, client):
        """SQLite LIMIT -1 means UNLIMITED — the old code capped only the top
        (min(v, 2000)) and let negatives through as a full-history read."""
        _seed(client, n=3)
        r = client.get("/api/observations?limit=-1")
        assert r.status_code == 200
        assert len(r.get_json()) == 1          # clamped to the floor, not 3+

    def test_valid_limit_range_still_honored(self, client):
        _seed(client, n=3)
        assert len(client.get("/api/observations?limit=2").get_json()) == 2
        assert len(client.get("/api/observations?limit=99999").get_json()) == 3  # capped


class TestGridParamMagnitudes:
    def test_huge_actor_is_400(self, client):
        # all decimal digits are valid hex: int(s, 16) parsed this and blew the
        # int64 binding; node ids are uint32 anyway.
        r = client.get("/api/grid?actor=" + "9" * 23)
        assert r.status_code == 400 and r.get_json()["error"] == "bad_actor"

    def test_hex_actor_max_still_ok(self, client):
        assert client.get("/api/grid?actor=ffffffff").status_code == 200

    @pytest.mark.parametrize("param", ["at", "since", "region"])
    def test_out_of_int64_magnitudes_400(self, client, param):
        r = client.get(f"/api/grid?{param}=" + "9" * 23)
        assert r.status_code == 400
        assert r.get_json()["error"] == f"bad_{param}"


class TestNoiseParamMagnitudes:
    @pytest.mark.parametrize("param", ["from", "to"])
    def test_out_of_int64_400(self, client, param):
        r = client.get(f"/api/noise?{param}=" + "9" * 23)
        assert r.status_code == 400 and r.get_json()["error"] == f"bad_{param}"

    def test_normal_window_ok(self, client):
        assert client.get("/api/noise").status_code == 200


class TestNonFiniteCellSize:
    """float('nan') is truthy, so `or 300.0` never fired; NaN then poisoned
    int() in the grid math (topology/leaderboards) — fallback like junk does."""

    def test_topology_nan_cell_size_falls_back(self, client):
        _seed(client, n=2)
        for bad in ("nan", "-nan", "inf", "-inf"):
            r = client.get(f"/api/topology?cell_size={bad}")
            assert r.status_code == 200, f"cell_size={bad} -> {r.status_code}"

    def test_leaderboards_nan_size_falls_back(self, client):
        _seed(client, n=2)
        r = client.get("/api/leaderboards?size=nan")
        assert r.status_code == 200


class TestLosGuards:
    def test_bare_los_is_400_not_500(self, client):
        """The single most-hit 500 in the sweep: a no-pts GET reached the LOS
        service with an empty waypoint list."""
        assert client.get("/api/los").status_code == 400

    def test_single_point_keeps_service_contract(self, client):
        # The service answers one-point requests with its own ok:false JSON —
        # pinned by tests/test_los.py; the security guard must not shadow it.
        r = client.get("/api/los?pts=42.9,-78.8")
        assert r.status_code in (200, 503) and r.get_json()["ok"] is False

    def test_nan_coords_400(self, client):
        r = client.get("/api/los?pts=nan,nan;inf,inf")
        assert r.status_code == 400 and r.get_json()["error"] == "bad_points"

    def test_out_of_range_coords_400(self, client):
        assert client.get("/api/los?pts=91,0;0,0").status_code == 400

    def test_two_valid_points_still_reach_service(self, client):
        # Must not preflight-reject honest input; whatever the elevation
        # service answers (200 or 503-degraded) is the pre-existing contract.
        r = client.get("/api/los?pts=42.9,-78.8;43.0,-78.9")
        assert r.status_code in (200, 503)


class TestGeojsonTwinParser:
    """/grid.geojson and /map/<name>.geojson share a SECOND copy of the grid
    param parser (_grid_params) that the 2026-11-17 /api/grid guard missed —
    SEC-12 extension, 2026-11-24. Same family: 23-digit magnitudes parse via
    type=int (and int(s,16) — decimal digits are valid hex) then overflow the
    SQLite bind. Same guards, same closed 400 contract."""

    @pytest.mark.parametrize("path", ["/grid.geojson", "/map/grid.geojson"])
    @pytest.mark.parametrize("param", ["actor", "at", "since", "region"])
    def test_out_of_int64_magnitudes_400(self, client, path, param):
        r = client.get(f"{path}?{param}=" + "9" * 23)
        assert r.status_code == 400
        assert r.get_json()["error"] == f"bad_{param}"

    @pytest.mark.parametrize("path", ["/grid.geojson", "/map/grid.geojson"])
    def test_actor_above_uint32_400(self, client, path):
        r = client.get(path + "?actor=ffffffff00")
        assert r.status_code == 400 and r.get_json()["error"] == "bad_actor"

    @pytest.mark.parametrize("path", ["/grid.geojson", "/map/grid.geojson"])
    def test_honest_params_still_200(self, client, path):
        assert client.get(path + "?actor=ffff&since=0&size=300").status_code == 200


# ── 12. 2026-12-08 review: <int:> path params, POST numeric overflow,
#         unbounded client strings (SEC-19 / SEC-20 / SEC-21) ────────────────

class TestInt64PathParams:
    """SEC-19: Flask's <int:> converter accepts arbitrarily long digit
    strings; a 23-digit id passes routing and then sqlite3 raises
    OverflowError on the bind — an unauthenticated 500 on the public GETs.
    Out-of-int64 ids cannot exist, so each handler answers with the same
    shape its miss path answers with."""

    HUGE = "9" * 23

    def test_regions_boundary_get_not_500(self, client):
        assert client.get(f"/api/regions/{self.HUGE}/boundary").status_code == 404

    def test_regions_boundary_put_not_500(self, client):
        r = client.put(f"/api/regions/{self.HUGE}/boundary", headers=H,
                       json={"type": "Polygon", "coordinates": []})
        assert r.status_code == 404

    def test_regions_boundary_delete_not_500(self, client):
        assert client.delete(f"/api/regions/{self.HUGE}/boundary",
                             headers=H).status_code == 404

    def test_rides_stats_not_500(self, client):
        r = client.get(f"/api/rides/{self.HUGE}/stats")
        assert r.status_code == 200 and r.get_json()["count"] == 0

    def test_rides_end_not_500(self, client):
        r = client.post(f"/api/rides/{self.HUGE}/end", headers=H, json={})
        assert r.status_code == 404

    def test_admin_region_put_not_500(self, client):
        r = client.put(f"/api/admin/regions/{self.HUGE}", headers=H,
                       json={"name": "x"})
        assert r.status_code == 404


class TestDotsNumericOverflow:
    """SEC-20: huge numerics in /api/dots dot fields used to escape the
    (TypeError, ValueError) guard as sqlite3 OverflowError -> 500 on an
    authenticated-but-self-serve-keyed endpoint. They now count as per-dot
    rejects; honest dots still ack."""

    def _dot(self, **over):
        d = {"dot_id": "p1", "kind": "heard", "lat": 42.9, "lon": -78.8,
             "ts": 1_700_000_000_000}
        d.update(over)
        return d

    @pytest.mark.parametrize("field,val", [
        ("ts", "9" * 23), ("ts", float("inf")), ("ts", 10 ** 25),
        ("count", 10 ** 25), ("tier", 10 ** 25),
        ("cell_x", 10 ** 25), ("cell_y", 10 ** 25),
        ("first_ts", 10 ** 25), ("last_ts", 10 ** 25),
    ])
    def test_huge_numeric_rejects_dot_not_500(self, client, field, val):
        r = client.post("/api/dots", headers=H,
                        json={"dots": [self._dot(**{field: val})]})
        assert r.status_code == 200
        body = r.get_json()
        assert body["rejected"] == 1 and body["acked"] == []

    def test_honest_dot_still_acks(self, client):
        r = client.post("/api/dots", headers=H, json={"dots": [self._dot()]})
        assert r.status_code == 200 and r.get_json()["acked"] == ["p1"]

    def test_guid_register_huge_lat_no_500(self, client):
        # float(10**400) raises OverflowError — guids.register used to let
        # that escape its guard and 500 the whole batch.
        r = client.post("/api/dots", headers=H, json={"dots": [
            {**self._dot(dot_id="p9"), "guid": "abcd1234efgh",
             "lat": 10 ** 400, "lon": -78.8}]})
        assert r.status_code == 200


class TestClientStringCaps:
    """SEC-21: 100 KB X-Client-Id / dot_id / name values were stored
    verbatim (ward_dots / ward_sessions / rides bloat, WS-frame stuffing).
    Capped at the edge; registered cids are 8 hex chars so honest traffic
    is untouched."""

    def _db(self, client):
        return client.application.extensions["wardriving"]["db"]

    def test_huge_client_id_capped(self, client):
        r = client.post("/api/dots", headers={**H, "X-Client-Id": "z" * 100_000},
                        json={"dots": [{"dot_id": "p1", "kind": "heard",
                                        "lat": 42.9, "lon": -78.8}]})
        assert r.status_code == 200
        with self._db(client).conn() as c:
            n = c.execute("SELECT MAX(length(client_id)) n FROM ward_dots").fetchone()["n"]
        assert n is not None and n <= 64

    def test_huge_dot_id_capped(self, client):
        r = client.post("/api/dots", headers=H, json={"dots": [
            {"dot_id": "d" * 100_000, "kind": "heard", "lat": 42.9, "lon": -78.8}]})
        assert r.status_code == 200
        with self._db(client).conn() as c:
            n = c.execute("SELECT MAX(length(dot_id)) n FROM ward_dots").fetchone()["n"]
        assert n is not None and n <= 128

    def test_huge_ride_name_capped(self, client):
        r = client.post("/api/rides", headers=H, json={"name": "n" * 100_000})
        assert r.status_code in (200, 201)
        with self._db(client).conn() as c:
            n = c.execute("SELECT MAX(length(name)) n FROM rides").fetchone()["n"]
        assert n is not None and n <= 128

    def test_huge_session_name_capped(self, client):
        r = client.post("/api/sessions/start", headers=H, json={"name": "n" * 100_000})
        assert r.status_code == 200
        with self._db(client).conn() as c:
            n = c.execute("SELECT MAX(length(name)) n FROM ward_sessions").fetchone()["n"]
        assert n is not None and n <= 64


class TestRidesSessionsNumeric:
    """SEC-20 (write side): huge start_ts / end_ts used to 500 the bind."""

    def test_rides_huge_start_ts_400(self, client):
        r = client.post("/api/rides", headers=H,
                        json={"name": "r1", "start_ts": 10 ** 25})
        assert r.status_code == 400 and r.get_json()["error"] == "bad_start_ts"

    def test_rides_honest_start_ts_ok(self, client):
        r = client.post("/api/rides", headers=H,
                        json={"name": "r2", "start_ts": 1_700_000_000_000})
        assert r.status_code in (200, 201)

    def test_rides_end_huge_end_ts_400(self, client):
        rid = client.post("/api/rides", headers=H,
                          json={"name": "r3"}).get_json().get("id")
        r = client.post(f"/api/rides/{rid}/end", headers=H, json={"end_ts": 10 ** 25})
        assert r.status_code == 400 and r.get_json()["error"] == "bad_end_ts"


class TestLosNanHeights:
    """SEC-12 family (LOS variant): nan/inf antenna heights slip through
    `or 2.0` (nan is truthy) and poisoned the profile math."""

    @pytest.mark.parametrize("q", ["ha=nan", "hb=inf", "ha=-5", "hb=1e400"])
    def test_bad_heights_not_500(self, client, q):
        r = client.get(f"/api/los?pts=42.9,-78.8;43.0,-78.9&{q}")
        assert r.status_code in (200, 503)


class TestAdminRegionNumeric:
    """SEC-20 (admin side): nan/inf radius stored verbatim (radius_km=nan
    poisons later boundary math); junk center reached float() unguarded."""

    def _mk_region(self, client):
        db = client.application.extensions["wardriving"]["db"]
        with db.conn() as c:
            c.execute("INSERT INTO regions(name, min_lat, max_lat, min_lon, max_lon) "
                      "VALUES('TST', 42.0, 43.0, -79.0, -78.0)")
            row = c.execute("SELECT id FROM regions WHERE name='TST'").fetchone()
        return row["id"]

    def test_nan_radius_not_stored(self, client):
        rid = self._mk_region(client)
        r = client.put(f"/api/admin/regions/{rid}", headers=H,
                       json={"radius_miles": "nan"})
        assert r.status_code == 200
        with client.application.extensions["wardriving"]["db"].conn() as c:
            val = c.execute("SELECT radius_km FROM regions WHERE id=?",
                            (rid,)).fetchone()["radius_km"]
        assert val is None or val == val  # NULL, or at least never NaN

    def test_junk_center_400_not_500(self, client):
        rid = self._mk_region(client)
        r = client.put(f"/api/admin/regions/{rid}", headers=H,
                       json={"center_lat": "abc", "center_lon": -78.5})
        assert r.status_code == 400 and r.get_json()["error"] == "bad_center"

    def test_nan_center_400_not_500(self, client):
        rid = self._mk_region(client)
        r = client.put(f"/api/admin/regions/{rid}", headers=H,
                       json={"center_lat": "nan", "center_lon": -78.5})
        assert r.status_code == 400 and r.get_json()["error"] == "bad_center"


# ── 9. server-rung dot forgery (SEC-24, 2026-12-15) ────────────────────
# kind is client-supplied on the wire, but green/teal/yellow are
# SERVER-resolved rungs ("the server's RF ear heard this dot's packet").
# The dot-only model made ward_dots.kind the sole paint source, so a
# client-asserted kind regrew the SEC-1 guarantee through the new surface
# (probe-confirmed: kind:"#1e7e34" served a BIDIR cell with zero RF
# evidence). The /api/dots edge now corroborates each server-rung assert
# against retained src='rf' evidence — pkt_id within 1500 m (position
# binding: /api/observations exposes pkt_id publicly, so a harvested id
# must not corroborate a forged dot elsewhere) or a heard survey_guid —
# and demotes the rest to cyan (#17a2b8), the client-honest ceiling.


def _rf_hearing(app, pkt_id=None, guid=None, lat=42.97, lon=-78.78,
                ts=1796680000000, portnum="POSITION_APP"):
    """Retain an src='rf' observation — the ONLY evidence the SEC-24 clamp
    trusts (client-plantable srcs never corroborate; SEC-1/SEC-25)."""
    app.extensions["wardriving"]["sink"].on_observation(
        {"ts": ts, "src": "rf", "lat": lat, "lon": lon, "rssi": -60, "snr": 8,
         "hops": 1, "portnum": portnum, "pkt_id": pkt_id,
         "survey_guid": guid, "actor_node": 3162868602, "listener_node": 1})


def _stored_kind(app, dot_id):
    db = app.extensions["wardriving"]["db"]
    with db.conn() as c:
        r = c.execute("SELECT kind FROM ward_dots WHERE dot_id=?",
                      (dot_id,)).fetchone()
    return r["kind"] if r else None


@pytest.mark.parametrize("kind,dot_id", [
    ("#1e7e34", "f-green"),        # green / COV_BIDIR
    ("#0D9488", "f-teal"),         # teal, upper-case (resolver lowercases)
    (" #FADB14 ", "f-yellow"),     # yellow, padded + upper-case
])
def test_dots_server_rung_forgery_clamped(app, kind, dot_id):
    """A server-rung kind with zero RF evidence is demoted to cyan at the
    wire edge and must not serve a server-confirmed (BIDIR) cell."""
    c = app.test_client()
    r = c.post("/api/dots", headers={**H, "X-Client-Id": "sec24"},
               json={"dots": [{"dot_id": dot_id, "kind": kind,
                               "ts": 1796680000000,
                               "lat": 42.97, "lon": -78.78}]})
    assert r.status_code == 200 and r.get_json()["ok"]
    assert _stored_kind(app, dot_id) == "#17a2b8", \
        f"server-rung forgery not clamped: {kind!r} -> {_stored_kind(app, dot_id)}"
    cells = c.get("/api/grid").get_json()
    assert not any(x["status"] == 1 for x in cells), "forged BIDIR cell served"


def test_dots_server_rung_corroborated_by_rf_passes(app):
    """The honest re-sync: the ear retained a hearing for this pkt_id within
    the radius -> the green assert survives (prod audit 2026-12-15: all 16
    honest ungraded server-rung dots corroborate this way, p50 9 m)."""
    _rf_hearing(app, pkt_id=424242)
    c = app.test_client()
    r = c.post("/api/dots", headers={**H, "X-Client-Id": "sec24"},
               json={"dots": [{"dot_id": "p424242", "kind": "#1e7e34",
                               "pkt_id": 424242, "ts": 1796680000000,
                               "lat": 42.97, "lon": -78.78}]})
    assert r.status_code == 200
    assert _stored_kind(app, "p424242") == "#1e7e34", \
        "corroborated server-rung assert was clamped"
    cells = c.get("/api/grid").get_json()
    assert any(x["status"] == 1 for x in cells), "corroborated green not served"


def test_dots_server_rung_p_convention_corroborated(app):
    """No pkt_id field — the p<N>/p-<N> dot_id convention carries it
    (uint32-masked like grade_dot; prod-verified: p-866765181 == 3428202115,
    the two's-complement rendering folded spool rows use)."""
    _rf_hearing(app, pkt_id=3428202115)
    c = app.test_client()
    r = c.post("/api/dots", headers={**H, "X-Client-Id": "sec24"},
               json={"dots": [{"dot_id": "p-866765181", "kind": "#1e7e34",
                               "ts": 1796680000000,
                               "lat": 42.97, "lon": -78.78}]})
    assert r.status_code == 200
    assert _stored_kind(app, "p-866765181") == "#1e7e34"


def test_dots_harvested_pkt_id_far_position_clamped(app):
    """Position binding: /api/observations exposes pkt_id publicly, so a
    harvested id must NOT corroborate a forged dot ~60 km away."""
    _rf_hearing(app, pkt_id=555, lat=42.97, lon=-78.78)
    c = app.test_client()
    r = c.post("/api/dots", headers={**H, "X-Client-Id": "sec24"},
               json={"dots": [{"dot_id": "harvest", "kind": "#1e7e34",
                               "pkt_id": 555, "ts": 1796680000000,
                               "lat": 43.42, "lon": -78.00}]})
    assert r.status_code == 200
    assert _stored_kind(app, "harvest") == "#17a2b8", \
        "harvested pkt_id corroborated a far-position forgery"


def test_dots_app_src_observation_does_not_corroborate(app):
    """Only the server's own ear (src='rf') corroborates — a client-plantable
    src never does (the SEC-1 demotion holds inside the clamp too)."""
    app.extensions["wardriving"]["sink"].on_observation(
        {"ts": 1796680000000, "src": "app", "lat": 42.97, "lon": -78.78,
         "pkt_id": 777, "app_id": "x"})
    c = app.test_client()
    r = c.post("/api/dots", headers={**H, "X-Client-Id": "sec24"},
               json={"dots": [{"dot_id": "plantsrc", "kind": "#1e7e34",
                               "pkt_id": 777, "ts": 1796680000000,
                               "lat": 42.97, "lon": -78.78}]})
    assert r.status_code == 200
    assert _stored_kind(app, "plantsrc") == "#17a2b8"


def test_dots_guid_heard_corroborates(app):
    """The v2 heard-first join: a retained RF hearing carrying the dot's
    guid corroborates the assert (the trusted grader would grade it anyway —
    the clamp must not fight it)."""
    _rf_hearing(app, guid="abcdef1234567890", portnum="TEXT_MESSAGE_APP")
    c = app.test_client()
    r = c.post("/api/dots", headers={**H, "X-Client-Id": "sec24"},
               json={"dots": [{"dot_id": "guid:abcdef1234567890",
                               "kind": "#1e7e34", "guid": "abcdef1234567890",
                               "ts": 1796680000000,
                               "lat": 42.97, "lon": -78.78}]})
    assert r.status_code == 200
    assert _stored_kind(app, "guid:abcdef1234567890") == "#1e7e34"


def test_dots_client_rungs_never_clamped(app):
    """Behavior preservation: the client-honest rungs (and legacy names)
    pass through untouched — the clamp only governs server-resolved rungs."""
    c = app.test_client()
    kinds = ["#9aa0a6", "#17a2b8", "#b388ff", "#bd2130", "pending", "coverage"]
    dots = [{"dot_id": f"r{i}", "kind": k, "ts": 1796680000000,
             "lat": 42.97, "lon": -78.78} for i, k in enumerate(kinds)]
    r = c.post("/api/dots", headers={**H, "X-Client-Id": "sec24"},
               json={"dots": dots})
    assert r.status_code == 200
    for i, k in enumerate(kinds):
        assert _stored_kind(app, f"r{i}") == k, f"client rung {k} was clamped"


def test_dots_trusted_inprocess_upsert_not_clamped(app):
    """The clamp lives at the WIRE edge: in-process archive callers (grading,
    migrations, dev tools) keep full write access — this is why the gate sits
    in the route, not in DotArchive.upsert."""
    from wardriving.dots import DotArchive
    db = app.extensions["wardriving"]["db"]
    DotArchive(db).upsert("trusted", [
        {"dot_id": "t1", "kind": "#1e7e34", "ts": 1796680000000,
         "lat": 42.97, "lon": -78.78}])
    assert _stored_kind(app, "t1") == "#1e7e34"


# ── 10. survey_* planting via /api/report (SEC-25, 2026-12-15) ─────────
# observations.survey_guid is the heard-first grading join key: a client
# that could plant one over HTTP would pair its own dot sync to a
# fabricated "retained hearing" and mint a server-confirmed cell with zero
# radio (probe-confirmed chain). Only MeshIngest (in-process, src='rf')
# may set these; prod audit 2026-12-15: 100% of survey_guid/contract/paired
# rows are src='rf' (777/2643/2643), zero honest HTTP clients send them.


def test_report_strips_survey_fields(app):
    """survey_guid/contract/paired are RF-ingest-internal: a client-sent
    value is stripped at the edge, not stored."""
    c = app.test_client()
    r = c.post("/api/report", headers=H,
               json={"lat": 42.97, "lon": -78.78, "actor_node": 5150201,
                     "ts": 1796680000000, "rssi": -60,
                     "survey_guid": "deadbeefcafe1234",
                     "survey_contract": "2", "survey_paired": 1})
    assert r.status_code == 200
    db = app.extensions["wardriving"]["db"]
    with db.conn() as cc:
        row = cc.execute(
            "SELECT survey_guid, survey_contract, survey_paired"
            " FROM observations WHERE actor_node=5150201").fetchone()
    assert row is not None, "report was not stored"
    assert row["survey_guid"] is None, "client-planted survey_guid stored"
    assert row["survey_contract"] is None, "client-planted survey_contract stored"
    assert row["survey_paired"] is None, "client-planted survey_paired stored"


def test_planted_survey_guid_chain_dead(app):
    """The full probe chain, dead at both ends: plant survey_guid via
    /api/report (stripped -> no retained hearing carries it), then sync a
    dot with guid:<same> kind=green — the heard-first grade must NOT fire
    and the green assert itself is clamped (SEC-24)."""
    c = app.test_client()
    r1 = c.post("/api/report", headers=H,
                json={"lat": 42.97, "lon": -78.78, "actor_node": 5150202,
                      "ts": 1796680000000, "rssi": -60,
                      "survey_guid": "aaaa1111bbbb2222"})
    assert r1.status_code == 200
    r2 = c.post("/api/dots", headers={**H, "X-Client-Id": "sec25"},
                json={"dots": [{"dot_id": "guid:aaaa1111bbbb2222",
                                "kind": "#1e7e34", "guid": "aaaa1111bbbb2222",
                                "ts": 1796680000000,
                                "lat": 42.97, "lon": -78.78}]})
    assert r2.status_code == 200
    assert _stored_kind(app, "guid:aaaa1111bbbb2222") == "#17a2b8", \
        "planted-guid chain minted a server-confirmed dot"
    cells = c.get("/api/grid").get_json()
    assert not any(x["status"] == 1 for x in cells), \
        "planted-guid chain served a BIDIR cell"


# ── 11. region-bbox poisoning via /api/dots (SEC-26, 2026-12-15) ────────
# The auto-derive loop ran on the RAW client list: dots upsert rejected
# (Infinity/NaN coords parse fine from JSON) still reached
# expand_region_bbox, whose COALESCE(MIN/MAX) absorbed the poison — one
# junk dot served min_lat=inf to every region-scoped reader (the admin map
# center broke). The route loop is now gated on _finite_in AND the bbox
# chokepoint refuses non-finite / out-of-range points.


def test_dots_junk_coords_do_not_poison_region(app):
    c = app.test_client()
    # An honest dot first — the region must STILL grow for it (the gate
    # must not block honest auto-derive).
    r = c.post("/api/dots", headers={**H, "X-Client-Id": "sec26"},
               json={"dots": [{"dot_id": "honest", "kind": "#9aa0a6",
                               "ts": 1796680000000,
                               "lat": 42.97, "lon": -78.78}]})
    assert r.status_code == 200
    # The probe's vectors: JSON Infinity/NaN parse to floats fine; string
    # junk never reaches a float() at all.
    for i, lat in enumerate((float("inf"), float("nan"), float("-inf"),
                             "nan", "")):
        c.post("/api/dots", headers={**H, "X-Client-Id": "sec26"},
               json={"dots": [{"dot_id": f"junk{i}", "kind": "#9aa0a6",
                               "ts": 1796680000000, "lat": lat,
                               "lon": -78.78}]})
    db = app.extensions["wardriving"]["db"]
    with db.conn() as cc:
        rows = cc.execute(
            "SELECT min_lat, max_lat, min_lon, max_lon FROM regions").fetchall()
    assert rows, "no region row"
    for row in rows:
        for v in tuple(row):
            assert v is None or (isinstance(v, (int, float)) and math.isfinite(v)), \
                f"region bbox poisoned: {tuple(row)}"
    # positive control: the honest dot's point IS in the bbox, exactly
    grown = [r for r in rows if r["min_lat"] is not None]
    assert grown, "honest dot did not grow the region bbox"
    g = grown[0]
    assert (g["min_lat"], g["max_lat"], g["min_lon"], g["max_lon"]) == \
        (42.97, 42.97, -78.78, -78.78), f"honest bbox wrong: {tuple(g)}"


# ── 12. admin-login throttle (SEC-27, 2026-12-15) ───────────────────────
# The login endpoint is an unauthenticated oracle for WARD_SECRET —
# unlimited guesses per minute from the public funnel (probe: 30 wrong
# keys, all 401, no lockout). Same budget as the write endpoints; an
# honest admin logs in once per 7-day cookie.


def test_admin_login_rate_limited(monkeypatch, tmp_path):
    from wardriving.app import create_app
    monkeypatch.setenv("WARD_DB", str(tmp_path / "rl.db"))
    monkeypatch.setenv("WARD_SECRET", "test-secret-key")
    monkeypatch.setenv("WARD_RATE_LIMIT_PER_MIN", "100")
    monkeypatch.setenv("WARD_RATE_BURST", "5")
    app = create_app(ingest_mode="off")
    c = app.test_client()
    codes = [c.post("/api/admin/login", json={"key": f"wrong{i}"}).status_code
             for i in range(12)]
    assert codes[:5] == [401] * 5, f"burst budget wrong: {codes}"
    assert 429 in codes[5:], f"admin login unthrottled after burst: {codes}"
    assert not any(x >= 500 for x in codes)


def test_admin_login_correct_key_still_works(monkeypatch, tmp_path):
    from wardriving.app import create_app
    monkeypatch.setenv("WARD_DB", str(tmp_path / "ok.db"))
    monkeypatch.setenv("WARD_SECRET", "test-secret-key")
    app = create_app(ingest_mode="off")
    c = app.test_client()
    r = c.post("/api/admin/login", json={"key": "test-secret-key"})
    assert r.status_code == 200 and r.get_json()["ok"] is True
    assert "wardriving_admin" in (r.headers.get("Set-Cookie") or "")


# ── 13. non-dict dot elements (SEC-28, 2026-12-15) ──────────────────────
# dots:[5] / ["str"] / [null] / [[..]] crashed DotArchive.upsert with
# AttributeError -> 500 (the route validates the LIST, not its ELEMENTS;
# same unhandled-crash family as SEC-19/20). Junk elements are now counted
# as rejected; honest clients only ever send dicts.


@pytest.mark.parametrize("junk", [5, "str", None, [1, 2], True])
def test_dots_non_dict_elements_rejected_not_500(app, junk):
    c = app.test_client()
    r = c.post("/api/dots", headers={**H, "X-Client-Id": "sec28"},
               json={"dots": [junk]})
    assert r.status_code == 200, f"non-dict dot element 500'd: {junk!r}"
    body = r.get_json()
    assert body["ok"] is True
    assert body["rejected"] >= 1 and body["acked"] == []


def test_dots_mixed_batch_valid_dot_still_acks(app):
    c = app.test_client()
    r = c.post("/api/dots", headers={**H, "X-Client-Id": "sec28"},
               json={"dots": [5, None, "str",
                              {"dot_id": "ok1", "kind": "#9aa0a6",
                               "ts": 1796680000000,
                               "lat": 42.97, "lon": -78.78}]})
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True
    assert "ok1" in body["acked"], f"valid dot lost in mixed batch: {body}"
    assert body["rejected"] >= 3
