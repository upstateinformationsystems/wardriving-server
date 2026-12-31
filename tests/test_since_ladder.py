# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Regression: ?since= delta must honor the known ladder position.

A cell that already climbed to green (BIDIR) must never be re-served at a
lower rung by a `since=` delta that only sees a newer low-rung (red/DROP)
dot in the same cell — the delta window filters by dot `ts`, but the cell's
status is the BEST dot ever recorded in it (monotone climb). Likewise a
dot graded in place (graded_ts, no ts bump) must re-enter the delta so
promotions are not missed.

Before the fix: query_cells(since_ms=between) aggregates ONLY the red dot
-> status COV_DROP (green flips red mid-drive). After: status stays
COV_BIDIR while the cell is still reported as changed.
"""
import pytest

GREEN = "#1e7e34"
RED = "#bd2130"
GRAY = "#9aa0a6"


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("WARD_DB", str(tmp_path / "since_ladder.db"))
    monkeypatch.setenv("WARD_AUTH", "off")
    from wardriving.app import create_app
    return create_app()


def _dot(app, client_id, dot_id, kind, ts, lat=42.97, lon=-78.78, pkt_id=None):
    body = {"dots": [{"dot_id": dot_id, "kind": kind, "ts": ts,
                      "lat": lat, "lon": lon}]}
    if pkt_id is not None:
        body["dots"][0]["pkt_id"] = pkt_id
    r = app.test_client().post("/api/dots", json=body,
                               headers={"X-Client-Id": client_id})
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def _invalidate(app):
    app.extensions["wardriving"]["coverage"]._invalidate_replay_cache()
    hc = app.config.get("HOT_CACHE")
    if hc is not None:
        hc.invalidate()


def _rf_hearing(app, pkt_id, lat=42.97, lon=-78.78, ts=1_000_000):
    """Retain an src='rf' observation — the only evidence the SEC-24 clamp
    trusts (security review 2026-12-15). Migrated 2026-12-26: this test
    pins the ?since= delta contract, so the green assert now carries RF
    corroboration exactly like an honest post-hearing sync does."""
    app.extensions["wardriving"]["sink"].on_observation(
        {"ts": ts, "src": "rf", "lat": lat, "lon": lon, "rssi": -60, "snr": 8,
         "hops": 1, "portnum": "POSITION_APP", "pkt_id": pkt_id,
         "actor_node": 3162868602, "listener_node": 1})


def test_since_delta_does_not_regress_climbed_cell(app):
    # Green dot first (old ts), then a red timeout dot (new ts) same cell.
    # The green assert carries pkt corroboration from a retained RF hearing;
    # an uncorroborated server-rung assertion is clamped to cyan at the wire
    # edge (pinned by test_security_validation.py), which is not what this
    # test is about.
    _rf_hearing(app, pkt_id=1001)
    _dot(app, "c1", "g1", GREEN, ts=1_000_000, pkt_id=1001)
    _dot(app, "c1", "r1", RED, ts=2_000_000)
    _invalidate(app)

    full = app.test_client().get("/api/grid").get_json()
    assert len(full) == 1 and full[0]["status"] == 1, full  # COV_BIDIR green

    delta = app.test_client().get("/api/grid?since=1500000").get_json()
    assert len(delta) == 1, delta
    assert delta[0]["status"] == 1, (
        f"delta regressed a climbed cell to {delta[0]['status']} "
        "(green flipped red via ?since= window)")


def test_since_delta_sees_inplace_grade(app):
    # Gray dot, then grade it green via the pkt_id join (graded_ts only —
    # dot ts stays old). A since= cursor before the grade must still
    # surface the cell at the graded rung.
    _dot(app, "c1", "d1", GRAY, ts=1_000_000, pkt_id=4242)
    from wardriving import dot_cells as _dc
    from wardriving.db import DB
    db = app.extensions["wardriving"]["db"]
    assert _dc.grade_dot(db, 4242, _dc.GRADE_GREEN)
    _invalidate(app)

    delta = app.test_client().get("/api/grid?since=1500000").get_json()
    assert len(delta) == 1, delta
    assert delta[0]["status"] == 1, delta
