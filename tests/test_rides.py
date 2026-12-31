# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Named-ride CRUD + per-ride analytics endpoint tests."""


def test_create_and_list_named_ride(app):
    c = app.test_client()
    h = {"X-API-Key": "test-secret-key"}
    # create a named ride
    r = c.post("/api/rides", headers=h, json={"name": "Morning Loop", "owner": "wardriver"})
    assert r.status_code == 201
    ride = r.get_json()
    assert ride["name"] == "Morning Loop"
    rid = ride["id"]

    listed = c.get("/api/rides?days=365").get_json()
    named = [x for x in listed if x.get("named")]
    assert any(x["id"] == rid for x in named)


def test_ride_requires_auth(app):
    c = app.test_client()
    assert c.post("/api/rides", json={"name": "x"}).status_code == 401


def test_end_ride_and_stats(app):
    c = app.test_client()
    h = {"X-API-Key": "test-secret-key"}
    # seed observations inside a window
    import time
    now = int(time.time() * 1000)
    for i, _yy in enumerate((43.0, 43.01, 43.02)):
        c.post("/api/report", headers=h,
               json={"lat": 43.0 + i * 0.005, "lon": -78.8 + i * 0.005,
                     "ts": now + i * 1000, "actor_node": 0xABC, "listener_node": 0xDEF,
                     "rssi": -60 + i, "src": "app", "role": "wardriver"})
    r = c.post("/api/rides", headers=h, json={"name": "Loop", "start_ts": now - 1000})
    rid = r.get_json()["id"]
    assert r.status_code == 201
    # end it now (end_ts = now + 2s)
    c.post(f"/api/rides/{rid}/end", headers=h, json={"end_ts": now + 2000})

    st = c.get(f"/api/rides/{rid}/stats").get_json()
    assert st["ok"] is True
    assert st["count"] == 3
    assert st["distinct_actors"] == 1
    assert st["cells_hit"] >= 3
    assert st["avg_rssi"] is not None
    assert st["approx_distance_m"] >= 0


def test_ride_stats_empty_unknown(app):
    c = app.test_client()
    st = c.get("/api/rides/999999/stats").get_json()
    assert st["ok"] is True
    assert st["count"] == 0
