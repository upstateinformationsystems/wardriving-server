# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Dot-sourced cells + dot grading (Gregory's rule, 2026-12-07).

RULE: "Cells represent summarized dots. If it isn't a dot, it doesn't belong
in a cell." The client's session dot (ward_dots) is the ONLY paintable
artifact. Server observations are retained in full but never paint.

MODEL: client makes a dot -> server (or a recon client on the Wardriving
channel) hears it -> the hearing grades the dot via the exact pkt_id join ->
the dot's kind flips (green/teal/yellow) -> the cell re-summarizes.
"""
import pytest


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("WARD_DB", str(tmp_path / "dotcells.db"))
    monkeypatch.setenv("WARD_AUTH", "off")
    from wardriving.app import create_app
    a = create_app()
    return a


def _grid(app):
    return app.test_client().get("/api/grid").get_json()


def _seed_dot(app, client_id="c1", dot_id="d1", kind="#9aa0a6",
              lat=42.97, lon=-78.78, pkt_id=None, ts=1796680000000):
    """Sync one client dot through the real /api/dots wire path."""
    body = {"dots": [{"dot_id": dot_id, "kind": kind, "ts": ts,
                      "lat": lat, "lon": lon}]}
    if pkt_id is not None:
        body["dots"][0]["pkt_id"] = pkt_id
    r = app.test_client().post("/api/dots", json=body,
                               headers={"X-Client-Id": client_id})
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def _seed_observation(app, **kw):
    """Store a raw observation through the sink (record path)."""
    sink = app.extensions["wardriving"]["sink"]
    base = {"ts": 1796680000000, "src": "app", "lat": 42.97, "lon": -78.78,
            "app_id": "test"}
    base.update(kw)
    sink.on_observation(base)


# ── the rule: only dots paint ───────────────────────────────────────────

def test_observation_alone_paints_nothing(app):
    """An observation is NOT a dot — it must never create a cell."""
    _seed_observation(app, src="app", actor_node=111)
    _seed_observation(app, src="rf", actor_node=222, rssi=-42.0,
                      portnum="POSITION_APP")
    assert _grid(app) == [], "a raw observation painted a cell"


def test_dot_paints_a_cell(app):
    """A synced dot is the only artifact that yields a cell."""
    _seed_dot(app, kind="#9aa0a6")   # gray/pending
    cells = _grid(app)
    assert len(cells) == 1, "a dot must paint exactly one cell"
    assert cells[0]["sample_count"] >= 1


def test_cell_status_is_best_dot_kind(app):
    """The cell shows its top recorded dot (monotone climb)."""
    _seed_dot(app, dot_id="g", kind="#9aa0a6")   # gray
    _seed_dot(app, dot_id="c", kind="#17a2b8")   # cyan/acked
    cells = _grid(app)
    assert len(cells) == 1
    # cyan (RX=5) outranks gray (DROP=0)
    assert cells[0]["status"] == 5, cells[0]["status"]


# ── grading: the hearing grades the dot, never paints ───────────────────

def test_grading_flips_dot_green_via_pkt_id(app):
    """Server ear hears the dot's packet -> the dot grades green in place."""
    from wardriving import dot_cells as dc
    db = app.extensions["wardriving"]["db"]
    _seed_dot(app, kind="#9aa0a6", pkt_id=407725829)   # gray, pkt stamped
    # the ear hears packet 407725829
    assert dc.grade_dot(db, 407725829, dc.GRADE_GREEN) is True
    # the dot's kind is now green -> the cell re-summarizes to BIDIR (1)
    cells = _grid(app)
    assert len(cells) == 1
    assert cells[0]["status"] == 1, f"dot did not grade green: {cells[0]['status']}"


