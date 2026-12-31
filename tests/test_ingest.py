# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Ingest driver tests: SimIngest emission + SerialIngest pubsub parsing."""
import threading

import pytest


class CollectSink:
    def __init__(self):
        self.obs = []
        self.nodes = []

    def on_observation(self, obs, record_only=False):
        self.obs.append(obs)

    def on_node(self, node):
        self.nodes.append(node)


def test_simingest_emits_observations():
    from wardriving.ingest import SimIngest
    sink = CollectSink()
    stop = threading.Event()
    ing = SimIngest(sink, stop, interval_s=0.005)
    ing.start()
    stop.wait(0.05)
    ing.stop_ingest()
    ing.join(timeout=2)
    assert len(sink.obs) >= 1
    o = sink.obs[0]
    assert o["src"] == "rf"
    assert "lat" in o and "lon" in o and "portnum" in o


def test_build_ingest_modes():
    from wardriving.ingest import SerialIngest, SimIngest, build_ingest
    stop = threading.Event()
    assert isinstance(build_ingest("sim", None, "/dev/null", stop), SimIngest)
    assert isinstance(build_ingest("serial", None, "/dev/ttyUSB0", stop), SerialIngest)


@pytest.fixture
def serial_ingest():
    from wardriving.ingest import SerialIngest
    sink = CollectSink()

    class FakeIface:
        class MyInfo:
            my_node_num = 0x0001
        myInfo = MyInfo()

        def __init__(self):
            self.sent = []   # (dest, channel, payload) tuples for DM/broadcast audit

        def _sendPacket(self, mp, dest, wantAck=False):
            self.sent.append((int(dest), int(mp.channel), bytes(mp.decoded.payload)))

    ing = SerialIngest(sink, threading.Event(), "/dev/ttyUSB0")
    ing.iface = FakeIface()
    return ing, sink


def test_serial_parses_position_packet(serial_ingest):
    ing, sink = serial_ingest
    # Fine-precision position (p=0, sub-metre) — a coarse lattice (2^18 ~2.9 km)
    # is refused by the precision gate (2026-10-14) and would fail this parse test.
    # hopStart=2 with hopLimit=0 = two relays CONSUMED (t_fe41818e): the column
    # holds consumed hops, never the budget alone.
    ing._handle({
        "from": 3384983370,
        "decoded": {"portnum": "POSITION_APP",
                    "position": {"latitudeI": 110702593, "longitudeI": -988791297, "altitude": 180}},
        "rxRssi": -42.0, "rxSnr": 5.75, "hopStart": 2, "hopLimit": 0,
    })
    assert len(sink.obs) == 1
    o = sink.obs[0]
    assert abs(o["lat"] - 11.0702593) < 1e-6
    assert abs(o["lon"] + 98.8791297) < 1e-6
    assert o["src"] == "rf"
    assert o["actor_node"] == 3384983370
    assert o["listener_node"] == 0x0001
    assert o["rssi"] == -42.0 and o["snr"] == 5.75 and o["hops"] == 2 and o["alt"] == 180
    assert o["portnum"] == "POSITION_APP"


