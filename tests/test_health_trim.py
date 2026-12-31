# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""F3 (2026-12-26): /api/health trim — no server-internal fingerprinting.

The public health payload drops `db` (SQLite file path) and `role` (tier).
`ws_port` is deliberately KEPT: it is the functional WS-discovery field for
direct http bases, read by web static/client/app.js, Android LiveFeedGate.kt
and iOS SurveyController.swift. The watchdog block stays for ops tooling.
"""
import os

from wardriving.app import create_app


def _fresh_app(tmp_path):
    os.environ["WARD_DB"] = str(tmp_path / "app.db")
    os.environ["WARD_SECRET"] = "test-secret-key"
    os.environ.pop("WARD_AUTH", None)
    os.environ.pop("WARD_ROLE", None)
    return create_app()


def test_health_drops_db_and_role(tmp_path):
    c = _fresh_app(tmp_path).test_client()
    j = c.get("/api/health").get_json()
    assert "db" not in j, "F3: db path must not be public"
    assert "role" not in j, "F3: role must not be public"


def test_health_keeps_operational_fields(tmp_path):
    c = _fresh_app(tmp_path).test_client()
    j = c.get("/api/health").get_json()
    for k in ("ok", "version", "db_ok", "uptime_s", "counts", "obs_ts",
              "ws_port", "ts", "traceroute", "watchdog", "ingest_mode"):
        assert k in j, f"health must keep {k} — ops tooling or clients depend on it"
    assert "observations" in j["counts"] and "nodes" in j["counts"]