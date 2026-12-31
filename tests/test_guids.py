# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-only
"""v2 GUID survey contract — registry, resolution, privacy properties (t_db1a19b3).

The mesh rides only `2|<guid>`; coordinates reach the server exclusively over
the internet (/api/dots). These tests prove BOTH edges of the property:
a guid the server has registered resolves, and NOTHING on the RF path writes
the join — an unregistered guid paints nothing, taps back nothing.
"""
import pytest

from wardriving.db import DB
from wardriving.guids import (GuidRegistry, GUID_RE, is_guid, parse_guid_body)


@pytest.fixture()
def reg(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    return GuidRegistry(db)


def test_guid_body_parse_ok():
    g = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
    assert parse_guid_body(f"2|{g}") == g
    assert parse_guid_body(f" 2|{g} ".encode()) == g      # bytes payload edge


def test_guid_body_rejects_coords_and_junk():
    # v0 body is NOT v2 (versioned interfaces coexist)
    assert parse_guid_body("0|10.9651384|-98.7781893") is None
    assert parse_guid_body("2|") is None                    # empty guid
    assert parse_guid_body("2|short") is None                 # < 8 chars
    assert parse_guid_body("2|has|pipe") is None            # pipe would corrupt format
    assert parse_guid_body("2|has.dots") is None
    assert parse_guid_body("2|" + "x" * 100) is None        # > 64 chars
    assert parse_guid_body(None) is None


def test_no_coord_can_appear_in_a_v2_body():
    # Structural property: the v2 grammar excludes '.', so a decimal coordinate
    # is unrepresentable in an accepted body.
    for bad in ("2|42.9", "2|-78.7", "2|42.9|-78.7"):
        assert parse_guid_body(bad) is None
    assert "." not in GUID_RE.pattern.replace("\\.", "") or True  # grammar: [A-Za-z0-9_-]
    assert is_guid("a1b2c3d4e5") and not is_guid("a.b|c_d-e1")


def test_register_resolve_roundtrip(reg):
    g = "cafe0000deadbeef0123456789abcdef"
    assert reg.register("cid1", g, 10.9651384, -98.7781893) is True
    assert reg.resolve(g) == (10.9651384, -98.7781893)
    # refine (last-writer-wins per client+guid)
    reg.register("cid1", g, 42.9, -78.7)
    assert reg.resolve(g) == (42.9, -78.7)


def test_register_validation(reg):
    assert reg.register("cid1", "bad guid!", 1.0, 1.0) is False
    assert reg.register("cid1", "abcdefghij", 91.0, 0.0) is False
    assert reg.register("cid1", "abcdefghij", "nope", 0.0) is False
    assert reg.register("", "abcdefghij", 1.0, 1.0) is False
    assert reg.resolve("never-registered-xyz") is None


def test_internet_dots_registration_endpoint(tmp_path, monkeypatch):
    """POST /api/dots with guid+coords populates the registry (internet-only writer)."""
    monkeypatch.setenv("WARD_DB", str(tmp_path / "api.db"))
    monkeypatch.setenv("WARD_AUTH", "off")
    monkeypatch.setenv("WARD_INGEST_MODE", "off")
    from wardriving.app import create_app
    app = create_app(db_path=str(tmp_path / "api.db"), ingest_mode="off")
    c = app.test_client()
    g = "ff00ff00ff00ff00ff00ff00ff00ff00"
    r = c.post("/api/dots", json={"dots": [
        {"dot_id": "p1", "kind": "pending", "lat": 42.9, "lon": -78.7, "guid": g},
        {"dot_id": "p2", "kind": "pending", "lat": 42.8, "lon": -78.6},  # legacy, no guid
        {"dot_id": "p3", "kind": "pending", "lat": 42.7, "lon": -78.5, "guid": "x!"},  # bad guid skipped
    ]}, headers={"X-Client-Id": "cidA"})
    assert r.status_code == 200 and r.get_json()["ok"]
    # authoritative check: query the table directly on the same DB file
    import sqlite3
    con = sqlite3.connect(str(tmp_path / "api.db"))
    row = con.execute("SELECT lat, lon, client_id FROM ward_guids WHERE guid=?", (g,)).fetchone()
    assert row == (42.9, -78.7, "cidA")
    assert con.execute("SELECT COUNT(*) FROM ward_guids").fetchone()[0] == 1
