# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for wardriving session slots (F10)."""
from wardriving.db import DB
from wardriving.sessions import SessionManager

KEY = {"X-API-Key": "test-secret-key", "X-Client-Id": "dev-a"}


def test_start_touch_end(db: DB):
    sm = SessionManager(db, max_slots=2)
    r = sm.start("dev-a", name="phone")
    assert r["ok"] and not r["resumed"] and r["active"] == 1
    # resume instead of duplicate
    r2 = sm.start("dev-a")
    assert r2["resumed"] and r2["active"] == 1
    sm.touch("dev-a")
    assert sm.end("dev-a") is True
    assert sm.active_count() == 0


def test_slot_cap_enforced(db: DB):
    sm = SessionManager(db, max_slots=1)
    first = sm.start("a")
    second = sm.start("b")
    assert first["ok"] is True
    assert second["ok"] is False and second["error"] == "slots_full"
    # ending frees a slot
    sm.end("a")
    assert sm.start("b")["ok"] is True


def test_stale_session_expires(db: DB):
    sm = SessionManager(db, ttl_ms=1000)
    sm.start("ghost")
    # simulate last_seen far in the past
    with db.conn() as c:
        c.execute("UPDATE ward_sessions SET last_seen=last_seen - 9999999")
    assert sm.active_count() == 0
    # and a new client can take the freed slot implicitly
    assert sm.start("new")["ok"] is True


def test_endpoints(client):
    r = client.post("/api/sessions/start", headers=KEY, json={"name": "test"})
    assert r.status_code == 200 and r.get_json()["ok"] is True
    lst = client.get("/api/sessions").get_json()
    assert lst["active"][0]["client_id"] == "dev-a"
    e = client.post("/api/sessions/end", headers=KEY)
    assert e.status_code == 200


def test_endpoint_requires_key(client):
    assert client.post("/api/sessions/start").status_code == 401
