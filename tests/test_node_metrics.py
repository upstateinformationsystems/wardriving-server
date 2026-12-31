# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Server-side smart-ping / Tapback-throttle plumbing:

  * ``metrics.parse_device_metrics`` — normalized DeviceMetrics from a decoded
    telemetry packet (camelCase or snake_case).
  * ``metrics.UtilizationGate`` — pause>=25 / resume<=18 hysteresis, fail-open on
    unknown/stale.
  * DB ``node_metrics`` storage round-trip.
  * Ingest ``TELEMETRY_APP`` handling: stores per node; feeds the gate only for the
    EAR's own node.
  * Tapback throttle: RF sends suppressed while congested, flow when clear.

All simulated — no radio, no RF.
"""
import threading

from wardriving import metrics, tapback
from wardriving.db import DB
from wardriving.ingest import SerialIngest


# ── parse ─────────────────────────────────────────────────────────────
def test_parse_device_metrics_camelcase():
    m = metrics.parse_device_metrics(
        {"telemetry": {"deviceMetrics": {"channelUtilization": 12.5, "airUtilTx": 3.1,
                                         "batteryLevel": 88, "voltage": 4.02}}})
    assert m == {"channel_util": 12.5, "air_util_tx": 3.1, "battery_level": 88, "voltage": 4.02}


def test_parse_device_metrics_snake_case():
    m = metrics.parse_device_metrics(
        {"telemetry": {"device_metrics": {"channel_utilization": 30.0}}})
    assert m == {"channel_util": 30.0}


def test_parse_device_metrics_none_when_absent():
    assert metrics.parse_device_metrics({}) is None
    assert metrics.parse_device_metrics({"telemetry": {}}) is None
    assert metrics.parse_device_metrics({"telemetry": {"deviceMetrics": {}}}) is None


# ── hysteresis gate ───────────────────────────────────────────────────
def test_gate_pauses_at_threshold_then_resumes_below():
    g = metrics.UtilizationGate(pause=25, resume=18)
    assert g.update(10.0) is False          # clear
    assert g.update(25.0) is True           # at threshold -> pause (inclusive)
    assert g.update(24.0) is True           # inside band -> still paused
    assert g.update(17.9) is False          # <= resume -> resume


def test_gate_hysteresis_no_flap_around_line():
    g = metrics.UtilizationGate(pause=25, resume=18)
    states = [g.update(v) for v in (26, 24, 26, 24, 26)]
    assert states == [True, True, True, True, True]   # one transition, no flapping


def test_gate_fails_open_when_unknown_or_stale():
    g = metrics.UtilizationGate(pause=25, resume=18, stale_after=300)
    assert g.blocks(now=1000.0) is False               # never seen -> fail open
    g.update(40.0, now=1000.0)                          # paused
    assert g.blocks(now=1001.0) is True
    assert g.blocks(now=2000.0) is False                # stale -> fail open
    g.update(None, now=1001.0)                          # a None reading changes nothing
    assert g.paused is True and g.blocks(now=1001.0) is True
    g2 = metrics.UtilizationGate(pause=25, resume=18)
    g2.update(None)                                     # None on a fresh gate
    assert g2.paused is False and g2.blocks() is False


def test_resume_threshold_clamps_when_inverted(monkeypatch):
    monkeypatch.setenv("WARD_CHUTIL_PAUSE", "25")
    monkeypatch.setenv("WARD_CHUTIL_RESUME", "40")   # inverted
    assert metrics.resume_threshold() <= metrics.pause_threshold()


# ── db storage ────────────────────────────────────────────────────────
def test_db_node_metrics_roundtrip(tmp_path):
    db = DB(str(tmp_path / "m.db"))
    db.add_node_metrics(0xA29A, {"channel_util": 21.0, "air_util_tx": 4.4, "battery_level": 77}, ts=1000)
    db.add_node_metrics(0xA29A, {"channel_util": 33.0}, ts=2000)
    db.add_node_metrics(0xBEEF, {"channel_util": 5.0}, ts=1500)
    latest = db.latest_node_metrics(0xA29A)
    assert latest["channel_util"] == 33.0 and latest["ts"] == 2000
    allm = db.latest_metrics_all()
    assert allm[0xA29A]["channel_util"] == 33.0 and allm[0xBEEF]["channel_util"] == 5.0
    db.close()


# ── ingest integration ────────────────────────────────────────────────
class _FakeIface:
    class MyInfo:
        my_node_num = 0x0001
    myInfo = MyInfo()

    def __init__(self):
        self.localNode = self


class _Sink:
    def __init__(self, db):
        self.db = db
        self.metrics_seen = []

    def on_node_metrics(self, node_num, m, source="rf"):
        self.metrics_seen.append((node_num, m, source))
        self.db.add_node_metrics(node_num, m, source=source)

    def on_observation(self, obs, record_only=False):
        return 1

    def on_node(self, node):
        pass


def _ing(sink, iface):
    ing = SerialIngest(sink, threading.Event(), "/dev/ttyUSB0")
    ing.iface = iface
    return ing


def _telemetry_packet(frm, ch_util=42.0, air=9.0):
    return {"from": frm, "decoded": {"portnum": "TELEMETRY_APP",
            "telemetry": {"deviceMetrics": {"channelUtilization": ch_util,
                                            "airUtilTx": air, "batteryLevel": 88}}}}


def test_ingest_telemetry_stores_and_feeds_gate_for_self(tmp_path, monkeypatch):
    monkeypatch.setenv("WARD_CHUTIL_PAUSE", "25")
    monkeypatch.setenv("WARD_CHUTIL_RESUME", "18")
    metrics.reset_gate_for_tests()
    db = DB(str(tmp_path / "i.db"))
    sink = _Sink(db)
    ing = _ing(sink, _FakeIface())
    ing._handle(_telemetry_packet(0x0001))          # SELF node
    assert sink.metrics_seen[0][0] == 0x0001
    assert db.latest_node_metrics(0x0001)["channel_util"] == 42.0
    assert metrics.gate().paused is True             # 42 >= 25 -> gate fed, paused
    db.close()


def test_ingest_telemetry_foreign_node_does_not_feed_gate(tmp_path, monkeypatch):
    monkeypatch.setenv("WARD_CHUTIL_PAUSE", "25")
    metrics.reset_gate_for_tests()
    db = DB(str(tmp_path / "i2.db"))
    sink = _Sink(db)
    ing = _ing(sink, _FakeIface())
    ing._handle(_telemetry_packet(0x9999, ch_util=90.0))   # a NEIGHBOUR, not us
    assert db.latest_node_metrics(0x9999)["channel_util"] == 90.0
    assert metrics.gate().paused is False             # neighbour load != our chUtil
    db.close()


# ── tapback throttle ──────────────────────────────────────────────────
def test_tapback_throttle_suppresses_then_allows(monkeypatch):
    monkeypatch.setenv("WARD_CHUTIL_PAUSE", "25")
    monkeypatch.setenv("WARD_CHUTIL_RESUME", "18")
    monkeypatch.setenv("WARD_TX_GAP_MS", "0")
    monkeypatch.setenv("WARD_RESPONSE_DELAY_MS", "0")
    metrics.reset_gate_for_tests()
    tapback.reset_held()
    sent = []

    metrics.note_utilization(40.0)                    # congested
    tapback.submit_send(lambda: sent.append("a"), "congested")
    assert sent == [] and tapback.held_count() == 1

    metrics.note_utilization(10.0)                    # clear
    tapback.submit_send(lambda: sent.append("b"), "clear")
    assert tapback.wait_idle(3.0)
    assert sent == ["b"] and tapback.held_count() == 1


def test_tapback_throttle_fails_open_when_metric_unknown(monkeypatch):
    monkeypatch.setenv("WARD_TX_GAP_MS", "0")
    monkeypatch.setenv("WARD_RESPONSE_DELAY_MS", "0")
    metrics.reset_gate_for_tests()
    tapback.reset_held()
    sent = []
    tapback.submit_send(lambda: sent.append("x"), "unknown")
    assert tapback.wait_idle(3.0)
    assert sent == ["x"] and tapback.held_count() == 0


def test_grid_replay_exposes_last_proven_ts(tmp_path):
    """Regression: the replay path (alternate grid sizes, e.g. ?size=100 — which
    the client actually polls) must expose last_proven_ts for green cells. It was
    omitted, so the smart-ping client saw greenTs=0 for every cell -> all cells
    looked aging -> it never skipped.

    DOT-ONLY (2026-12-07): green comes from a GREEN (server-confirmed) dot, so
    the seed places a green dot; the replay path must still expose
    last_proven_ts on the resulting green cell."""
    from wardriving import coverage
    from wardriving.dots import DotArchive
    db = DB(str(tmp_path / "grid.db"))
    ts = 1_790_000_000_000
    DotArchive(db).upsert("c-proven", [
        {"dot_id": "g1", "kind": "#1e7e34", "ts": ts, "lat": 42.9, "lon": -78.8},
        {"dot_id": "g2", "kind": "#1e7e34", "ts": ts - 1000, "lat": 42.9, "lon": -78.8},
        {"dot_id": "g3", "kind": "#1e7e34", "ts": ts - 2000, "lat": 42.9, "lon": -78.8},
    ])
    cells = coverage.CoverageEngine(db).grid_replay(cell_size=100)
    assert cells, "expected replay cells"
    assert all("last_proven_ts" in c for c in cells)
    green = [c for c in cells if c["status"] in (1, 5)]
    assert green, "expected at least one green cell"
    assert all(c["last_proven_ts"] is not None for c in green)
