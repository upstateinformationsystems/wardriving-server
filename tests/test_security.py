# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Security headers + optional read-auth tests."""

from wardriving.app import create_app


def test_security_headers_present(app):
    c = app.test_client()
    r = c.get("/api/health")
    assert r.headers.get("X-Content-Type-Options") == "nosniff"
    assert r.headers.get("Referrer-Policy") == "no-referrer"
    assert r.headers.get("X-Frame-Options") == "DENY"
    assert "no-store" in r.headers.get("Cache-Control", "")


def test_api_no_store_only_on_api(app):
    c = app.test_client()
    # homepage is a static page — not forced no-store
    r = c.get("/")
    assert "no-store" not in r.headers.get("Cache-Control", "")


def test_read_auth_off_by_default(app):
    c = app.test_client()
    assert c.get("/api/grid").status_code == 200   # no key, still open


def test_read_auth_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setenv("WARD_DB", str(tmp_path / "ra.db"))
    monkeypatch.setenv("WARD_SECRET", "test-secret-key")
    monkeypatch.setenv("WARD_AUTH_READ", "1")
    a = create_app()
    try:
        c = a.test_client()
        # no key -> 401 on reads
        assert c.get("/api/grid").status_code == 401
        # with key -> 200
        r = c.get("/api/grid", headers={"X-API-Key": "test-secret-key"})
        assert r.status_code == 200
    finally:
        a.extensions["wardriving"]["db"].close()
