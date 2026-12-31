# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""F10 (2026-12-26): HSTS + CSP report-only + bounded csp-report collector."""
import json as _json
import os

from wardriving.app import create_app


def _fresh_app(tmp_path):
    os.environ["WARD_DB"] = str(tmp_path / "app.db")
    os.environ["WARD_SECRET"] = "test-secret-key"
    os.environ.pop("WARD_AUTH", None)
    os.environ.pop("WARD_ROLE", None)
    return create_app()


def test_hsts_and_csp_report_only_headers(tmp_path):
    c = _fresh_app(tmp_path).test_client()
    r = c.get("/")
    hsts = r.headers.get("Strict-Transport-Security", "")
    assert hsts.startswith("max-age="), "HSTS header missing"
    assert "preload" not in hsts, "no preload — one-way commitment, not made"
    csp = r.headers.get("Content-Security-Policy-Report-Only", "")
    assert "report-uri /api/csp-report" in csp
    assert "default-src 'self'" in csp
    assert "connect-src 'self' ws: wss:" in csp, "direct-base WS discovery needs ws/wss"
    # report-only, NOT enforcing — the enforce flip awaits a clean window
    assert r.headers.get("Content-Security-Policy") is None


def test_headers_on_api_responses_too(tmp_path):
    c = _fresh_app(tmp_path).test_client()
    r = c.get("/api/health")
    assert r.headers.get("Strict-Transport-Security", "").startswith("max-age=")
    assert "Content-Security-Policy-Report-Only" in r.headers


def test_csp_report_accepts_bounded_report(tmp_path):
    c = _fresh_app(tmp_path).test_client()
    report = {"csp-report": {
        "document-uri": "https://agent.tail9b7a54.ts.net/client/",
        "blocked-uri": "https://evil.example/x.js",
        "violated-directive": "script-src",
    }}
    r = c.post("/api/csp-report", data=_json.dumps(report),
               content_type="application/csp-report")
    assert r.status_code == 204


def test_csp_report_tolerates_control_chars_and_oversize(tmp_path):
    c = _fresh_app(tmp_path).test_client()
    nasty = {"csp-report": {"document-uri": "a\nb\x00c" * 50}}
    r = c.post("/api/csp-report", data=_json.dumps(nasty),
               content_type="application/csp-report")
    assert r.status_code == 204  # stripped before logging, never stored
    r2 = c.post("/api/csp-report", data="x" * 9000,
                content_type="application/csp-report")
    assert r2.status_code == 413  # bounded body


def test_csp_report_rejects_junk(tmp_path):
    c = _fresh_app(tmp_path).test_client()
    r = c.post("/api/csp-report", data="not json",
               content_type="application/csp-report")
    assert r.status_code == 400