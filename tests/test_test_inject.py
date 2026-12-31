# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for DEV-ONLY Moto-G position trust in /api/report (WARD_TRUST_MOTO_G).

The on-device native-app drive-test has the phone report its OWN surveyed position
over the internet. In DEV only, the moto-g-power key is trusted to tell the truth:
its src=app report is promoted to src=rf so the cell it greened actually counts.
Strictly gated on WARD_TRUST_MOTO_G=1 (never set in prod) AND the moto-g key.
"""
import pytest
from wardriving.app import create_app

MOTO_G_CLIENT_ID = "e35e572a"
MOTO_G_SECRET = "0123456789abcdef0123456789abcdef"  # synthetic test secret (real device credential removed for release; rotate anywhere it was ever used)


@pytest.fixture
def trust_app(tmp_path, monkeypatch):
    """App with WARD_TRUST_MOTO_G=1 and a moto-g client registered."""
    monkeypatch.setenv("WARD_DB", str(tmp_path / "trust.db"))
    monkeypatch.setenv("WARD_SECRET", "test-secret-key")
    monkeypatch.setenv("WARD_TRUST_MOTO_G", "1")
    monkeypatch.delenv("WARD_AUTH", raising=False)
    a = create_app()
    db = a.extensions["wardriving"]["db"]
    db.register_client("moto-g-power", client_id=MOTO_G_CLIENT_ID, secret=MOTO_G_SECRET)
    yield a
    db.close()


def test_moto_g_report_promoted_to_rf(trust_app):
    """Moto-g reports through the NORMAL /api/report; its src=app is promoted to rf."""
    c = trust_app.test_client()
    r = c.post("/api/report", headers={"X-API-Key": MOTO_G_SECRET},
               json={"lat": 43.0, "lon": -78.0})
    assert r.status_code == 200, r.get_json()
    db = trust_app.extensions["wardriving"]["db"]
    with db.conn() as con:
        row = con.execute(
            "SELECT src, manual_position FROM observations ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert row["src"] == "rf"   # accepted as a real hearing


def test_non_moto_g_client_not_promoted(trust_app):
    """Another registered client is NOT promoted — stays src=app."""
    db = trust_app.extensions["wardriving"]["db"]
    other = db.register_client("other")["secret"]
    c = trust_app.test_client()
    r = c.post("/api/report", headers={"X-API-Key": other},
               json={"lat": 43.0, "lon": -78.0})
    assert r.status_code == 200
    with db.conn() as con:
        row = con.execute(
            "SELECT src FROM observations ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert row["src"] == "app"  # NOT trusted


def test_trust_off_by_default(tmp_path, monkeypatch):
    """Without WARD_TRUST_MOTO_G, even the moto-g key stays src=app."""
    monkeypatch.setenv("WARD_DB", str(tmp_path / "off.db"))
    monkeypatch.setenv("WARD_SECRET", "test-secret-key")
    monkeypatch.delenv("WARD_TRUST_MOTO_G", raising=False)
    monkeypatch.delenv("WARD_AUTH", raising=False)
    a = create_app()
    try:
        db = a.extensions["wardriving"]["db"]
        db.register_client("moto-g-power", client_id=MOTO_G_CLIENT_ID, secret=MOTO_G_SECRET)
        c = a.test_client()
        r = c.post("/api/report", headers={"X-API-Key": MOTO_G_SECRET},
                   json={"lat": 43.0, "lon": -78.0})
        assert r.status_code == 200
        with db.conn() as con:
            row = con.execute(
                "SELECT src FROM observations ORDER BY id DESC LIMIT 1"
            ).fetchone()
        assert row["src"] == "app"  # dev-trust OFF -> not promoted
    finally:
        a.extensions["wardriving"]["db"].close()