def test_grading_never_demotes(app):
    """A green dot stays green under a weaker grade."""
    from wardriving import dot_cells as dc
    db = app.extensions["wardriving"]["db"]
    # SEC-24 (2026-12-15): the wire edge demotes uncorroborated server-rung
    # asserts — seed the ear's retained hearing for the dot's pkt first, so
    # the green sync is corroborated (the honest flow: server_ack after a
    # real RF hearing, then the client re-syncs its confirmed dot).
    _seed_observation(app, src="rf", pkt_id=1, portnum="POSITION_APP")
    _seed_dot(app, kind="#1e7e34", pkt_id=1)   # corroborated -> stays green
    assert dc.grade_dot(db, 1, dc.GRADE_TEAL) is False   # teal < green
    cells = _grid(app)
    assert cells[0]["status"] == 1   # still BIDIR/green


def test_grading_recon_teal_yellow(app):
    """A recon hearing grades the dot teal/yellow by the ladder tier."""
    from wardriving import dot_cells as dc
    db = app.extensions["wardriving"]["db"]
    _seed_dot(app, dot_id="t", kind="#b388ff", pkt_id=10)  # purple/heard
    assert dc.grade_dot(db, 10, dc.GRADE_TEAL) is True
    cells = _grid(app)
    # teal -> COV_OBS_TEAL (8)
    assert any(c["status"] == 8 for c in cells), cells


def test_unmatched_pkt_id_is_noop(app):
    """Grading a pkt_id with no matching dot changes nothing, paints nothing."""
    from wardriving import dot_cells as dc
    db = app.extensions["wardriving"]["db"]
    assert dc.grade_dot(db, 999999, dc.GRADE_GREEN) is False
    assert _grid(app) == []


def test_dot_only_cell_survives_observation_wipe(app):
    """The cell lives on the dot, independent of the observation table."""
    db = app.extensions["wardriving"]["db"]
    _seed_dot(app, kind="#17a2b8")
    _seed_observation(app, src="rf", actor_node=5, rssi=-40.0)
    assert len(_grid(app)) == 1
    # wipe observations entirely — the dot's cell must survive
    with db.conn() as c:
        c.execute("DELETE FROM observations")
    assert len(_grid(app)) == 1, "cell depended on observations, not the dot"


# ── registry markers never paint (Gregory 2026-12-08 iOS phantom-cell bug) ──

def test_guid_marker_paints_no_cell(app):
    """A 'guid' registry-marker dot must NEVER create a cell.

    iOS bug report 2026-12-08: the DEV map showed phantom cells
    (status=0, sample_count=0) painted from guid registration rows. The
    cell was being created BEFORE the guid-skip check, so a guid row
    spawned an empty DROP cell that painted on the map.
    """
    _seed_dot(app, dot_id="guid:abc123", kind="guid")
    assert _grid(app) == [], "a guid registration row painted a phantom cell"


def test_guid_marker_alongside_real_dot_paints_only_the_real_dot(app):
    """A guid row + a real dot in the same spot: only the real dot paints,
    and the guid contributes nothing to the cell's count."""
    _seed_dot(app, dot_id="guid:abc123", kind="guid", lat=42.97, lon=-78.78)
    _seed_dot(app, dot_id="real1", kind="#17a2b8", lat=42.97, lon=-78.78)
    cells = _grid(app)
    assert len(cells) == 1, cells
    # sample_count counts only the real cyan dot, not the guid marker.
    assert cells[0]["sample_count"] == 1, cells[0]
    assert cells[0]["status"] == 5   # COV_RX (cyan), not DROP


def test_guid_only_region_query_paints_nothing(app):
    """The region-scoped (grid_replay) path must also skip guid markers —
    this was the exact path the iOS client hit."""
    _seed_dot(app, dot_id="guid:abc123", kind="guid", lat=42.97, lon=-78.78)
    r = app.test_client().get("/api/grid?region=1")
    assert r.status_code == 200
    cells = r.get_json()
    # region=1 may not exist (bbox None -> empty) or may scope to nothing;
    # either way a guid marker must not produce a cell.
    assert cells == [], f"guid marker painted a cell on the replay path: {cells}"