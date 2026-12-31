# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Recon parity (t_fa0892b0): a recon forward must store the same data set
the server ear stores. Covers:

* client: reconForwardBody (app.js) + decodePosition precision_bits (radio.js)
* server: observer /api/report stores rssi/snr/alt/precision_bits, resolves
  guid-v2 forwards via the internet registry, drops unknown guids
* parity: the same POSITION_APP packet through the ear (MeshIngest) and
  through the recon forward — stored rows compared field-by-field.
"""
import base64
import json
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "wardriving" / "static" / "client" / "app.js"
RADIO_JS = ROOT / "wardriving" / "static" / "client" / "radio.js"
NODE = shutil.which("node")


# ── client: reconForwardBody ──────────────────────────────────────────────

def _extract_fn(src, name):
    start = src.index(f"function {name}")
    i, depth = start, 0
    while True:
        c = src[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
        i += 1


def _recon_body(pkt, my_node=111, obs_lat=11.05, obs_lon=-98.8):
    src = APP_JS.read_text(encoding="utf-8")
    prelude = "\n".join(
        l.strip() for l in src.splitlines()
        if l.strip().startswith("const WARD_POS_RE") or l.strip().startswith("const WARD_GUID_RE"))
    code = f"""
{prelude}
const reportAppId = () => "test-app";
{_extract_fn(src, "reconForwardBody")}
const out = reconForwardBody({json.dumps(pkt)}, {my_node}, {obs_lat}, {obs_lon});
process.stdout.write(JSON.stringify(out));
"""
    p = subprocess.run([NODE, "--input-type=module", "-e", code],
                       capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stderr[-500:]
    return json.loads(p.stdout)


@pytest.fixture(autouse=True)
def _need_node():
    if not NODE:
        pytest.skip("node not available")


def test_legacy_text_forward_carries_rf_fields():
    body = _recon_body({
        "from": 999, "id": 42, "portnum": 1, "payload": {"text": "0|11.05|-98.8"},
        "rxRssi": -63.5, "rxSnr": 4.25, "channel": 2,
        "hopStart": 3, "hopLimit": 1, "relayNode": 555})
    assert body["src"] == "obs" and body["observer_role"] == "recon"
    assert body["actor_node"] == 999 and body["listener_node"] == 111
    assert body["lat"] == 11.05 and body["lon"] == -98.8
    assert body["rssi"] == -63.5 and body["snr"] == 4.25 and body["channel"] == 2
    assert body["hops"] == 2 and body["relay_node"] == 555 and body["pkt_id"] == 42
    assert body["obs_lat"] == 11.05 and body["obs_lon"] == -98.8
    assert body["contract_v"] == "0" and body["survey_paired"] == 0
    assert "alt" not in body and "precision_bits" not in body  # TEXT bears neither


def test_guid_v2_forward_has_no_coords_but_guid():
    body = _recon_body({
        "from": 999, "id": 43, "portnum": 1, "payload": {"text": "2|ab12cd34ef56ab12cd34ef56ab12cd34"},
        "rxRssi": -70.0, "rxSnr": 3.0, "channel": 1, "hopStart": 1, "hopLimit": 1})
    assert body["survey_guid"] == "ab12cd34ef56ab12cd34ef56ab12cd34"
    assert body["contract_v"] == "2" and body["survey_contract"] == "2"
    assert body["survey_paired"] == 1 and "lat" not in body and "lon" not in body
    assert body["rssi"] == -70.0 and body["snr"] == 3.0


def test_position_app_forward_carries_alt_and_precision():
    body = _recon_body({
        "from": 999, "id": 44, "portnum": 3,
        "position": {"lat": 11.0702593, "lon": -98.8791297, "alt": 180, "precisionBits": 32},
        "rxRssi": -42.0, "rxSnr": 5.75, "channel": 1, "hopStart": 2, "hopLimit": 0})
    assert body["portnum"] == "POSITION_APP"
    assert body["lat"] == 11.0702593 and body["alt"] == 180
    assert body["precision_bits"] == 32 and body["rssi"] == -42.0 and body["snr"] == 5.75
    assert body["hops"] == 2


def test_self_and_non_wardriving_packets_not_forwarded():
    assert _recon_body({"from": 111, "id": 1, "portnum": 1,
                        "payload": {"text": "0|11.0|-98.8"}}) is None
    assert _recon_body({"from": 999, "id": 1, "portnum": 1,
                        "payload": {"text": "hello there"}}) is None
    assert _recon_body({"from": 999, "id": 1, "portnum": 67}) is None


def test_mqtt_heard_packets_never_forwarded():
    # t_30032c9e RF-only: via_mqtt or transport_mechanism 5 (MQTT) -> null;
    # LoRa transport (1..4) or absent transport still forwards.
    pos = {"from": 999, "id": 45, "portnum": 3,
           "position": {"lat": 11.0702593, "lon": -98.8791297, "alt": 180,
                        "precisionBits": 32},
           "rxRssi": -42.0, "rxSnr": 5.75, "channel": 1, "hopStart": 2, "hopLimit": 0}
    assert _recon_body({**pos, "viaMqtt": True}) is None
    assert _recon_body({**pos, "transportMechanism": 5}) is None
    body = _recon_body({**pos, "transportMechanism": 1})
    assert body["portnum"] == "POSITION_APP" and body["pkt_id"] == 45
    assert body["via_mqtt"] is False and body["transport_mechanism"] == 1
    assert body["rssi"] == -42.0 and body["snr"] == 5.75
    assert _recon_body({**pos, "id": None}) is None  # no stable packet id -> no forward


def test_decode_position_precision_bits():
    # Position protobuf: 1 sfixed32 lat_i, 2 sfixed32 lon_i, 3 varint alt,
    # 23 varint precision_bits.
    def fixed32(v):
        return list(v.to_bytes(4, "little", signed=True))

    def varint(v):
        out = []
        while True:
            b = v & 0x7F
            v >>= 7
            if v:
                out.append(b | 0x80)
            else:
                out.append(b)
                return out

    payload = bytes([0x0D, *fixed32(110702593), 0x15, *fixed32(-988791297),
                     0x18, *varint(180), 0xB8, 0x01, *varint(32)])  # field 23 tag: (23<<3)|0
    b64 = base64.b64encode(payload).decode()
    src_js = RADIO_JS.read_text(encoding="utf-8")
    src = f"""
        const mod = await import('data:text/javascript;base64,{base64.b64encode(src_js.encode()).decode()}');
        const bytes = Uint8Array.from(atob({json.dumps(b64)}), c => c.charCodeAt(0));
        process.stdout.write(JSON.stringify(mod.decodePosition(bytes)));
    """
    p = subprocess.run([NODE, "--input-type=module", "-e", src],
                       capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stderr[-500:]
    out = "\n".join(l for l in p.stdout.splitlines() if not l.startswith("[client]"))
    r = json.loads(out)
    assert r["precisionBits"] == 32 and r["alt"] == 180
    assert abs(r["lat"] - 11.0702593) < 1e-6


# ── server: observer /api/report storage ──────────────────────────────────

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
    return client.post("/api/report", json=obs, headers={"X-API-Key": "test-secret-key"})


def _stored_rows(app):
    import sqlite3
    con = sqlite3.connect(str(app.extensions["wardriving"]["db"].path))
    con.row_factory = sqlite3.Row
    rows = [dict(r) for r in con.execute("SELECT * FROM observations")]
    con.close()
    return rows


def test_recon_forward_stores_rf_fields(observer_app):
    r = _report(observer_app.test_client(), {
        "src": "obs", "observer_role": "recon", "app_id": "recon-1",
        "actor_node": 999, "listener_node": 111, "lat": 11.05, "lon": -98.8,
        "obs_lat": 11.051, "obs_lon": -98.8, "hops": 2, "relay_node": 555,
        "portnum": "TEXT_MESSAGE_APP", "pkt_id": 42, "ts": 1_000_000,
        "rssi": -63.5, "snr": 4.25, "channel": 2, "alt": 120.0, "precision_bits": 13,
        "contract_v": "0", "survey_contract": "0", "survey_paired": 0})
    assert r.get_json()["ok"] is True
    rows = _stored_rows(observer_app)
    assert len(rows) == 1
    row = rows[0]
    assert row["rssi"] == -63.5 and row["snr"] == 4.25 and row["alt"] == 120.0
    assert row["precision_bits"] == 13 and row["hops"] == 2
    assert row["relay_node"] == 555 and row["portnum"] == "TEXT_MESSAGE_APP"


def test_recon_guid_v2_resolves_via_registry(observer_app):
    from wardriving.guids import GuidRegistry
    guid = "ab12cd34ef56ab12cd34ef56ab12cd34"
    ext = observer_app.extensions["wardriving"]
    assert GuidRegistry(ext["db"]).register("cid1", guid, 10.1234567, -98.7654321)
    r = _report(observer_app.test_client(), {
        "src": "obs", "observer_role": "recon", "app_id": "recon-1",
        "actor_node": 999, "listener_node": 111,
        "obs_lat": 11.05, "obs_lon": -98.8, "portnum": "TEXT_MESSAGE_APP",
        "pkt_id": 43, "ts": 1_000_000, "rssi": -70.0, "snr": 3.0,
        "survey_guid": guid, "contract_v": "2", "survey_contract": "2", "survey_paired": 1})
    assert r.get_json() == {"ok": True, "status": 9} or r.get_json().get("ok") is True
    rows = _stored_rows(observer_app)
    assert len(rows) == 1
    assert abs(rows[0]["lat"] - 10.1234567) < 1e-6
    assert abs(rows[0]["lon"] + 98.7654321) < 1e-6
    assert rows[0]["survey_guid"] == guid and rows[0]["survey_contract"] == "2"
    assert rows[0]["survey_paired"] == 1 and rows[0]["rssi"] == -70.0


def test_recon_guid_v2_unknown_dropped_silently(observer_app):
    r = _report(observer_app.test_client(), {
        "src": "obs", "observer_role": "recon", "app_id": "recon-1",
        "actor_node": 999, "listener_node": 111,
        "obs_lat": 11.05, "obs_lon": -98.8, "portnum": "TEXT_MESSAGE_APP",
        "pkt_id": 44, "ts": 1_000_000,
        "survey_guid": "ffffffffffffffffffffffffffffffff"})
    assert r.get_json() == {"ok": True, "status": 0}
    assert _stored_rows(observer_app) == []


# ── parity: ear vs recon on the same POSITION_APP packet ──────────────────

def test_ear_vs_recon_position_app_parity(observer_app, tmp_path):
    from tests.test_ingest import CollectSink
    from wardriving.ingest import SerialIngest

    class FakeIface:
        class MyInfo:
            my_node_num = 0x0001
        myInfo = MyInfo()

    sink = CollectSink()
    ing = SerialIngest(sink, threading.Event(), "/dev/ttyUSB0")
    ing.iface = FakeIface()
    ing._handle({
        "from": 3384983370, "id": 77,
        "decoded": {"portnum": "POSITION_APP",
                    "position": {"latitudeI": 110702593, "longitudeI": -988791297,
                                 "altitude": 180, "precisionBits": 32}},
        "rxRssi": -42.0, "rxSnr": 5.75, "hopStart": 2, "hopLimit": 0, "channel": 1})
    assert len(sink.obs) == 1
    ear = sink.obs[0]

    # The same packet as a recon forward (client-decoded position fields).
    r = _report(observer_app.test_client(), {
        "src": "obs", "observer_role": "recon", "app_id": "recon-1",
        "actor_node": 3384983370, "listener_node": 0x0001,
        "lat": 11.0702593, "lon": -98.8791297, "alt": 180.0,
        "obs_lat": 11.05, "obs_lon": -98.8, "hops": 2,
        "portnum": "POSITION_APP", "pkt_id": 77, "ts": 1_000_000,
        "rssi": -42.0, "snr": 5.75, "channel": 1, "precision_bits": 32})
    assert r.get_json().get("ok") is True
    rows = _stored_rows(observer_app)
    assert len(rows) == 1
    rec = rows[0]
    # Field-by-field parity on everything the ear stores (channel is non-DB on
    # both paths — the ear carries it on the obs dict only).
    assert ear["channel"] == 1
    for field in ("rssi", "snr", "hops", "alt", "precision_bits", "portnum"):
        assert rec[field] == ear[field], (field, rec[field], ear[field])
    assert abs(rec["lat"] - ear["lat"]) < 1e-6 and abs(rec["lon"] - ear["lon"]) < 1e-6
    assert rec["actor_node"] == ear["actor_node"]
    assert rec["listener_node"] == ear["listener_node"]
    assert rec["src"] == "obs" and ear["src"] == "rf"  # provenance unchanged