def test_serial_ignores_non_position(serial_ingest):
    ing, sink = serial_ingest
    # A TEXT_MESSAGE_APP with NO position (and no parseable `0|lat|lon` body) is
    # ignored — nothing to place. Same for a position protobuf lacking coords.
    ing._handle({"from": 1, "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "hello there"}})
    ing._handle({"from": 1, "decoded": {"portnum": "POSITION_APP", "position": {"time": 1}}})
    ing._handle(None)
    ing._handle({})
    assert sink.obs == []


def test_serial_parses_human_readable_position_text(serial_ingest):
    """v104: a TEXT_MESSAGE_APP body matching `0|lat|lon` (the agreed
    human-readable per-dot contract) is parsed into an RF observation, so the
    server ear reading the readable message confirms the dot (→ green/RX)."""
    ing, sink = serial_ingest
    ing._handle({
        "from": 700000001,
        "decoded": {"portnum": "TEXT_MESSAGE_APP",
                    "text": "0|10.9651384|-98.7781893"},
        "rxRssi": -51.0, "rxSnr": 6.5, "hopStart": 1,
        "channel": 1,
    })
    assert len(sink.obs) == 1
    o = sink.obs[0]
    assert abs(o["lat"] - 10.9651384) < 1e-6
    assert abs(o["lon"] + 98.7781893) < 1e-6
    assert o["src"] == "rf"
    assert o["actor_node"] == 700000001
    assert o["portnum"] == "TEXT_MESSAGE_APP"
    assert o["channel"] == 1
    # A malformed/non-position text on the channel is still ignored.
    ing._handle({"from": 700000001, "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "0|not-a-lat|lon"}})
    assert len(sink.obs) == 1


# ── PRIMARY-LEAK gate (incident 🍳 568772415, 2026-10-19) ───────────────
def _survey_packet(frm=568772415, text="0|10.9792058|-98.7983407", ch=0):
    return {"from": frm,
            "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": text},
            "rxRssi": -60.0, "rxSnr": 4.0, "hopStart": 0,
            "channel": ch}


def test_primary_leak_survey_text_dropped(serial_ingest):
    """A survey `0|lat|lon` arriving on PRIMARY (ch=0) is LOCATION DATA on the
    public channel: it must NOT create a coverage observation NOR a node badge,
    and must not be tapped back."""
    ing, sink = serial_ingest
    ing._handle(_survey_packet(ch=0))
    assert sink.obs == [], f"survey text on PRIMARY must not paint anything: {sink.obs}"
    assert sink.nodes == [], f"survey text on PRIMARY must not update badges: {sink.nodes}"


def test_survey_on_secondary_still_records(serial_ingest):
    """REGRESSION: the same survey text on a valid secondary channel (ch>=1)
    still becomes a coverage observation exactly as before."""
    ing, sink = serial_ingest
    ing._handle(_survey_packet(ch=2))
    assert len(sink.obs) == 1
    o = sink.obs[0]
    assert abs(o["lat"] - 10.9792058) < 1e-6
    assert abs(o["lon"] + 98.7983407) < 1e-6
    assert o["actor_node"] == 568772415
    assert o["channel"] == 2


def test_primary_leak_notice_dm_sent_once_per_window(serial_ingest, monkeypatch):
    """The leaking node gets a provisioning DM on its PRIMARY (ch=0), rate
    limited per node — a misprovisioned radio polling every 20 s never spams."""
    from wardriving import ingest as ing_mod
    ing, sink = serial_ingest
    ing_mod._LEAK_NOTICED_AT.clear()
    ing._handle(_survey_packet(ch=0))
    dm = [s for s in ing.iface.sent if s[0] == 568772415]
    assert len(dm) == 1, f"first leak must DM the leaking node once: {dm}"
    dest, ch, payload = dm[0]
    assert ch == 0, "notice must ride PRIMARY (the channel the node can hear)"
    assert b"Wardriving" in payload and b"Configure" in payload
    # Second leak (immediately) — rate limited, no second DM.
    ing._handle(_survey_packet(ch=0))
    assert len([s for s in ing.iface.sent if s[0] == 568772415]) == 1
    # A different leaking node gets its own notice.
    ing._handle(_survey_packet(frm=999000111, ch=0))
    assert len([s for s in ing.iface.sent if s[0] == 999000111]) == 1
    # Window expiry: 0-hour window re-arms the notice for the same node.
    monkeypatch.setenv("WARD_LEAK_NOTICE_HOURS", "0")
    ing._handle(_survey_packet(ch=0))
    assert len([s for s in ing.iface.sent if s[0] == 568772415]) == 2
    ing_mod._LEAK_NOTICED_AT.clear()

