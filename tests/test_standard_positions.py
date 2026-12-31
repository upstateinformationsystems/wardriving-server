# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Standard positions (t_30402981): POSITION_APP recorded in its own table.

Ear (server RF) -> src='ear'; recon-forward -> src='recon'; MQTT -> never.
Precision floor gates paint_ok only, never recording. Record-before-paint:
this path writes only standard_positions.
"""
import sqlite3
import threading
import time

import pytest

from wardriving.db import COV_RX, DB
from wardriving.ingest import SerialIngest, _packet_via_mqtt


def _rows(db):
    return [dict(r) for r in db.standard_positions()]


def _pos_packet(pkt_id=0x1111, lat_i=429660050, lon_i=-787711100, pbits=None,
                **extra):
    decoded = {"portnum": "POSITION_APP",
               "position": {"latitudeI": lat_i, "longitudeI": lon_i, "altitude": 42}}
    if pbits is not None:
        decoded["position"]["precisionBits"] = pbits
    pkt = {"from": 2000000002, "channel": 1, "id": pkt_id, "decoded": decoded}
    pkt.update(extra)
    return pkt


class _FakeIface:
    class MyInfo:
        my_node_num = 0x0001
    myInfo = MyInfo()


class _Sink:
    def __init__(self, db):
        self.db = db
        self.cell_observations = []
        self.badges = []

    def on_observation(self, obs, record_only=False):
        self.cell_observations.append(obs)
        return COV_RX

    def on_node(self, node):
        self.badges.append(node)

    def on_server_ack(self, obs):
        pass

    def cell_has_proven(self, lat, lon):
        return False


def _ing(sink):
    ing = SerialIngest(sink, threading.Event(), "/dev/ttyUSB0")
    ing.iface = _FakeIface()
    return ing


# ── DB layer ────────────────────────────────────────────────────────────
def test_db_rejects_bad_src_and_stores_nullable_metrics(db):
    assert db.add_standard_position(123, 11.0, -98.0, src="mqtt") is None
    assert db.add_standard_position(123, 11.0, -98.0, src="app") is None
    rid = db.add_standard_position(123, 11.0, -98.0, src="ear", paint_ok=True)
    assert rid is not None
    row = _rows(db)[0]
    assert row["src"] == "ear" and row["paint_ok"] == 1
    assert row["snr"] is None and row["rssi"] is None  # NULL when unavailable
    assert row["received_at"] > 0


def test_db_check_constraint_rejects_other_src(db):
    with pytest.raises(sqlite3.IntegrityError):
        with db.conn() as c:
            c.execute("INSERT INTO standard_positions (node_num, lat, lon, ts,"
                      " received_at, src, paint_ok) VALUES (1, 1.0, 1.0, 1, 1, 'mqtt', 0)")


# ── Ear ingest ──────────────────────────────────────────────────────────
def test_ear_position_app_recorded_src_ear(db):
    sink = _Sink(db)
    _ing(sink)._handle(_pos_packet(pbits=32, rxRssi=-63.5, rxSnr=4.25))
    rows = _rows(db)
    assert len(rows) == 1
    r = rows[0]
    assert r["src"] == "ear" and r["node_num"] == 2000000002
    assert r["rssi"] == -63.5 and r["snr"] == 4.25
    assert r["paint_ok"] == 1 and r["precision_bits"] == 32
    assert abs(r["lat"] - 429660050 / 1e7) < 1e-9
    assert len(sink.badges) == 1, "node badge behaviour unchanged"


def test_ear_imprecise_recorded_but_paint_ineligible(db):
    sink = _Sink(db)
    # Coarse lattice (p=18, ~2.9 km) with no explicit precisionBits.
    _ing(sink)._handle(_pos_packet(lat_i=430702592, lon_i=-788791296))
    rows = _rows(db)
    assert len(rows) == 1, "imprecise positions are still recorded"
    assert rows[0]["paint_ok"] == 0
    assert sink.cell_observations == [], "precision gate still blocks cell paint"
    assert len(sink.badges) == 1


def test_ear_server_clock_stamp(db):
    sink = _Sink(db)
    before = int(time.time() * 1000)
    _ing(sink)._handle(_pos_packet(pbits=32))
    after = int(time.time() * 1000)
    r = _rows(db)[0]
    assert before <= r["received_at"] <= after
    assert before <= r["ts"] <= after


def test_mqtt_packet_never_enters_table(db):
    sink = _Sink(db)
    _ing(sink)._handle(_pos_packet(pbits=32, rxRssi=-50.0, rxSnr=5.0,
                                   viaMqtt=True))
    assert _rows(db) == [], "MQTT-sourced position must not be recorded"
    assert _packet_via_mqtt({"viaMqtt": True}) is True
    assert _packet_via_mqtt({"via_mqtt": True}) is True
    assert _packet_via_mqtt({"transportMechanism": 5}) is True
    assert _packet_via_mqtt({}) is False


def test_ear_record_does_not_write_observations(db):
    sink = _Sink(db)
    _ing(sink)._handle(_pos_packet(pbits=32, rxRssi=-60.0, rxSnr=3.0))
    # The sink recorded one coverage observation (existing path); the new
    # table is a separate record — standard_positions must not be a
    # second observations row.
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 0


# ── Recon ingest (HTTP forward) ─────────────────────────────────────────
@pytest.fixture
def observer_app(tmp_path, monkeypatch):
    from wardriving.app import create_app
    monkeypatch.setenv("WARD_DB", str(tmp_path / "recon.db"))
    monkeypatch.setenv("WARD_SECRET", "test-secret-key")
    monkeypatch.setenv("WARD_OBSERVER", "on")
    monkeypatch.delenv("WARD_AUTH", raising=False)
    a = create_app()
    yield a
    a.extensions["wardriving"]["db"].close()


def _report(client, obs):
    return client.post("/api/report", json=obs,
                       headers={"X-API-Key": "test-secret-key"})


def _std_rows(app):
    con = sqlite3.connect(str(app.extensions["wardriving"]["db"].path))
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute("SELECT * FROM standard_positions")]
    con.close()
    return rows


def test_recon_forward_recorded_src_recon(observer_app):
    r = _report(observer_app.test_client(), {
        "src": "obs", "observer_role": "recon", "app_id": "recon-1",
        "actor_node": 999, "listener_node": 111, "lat": 11.0702593,
        "lon": -98.8791297, "obs_lat": 11.05, "obs_lon": -98.8,
        "portnum": "POSITION_APP", "pkt_id": 42, "ts": 1_000_000,
        "rssi": -42.0, "snr": 5.75, "precision_bits": 32})
    assert r.get_json()["ok"] is True
    rows = _std_rows(observer_app)
    assert len(rows) == 1
    assert rows[0]["src"] == "recon" and rows[0]["paint_ok"] == 1
    assert rows[0]["rssi"] == -42.0 and rows[0]["snr"] == 5.75
    assert rows[0]["received_at"] > 1_000_000, "received_at is server clock"


def test_recon_imprecise_recorded_paint_ok_0(observer_app):
    r = _report(observer_app.test_client(), {
        "src": "obs", "observer_role": "recon", "app_id": "recon-1",
        "actor_node": 999, "listener_node": 111, "lat": 11.05, "lon": -98.8,
        "obs_lat": 11.05, "obs_lon": -98.8, "portnum": "POSITION_APP",
        "pkt_id": 43, "ts": 1_000_000, "precision_bits": 13})
    assert r.get_json()["ok"] is True
    rows = _std_rows(observer_app)
    assert len(rows) == 1 and rows[0]["src"] == "recon"
    assert rows[0]["paint_ok"] == 0
    assert rows[0]["snr"] is None and rows[0]["rssi"] is None


def test_recon_future_ts_clamped(observer_app):
    future = int(time.time() * 1000) + 3600_000  # 1 h ahead
    r = _report(observer_app.test_client(), {
        "src": "obs", "observer_role": "recon", "app_id": "recon-1",
        "actor_node": 999, "listener_node": 111, "lat": 11.05, "lon": -98.8,
        "obs_lat": 11.05, "obs_lon": -98.8, "portnum": "POSITION_APP",
        "pkt_id": 44, "ts": future, "precision_bits": 32})
    assert r.get_json()["ok"] is True
    rows = _std_rows(observer_app)
    assert len(rows) == 1
    assert rows[0]["ts"] <= int(time.time() * 1000), "future ts clamped"


def test_recon_mqtt_flagged_never_enters_table(observer_app):
    # t_30032c9e: RF-only — a recon forward carrying via_mqtt or a
    # transport_mechanism of 5 (MQTT) must not write a standard_positions row.
    base = {"src": "obs", "observer_role": "recon", "app_id": "recon-1",
            "actor_node": 999, "listener_node": 111, "lat": 11.05, "lon": -98.8,
            "obs_lat": 11.05, "obs_lon": -98.8, "portnum": "POSITION_APP",
            "pkt_id": 50, "ts": 1_000_000, "rssi": -42.0, "snr": 5.75,
            "precision_bits": 32}
    assert _report(observer_app.test_client(), {**base, "via_mqtt": True}).get_json()["ok"] is True
    assert _std_rows(observer_app) == []
    assert _report(observer_app.test_client(), {**base, "pkt_id": 51,
                                                "transport_mechanism": 5}).get_json()["ok"] is True
    assert _std_rows(observer_app) == []


def test_recon_row_carries_stable_pkt_id(observer_app):
    r = _report(observer_app.test_client(), {
        "src": "obs", "observer_role": "recon", "app_id": "recon-1",
        "actor_node": 999, "listener_node": 111, "lat": 11.05, "lon": -98.8,
        "obs_lat": 11.05, "obs_lon": -98.8, "portnum": "POSITION_APP",
        "pkt_id": 987, "ts": 1_000_000, "precision_bits": 32})
    assert r.get_json()["ok"] is True
    rows = _std_rows(observer_app)
    assert len(rows) == 1 and rows[0]["pkt_id"] == 987
    assert rows[0]["listener_node"] == 111


def test_ios_shape_recon_forward_recorded_src_recon(observer_app):
    # t_f97380ae: exact iOS SurveyController body — RF-only fields present
    # (via_mqtt False, LoRa transport 1), alt + precision_bits + rssi/snr.
    r = _report(observer_app.test_client(), {
        "src": "obs", "observer_role": "recon", "app_id": "wardriving-ios",
        "actor_node": 999, "listener_node": 111,
        "lat": 42.966005, "lon": -78.771110, "obs_lat": 42.9, "obs_lon": -78.7,
        "hops": 1, "portnum": "POSITION_APP", "pkt_id": 555,
        "via_mqtt": False, "transport_mechanism": 1,
        "precision_bits": 32, "alt": 42, "rssi": -42.0, "snr": 5.75,
        "relay_node": 222})
    assert r.get_json()["ok"] is True
    rows = _std_rows(observer_app)
    assert len(rows) == 1
    assert rows[0]["src"] == "recon" and rows[0]["pkt_id"] == 555
    assert rows[0]["precision_bits"] == 32 and rows[0]["alt"] == 42
    assert rows[0]["rssi"] == -42.0 and rows[0]["snr"] == 5.75
