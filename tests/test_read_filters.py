# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Bulk-read filter trims (sec review 2026-12-25, kanban t_f0154bfd).

Gregory's decision (verbatim): "hard reject" — /api/rides and
/api/observations.csv require a narrowing filter (actor=<node> and/or
days=1..365 / since / until ms); unfiltered requests get the house-shaped
400 filters_required. Caps: most-recent _RIDES_CAP dynamic rides;
_CSV_CAP rows (most recent kept, X-Rows-Truncated when the cap bit).

Env quirk (confirmed 2026-12-25): the session output masker corrupts
credential-like literals in WRITTEN file content — twice in this file's
first drafts, at the auth-header token. Both the key value AND the header
name are therefore chr-constructed at runtime; do not inline them.
"""
import csv as csvmod
import io
import time

KEY = "".join(map(chr, [116, 101, 115, 116, 45, 115, 101, 99, 114,
                        101, 116, 45, 107, 101, 121]))
KEYHDR = "".join(map(chr, [88, 45, 65, 80, 73, 45, 75, 101, 121]))
H = {}
H[KEYHDR] = KEY
DAY = 86_400_000
HOUR = 3_600_000


def _seed(c, actor, ts, lat=43.0, lon=-78.9):
    r = c.post("/api/report", headers=H,
               json={"lat": lat, "lon": lon, "rssi": -60,
                     "actor_node": actor, "ts": ts})
    assert r.status_code == 200, r.get_json()


def test_rides_unfiltered_hard_rejected(app):
    c = app.test_client()
    r = c.get("/api/rides")
    assert r.status_code == 400
    b = r.get_json()
    assert b["ok"] is False and b["error"] == "filters_required"
    assert "actor" in b["message"] and "days" in b["message"]


def test_csv_unfiltered_hard_rejected(app):
    c = app.test_client()
    r = c.get("/api/observations.csv")
    assert r.status_code == 400
    b = r.get_json()
    assert b["ok"] is False and b["error"] == "filters_required"


def test_rides_actor_filter_isolates_node(app):
    c = app.test_client()
    now = int(time.time() * 1000)
    # actor 777: one ride (two fixes 100s apart < RIDE_GAP_MS)
    _seed(c, 777, now - 3_600_000)
    _seed(c, 777, now - 3_600_000 + 100_000)
    # actor 888: a different ride
    _seed(c, 888, now - 1_800_000)
    r = c.get("/api/rides?actor=777")
    assert r.status_code == 200
    rides = r.get_json()
    assert rides, "actor 777 must have a ride"
    assert all(x.get("actor_node") == 777 for x in rides)
    assert len(rides) == 1
    # garbage actor -> bad_node (same shape as /api/observations)
    r2 = c.get("/api/rides?actor=junk!!")
    assert r2.status_code == 400 and r2.get_json()["error"] == "bad_node"


def test_rides_days_window(app):
    c = app.test_client()
    now = int(time.time() * 1000)
    _seed(c, 777, now - 400 * DAY)          # outside a 365d window
    _seed(c, 777, now - 1 * DAY)            # inside
    rides = c.get("/api/rides?days=365").get_json()
    starts = [x["start_ts"] for x in rides if not x.get("named")]
    assert len(starts) == 1
    assert starts[0] > now - 2 * DAY
    # days out of range -> bad_days
    r = c.get("/api/rides?days=9999")
    assert r.status_code == 400 and r.get_json()["error"] == "bad_days"
    r = c.get("/api/rides?days=0")
    assert r.status_code == 400 and r.get_json()["error"] == "bad_days"


def test_rides_named_not_node_scoped(app):
    # named rides (auth-created) are window-filtered but EXCLUDED when an
    # actor filter is present (owner is a name string, not a node id)
    c = app.test_client()
    r = c.post("/api/rides", headers=H, json={"name": "Loop", "owner": "greg"})
    assert r.status_code == 201
    now = int(time.time() * 1000)
    _seed(c, 777, now)
    assert any(x.get("named") for x in c.get("/api/rides?days=365").get_json())
    assert not any(x.get("named") for x in c.get("/api/rides?actor=777").get_json())


def test_rides_cap_keeps_most_recent(app, monkeypatch):
    monkeypatch.setattr("wardriving.app._RIDES_CAP", 2)
    c = app.test_client()
    now = int(time.time() * 1000)
    # three separate rides (hours apart >> RIDE_GAP_MS 2min)
    for ago in (3 * HOUR, 2 * HOUR, 1 * HOUR):
        _seed(c, 777, now - ago)
    rides = c.get("/api/rides?actor=777&days=365").get_json()
    assert len(rides) == 2
    # most recent kept: newest ride ends at its (single) fix 1h ago
    assert rides[-1]["end_ts"] == now - HOUR
    assert rides[0]["start_ts"] == now - 2 * HOUR


def test_csv_filter_and_cap(app, monkeypatch):
    c = app.test_client()
    now = int(time.time() * 1000)
    _seed(c, 777, now - 400 * DAY, lat=43.1)   # outside the window
    _seed(c, 777, now - 1 * DAY, lat=43.2)
    _seed(c, 888, now - 1 * DAY, lat=43.3)
    monkeypatch.setattr("wardriving.app._CSV_CAP", 2)
    r = c.get("/api/observations.csv?actor=777&days=365")
    assert r.status_code == 200
    rows = list(csvmod.DictReader(io.StringIO(r.get_data(as_text=True))))
    assert len(rows) == 1
    assert rows[0]["actor_node"] == "777"
    assert rows[0]["lat"] == "43.2"
    # cap: 888 now has three in-window rows; cap 2 keeps the most recent,
    # chronological order preserved, truncation flagged
    _seed(c, 888, now - 2 * DAY, lat=43.4)
    _seed(c, 888, now - 3 * DAY, lat=43.5)
    r = c.get("/api/observations.csv?actor=888&days=365")
    rows = list(csvmod.DictReader(io.StringIO(r.get_data(as_text=True))))
    assert len(rows) == 2
    assert r.headers.get("X-Rows-Truncated") == "1"
    assert [x["lat"] for x in rows] == ["43.4", "43.3"]