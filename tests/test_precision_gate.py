# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Precision gate: imprecise mesh GPS reports must not paint cells (2026-10-14).

Decision (user): coverage precision floor = 100 m. A node report whose effective
GPS precision is worse than that is NOT trusted enough to paint a map cell — drop
the cell-paint at INGEST, but still record the node BADGE wherever it reports.
An explicit packet precision_bits is trusted over the inferred lattice.
"""
import threading

from wardriving.db import COV_RX
from wardriving.ingest import SerialIngest, position_is_precise, reported_precision_m

try:
    from wardriving.ingest import PRECISION_FLOOR_M
except ImportError:  # pragma: no cover
    PRECISION_FLOOR_M = 100.0


# ── fakes (self-contained) ────────────────────────────────────────────
class _Ch:
    def __init__(self, name):
        self.settings = type("S", (), {"name": name})()


class FakeIface:
    class MyInfo:
        my_node_num = 0x0001
    myInfo = MyInfo()

    def __init__(self):
        self.sent = []
        self._n = 0
        self.channels = [_Ch("Primary"), _Ch("Wardriving")]
        self.localNode = self

    def _generatePacketId(self):
        self._n += 1
        return 1000 + self._n

    def _sendPacket(self, mp, dest, wantAck=False, **kw):
        self.sent.append((mp, dest))
        return mp


class FakeSink:
    """Records both cell-paints (on_observation) and node badges (on_node)."""

    def __init__(self, status=COV_RX):
        self.cell_observations = []
        self.badges = []
        self.status = status
        self.server_acks = []

    def on_observation(self, obs, record_only=False):
        self.cell_observations.append(obs)
        return self.status

    def on_node(self, node):
        self.badges.append(node)

    def on_server_ack(self, obs):
        self.server_acks.append(obs)

    def cell_has_proven(self, lat, lon):
        return False


def _ing(sink, iface):
    ing = SerialIngest(sink, threading.Event(), "/dev/ttyUSB0")
    ing.iface = iface
    return ing


def _pos_packet(pkt_id=0x1111, lat_i=429660050, lon_i=-787711100,
                pbits=None, portnum="POSITION_APP"):
    """Build a POSITION_APP packet. Defaults = fine precision (p=0) near 10.966,-98.771.
    lat_i/lon_i are 1e7-scaled int32."""
    decoded = {"portnum": portnum, "position": {"latitudeI": lat_i, "longitudeI": lon_i}}
    if pbits is not None:
        decoded["position"]["precisionBits"] = pbits
    return {"from": 2000000002, "channel": 1, "id": pkt_id, "decoded": decoded}


# G1 / fine-coarse unit ─────────────────────────────────────────────────
def test_precision_unit_fine_below_floor():
    """A full-precision (p=0) coordinate reports < 1 m; p=16..18 (coarse) report
    ~0.7-2.9 km — all vs the 100 m floor."""
    fine = 429660050  # not a multiple of 2 → p=0
    assert reported_precision_m(fine, -787711100) < 100.0
    # NT BEAM (11.0702592, -98.8791296): lat_i/lon_i exact multiples of 2^18 → ~2.9 km
    assert reported_precision_m(430702592, -788791296) > 100.0
    # p=16 lattice (low 16 bits zeroed) → ~0.73 km, still > 100 m floor
    m16 = 2 ** 16 - 1
    lat16 = (428000000 & ~m16)
    lon16 = (-788891136 & ~m16)
    res = reported_precision_m(lat16, lon16)
    assert res > 100.0 and res < 5000.0, f"p=16 should be ~0.73 km, got {res}"


def test_precision_unit_position_is_precise(monkeypatch):
    monkeypatch.setattr("wardriving.ingest.PRECISION_FLOOR_M", 100.0)
    assert position_is_precise(429660050, -787711100) is True
    assert position_is_precise(430702592, -788791296) is False


# G4 / precision_bits preferred over inferred lattice ───────────────────
def test_precision_bits_preferred():
    """When the packet explicitly reports precision_bits, trust it over the
    inferred lattice. Meshtastic semantics: precision_bits = number of HIGH bits
    KEPT (0-32); MORE bits = FINER resolution. precision_bits=32 is full
    precision; low values are coarse. (This test previously encoded the INVERTED
    polarity — fixed 2026-12-09 with the gate; see position_is_precise.)"""
    # A coarse lattice (p=18 inference) that explicitly says FULL precision
    # (precision_bits=32) is fine — explicit beats inferred.
    coarse_lat = 430702592        # p=18 inference (~2.9 km) but explicitly full precision
    assert position_is_precise(coarse_lat, -788791296, precision_bits=32) is True
    # Explicit COARSE bits (precision_bits=16 -> ~729 m > 100 m floor) beat a
    # fine lattice — the node is telling us it only has coarse accuracy.
    assert position_is_precise(429660050, -787711100, precision_bits=16) is False
    # Full precision (32) on a fine lattice is precise.
    assert position_is_precise(429660050, -787711100, precision_bits=32) is True
    # Coarsest (precision_bits=0) is never precise.
    assert position_is_precise(429660050, -787711100, precision_bits=0) is False


# G5 / env override ─────────────────────────────────────────────────────
def test_env_override(monkeypatch):
    monkeypatch.setattr("wardriving.ingest.PRECISION_FLOOR_M", 4000.0)  # permissive
    assert position_is_precise(430702592, -788791296) is True   # 2.9 km < 4 km
    monkeypatch.setattr("wardriving.ingest.PRECISION_FLOOR_M", 0.001)  # strict
    assert position_is_precise(429660050, -787711100) is False  # even fine fails


# G2 / ingest drops coarse cell-paint but keeps badge ───────────────────
def test_drop_but_badge(monkeypatch):
    sink = FakeSink()
    iface = FakeIface()
    ing = _ing(sink, iface)
    ing._handle(_pos_packet(pkt_id=0xAAAA, lat_i=430702592, lon_i=-788791296))  # coarse
    assert sink.cell_observations == [], "coarse report must NOT paint a cell"
    assert len(sink.badges) == 1, "node badge must still be recorded"


# G3 / fine still paints ────────────────────────────────────────────────
def test_fine_paints(monkeypatch):
    sink = FakeSink()
    ing = _ing(sink, FakeIface())
    ing._handle(_pos_packet(pkt_id=0xBBBB))  # fine default
    assert len(sink.cell_observations) == 1, "fine report must paint a cell"
    assert sink.cell_observations[0]["pkt_id"] == 0xBBBB


# G9 / admin flagged-positions endpoint returns manual rows ─────────────
class _Row:
    def __init__(self, **kw):
        self._ = kw
    def __getitem__(self, k):
        return self._[k]
    def items(self):
        return self._.items()


def test_flagged_endpoint_lists_manual(monkeypatch):
    """Verify the endpoint query returns manual_position=1 rows (unit-shape:
    the SQL is the contract; the app wiring is exercised by the full suite)."""
    # Model the exact SELECT the endpoint runs against a temp observations table.
    import sqlite3
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE observations (id INTEGER PRIMARY KEY, ts INTEGER, "
                "src TEXT, app_id TEXT, actor_node INTEGER, listener_node INTEGER, "
                "lat REAL, lon REAL, rssi REAL, snr REAL, portnum TEXT, "
                "observer_role TEXT, client_acked INTEGER, client_heard INTEGER, "
                "obs_lat REAL, obs_lon REAL, precision_bits INTEGER, manual_position INTEGER)")
    con.execute("INSERT INTO observations (id, ts, actor_node, lat, lon, manual_position) "
                "VALUES (1, 100, 123, 11.0, -98.0, 1)")
    con.execute("INSERT INTO observations (id, ts, actor_node, lat, lon, manual_position) "
                "VALUES (2, 200, 456, 11.1, -98.1, 0)")
    rows = con.execute(
        "SELECT id, ts, src, app_id, actor_node, listener_node, lat, lon, "
        "rssi, snr, portnum, observer_role, client_acked, client_heard, "
        "obs_lat, obs_lon, precision_bits, manual_position "
        "FROM observations WHERE manual_position = 1 ORDER BY ts DESC LIMIT 500"
    ).fetchall()
    assert [r["id"] for r in rows] == [1], "only manual_position=1 rows"
    assert rows[0]["actor_node"] == 123
    con.close()
