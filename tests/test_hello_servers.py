# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for multi-region discovery: GET /api/hello + GET /api/servers.

hello is the client's "which server am I talking to" handshake; servers is
the public regional directory. Contract lives in
wardriving-internal-notes/docs/MULTI_REGION_SERVERS.md §8.
"""


def test_hello_announces_grid_params(client):
    """Grid params are the federation/handshake gate: a client must refuse a
    server whose cell_size or GRID_REF_LAT disagree with its own constants."""
    r = client.get("/api/hello")
    assert r.status_code == 200
    j = r.get_json()
    assert j["ok"] is True
    assert j["cell_size"] == 300.0
    assert j["grid_ref_lat"] == 43.0
    assert j["registration"] == "open"
    assert isinstance(j["version"], str) and j["version"]


def test_hello_region_from_env(client, monkeypatch):
    monkeypatch.setenv("WARD_REGION_CODE", "ROC")
    monkeypatch.setenv("WARD_REGION_NAME", "Rochester, NY")
    monkeypatch.setenv("WARD_REGION_LAT", "43.1566")
    monkeypatch.setenv("WARD_REGION_LON", "-77.6088")
    j = client.get("/api/hello").get_json()
    assert j["region_code"] == "ROC"
    assert j["region_name"] == "Rochester, NY"
    assert abs(j["lat"] - 43.1566) < 1e-6 and abs(j["lon"] + 77.6088) < 1e-6


def test_hello_register_mode_env(client, monkeypatch):
    monkeypatch.setenv("WARD_REGISTER_MODE", "invite")
    assert client.get("/api/hello").get_json()["registration"] == "invite"


def test_hello_region_falls_back_to_db(client, app):
    """No env identity → first regions row that declares an IATA code."""
    db = app.extensions["wardriving"]["db"]
    region = db.create_region("Fallback Region")
    db.set_region_identity(region["id"], code="BUF")
    j = client.get("/api/hello").get_json()
    assert j["region_code"] == "BUF"


def test_hello_unconfigured_is_still_ok(client):
    """An unconfigured server answers hello with null region, not an error —
    clients may still connect manually; only identity is unknown."""
    j = client.get("/api/hello").get_json()
    assert j["ok"] is True and j["region_code"] is None


def test_servers_serves_repo_directory(client):
    j = client.get("/api/servers").get_json()
    assert j["ok"] is True
    iatas = [s["iata"] for s in j["servers"]]
    assert "BUF" in iatas
    buf = next(s for s in j["servers"] if s["iata"] == "BUF")
    assert buf["url"].startswith("https://")


def test_servers_filters_invalid_entries(client, monkeypatch, tmp_path):
    f = tmp_path / "servers.json"
    f.write_text('{"updated":"x","servers":['
                 '{"iata":"OK","url":"https://ok.example/"},'
                 '{"url":"https://no-iata.example"},'
                 '{"iata":"N","url":"http://insecure.example"}]}')
    monkeypatch.setenv("WARD_SERVERS_FILE", str(f))
    j = client.get("/api/servers").get_json()
    assert len(j["servers"]) == 1
    assert j["servers"][0]["url"] == "https://ok.example"  # trailing slash trimmed


def test_servers_missing_file_404(client, monkeypatch, tmp_path):
    monkeypatch.setenv("WARD_SERVERS_FILE", str(tmp_path / "nope.json"))
    assert client.get("/api/servers").status_code == 404


def test_servers_directory_page(client):
    r = client.get("/directory")
    assert r.status_code == 200
    assert b"pick your region" in r.data.lower()
