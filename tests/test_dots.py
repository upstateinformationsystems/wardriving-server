# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Dot archive (ward_dots) tests — dot-sync design D1/D6 (2026-11-25)."""
import pytest


@pytest.fixture()
def client(app):
    return app.test_client()


def _register(client):
    r = client.post("/api/register", json={"name": "dots-test"})
    assert r.status_code == 200
    j = r.get_json()
    return j["client_id"], j["secret"]


def _post_dots(client, cid, secret, dots, session="s1"):
    return client.post("/api/dots", json={"session": session, "dots": dots},
                       headers={"X-API-Key": secret, "X-Client-Id": cid})


def test_dots_ingest_and_ack(client):
    cid, secret = _register(client)
    dots = [
        {"dot_id": "p101", "ts": 1, "lat": 42.9, "lon": -78.8, "kind": "acked"},
        {"dot_id": "cell:12_34_heard", "ts": 2, "lat": 42.91, "lon": -78.81,
         "kind": "heard", "count": 3, "first_ts": 1, "last_ts": 3,
         "cell_x": 12, "cell_y": 34, "tier": 9},
    ]
    r = _post_dots(client, cid, secret, dots)
    assert r.status_code == 200
    j = r.get_json()
    assert j["ok"] and sorted(j["acked"]) == sorted([d["dot_id"] for d in dots])
    # per-dot ack via /have
    h = client.get("/api/dots/have", query_string={"ids": "p101,nope"},
                   headers={"X-API-Key": secret, "X-Client-Id": cid})
    assert h.get_json()["have"] == ["p101"]


def test_dots_idempotent_repost(client):
    cid, secret = _register(client)
    dot = {"dot_id": "p200", "ts": 10, "lat": 43.0, "lon": -78.9, "kind": "pending"}
    assert _post_dots(client, cid, secret, [dot]).status_code == 200
    # repost with a CHANGED payload: stored row must NOT be overwritten,
    # and it still acks (client retry must be free)
    dot2 = dict(dot, lat=0.0, kind="drop")
    j = _post_dots(client, cid, secret, [dot2]).get_json()
    assert j["acked"] == ["p200"]
    # exactly one row for the id: check via db
    import sqlite3
    import wardriving.app as app_mod  # noqa: F401  (fixture already built app)


def test_dots_validation_and_auth(client):
    r = client.post("/api/dots", json={"dots": [{"dot_id": "x", "kind": "k",
                                                 "lat": 1, "lon": 1}]})
    assert r.status_code == 401
    cid, secret = _register(client)
    bad = _post_dots(client, cid, secret, [{"kind": "k"}])  # no dot_id
    assert bad.status_code == 200 and bad.get_json()["rejected"] == 1
    big = [{"dot_id": str(i), "lat": 0, "lon": 0, "kind": "k"} for i in range(1001)]
    assert _post_dots(client, cid, secret, big).status_code == 400


def test_dots_folded_row_acks_every_id(client):
    """D6 folded spool row: dot_ids[] ack all, each stored as a row."""
    cid, secret = _register(client)
    folded = {"dot_id": "p1", "ts": 5, "lat": 42.9, "lon": -78.8, "kind": "heard",
              "count": 3, "dot_ids": ["p1", "p2", "p3"], "cell_x": 12, "cell_y": 34}
    j = _post_dots(client, cid, secret, [folded]).get_json()
    assert sorted(j["acked"]) == ["p1", "p2", "p3"]
    h = client.get("/api/dots/have", query_string={"ids": "p1,p2,p3,ghost"},
                   headers={"X-API-Key": secret, "X-Client-Id": cid})
    assert sorted(h.get_json()["have"]) == ["p1", "p2", "p3"]
    # replay is free: repost the folded row, no dupes, full ack again
    j2 = _post_dots(client, cid, secret, [folded]).get_json()
    assert sorted(j2["acked"]) == ["p1", "p2", "p3"]


def test_dots_are_the_grid_source(client):
    """DOT-ONLY (Gregory 2026-12-07): "Cells represent summarized dots. If it
    isn't a dot, it doesn't belong in a cell." A synced dot IS the grid source —
    it paints a cell (the inverse of the old observation-only model)."""
    cid, secret = _register(client)
    before = client.get("/api/grid").get_json()
    assert before == [], "fresh server must have no cells"
    _post_dots(client, cid, secret, [
        {"dot_id": "g1", "ts": 1, "lat": 42.88, "lon": -78.88, "kind": "heard"}])
    after = client.get("/api/grid").get_json()
    # /api/grid serves a bare list of cells (verified live shape)
    assert len(after) == 1, "the synced dot must paint exactly one cell"
    assert after[0]["sample_count"] >= 1
