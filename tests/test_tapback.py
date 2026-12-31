# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Server tapback emoji reactions: toggle, glyphs, packet shape, ingest gating."""
import threading
import time

import pytest

from wardriving import tapback
from wardriving.db import COV_BIDIR, COV_DROP, COV_RX
from wardriving.ingest import SerialIngest

CHECK = "\u2705"   # ✅ — first report that greens a cell
THUMBS = "\U0001F44D"  # 👍 — subsequent valid report


@pytest.fixture(autouse=True)
def _fast_tx(monkeypatch):
    """Outbound sends are queued; tests must not wait the real gaps."""
    monkeypatch.setenv("WARD_TX_GAP_MS", "0")
    monkeypatch.setenv("WARD_RESPONSE_DELAY_MS", "0")


def _settle(timeout=5.0):
    """Wait for the outbound tapback queue to drain (sends are async now)."""
    assert tapback.wait_idle(timeout), "tapback tx queue did not drain"


# ── fakes ─────────────────────────────────────────────────────────────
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
    def __init__(self, status=COV_RX, proven=False):
        self.obs = []
        self.status = status
        self.proven = proven
        self.server_acks = []

    def on_observation(self, obs, record_only=False):
        self.obs.append(obs)
        return self.status

    def on_server_ack(self, obs):
        self.server_acks.append(obs)

    def on_node(self, node):
        pass

    def cell_has_proven(self, lat, lon):
        return self.proven


def _ing(sink, iface):
    ing = SerialIngest(sink, threading.Event(), "/dev/ttyUSB0")
    ing.iface = iface
    return ing


def _pos_packet(pkt_id=0x1111, latlon="0|10.96|-98.77", channel=1):
    return {"from": 2000000002, "channel": channel, "id": pkt_id,
            "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": latlon}}


# ── toggle (server-side, no code change) ──────────────────────────────
def test_toggle_env_drives_enabled(monkeypatch):
    monkeypatch.delenv("WARD_TAPBACK", raising=False)
    assert tapback.enabled() is True                      # default ON
    for v in ("off", "0", "false", "no", "disabled", "OFF", "Off"):
        monkeypatch.setenv("WARD_TAPBACK", v)
        assert tapback.enabled() is False, v
    for v in ("on", "1", "true", "yes"):
        monkeypatch.setenv("WARD_TAPBACK", v)
        assert tapback.enabled() is True, v


# ── glyphs ────────────────────────────────────────────────────────────
def test_choose_emoji_first_check_else_thumbs():
    assert tapback.choose_emoji(True) == CHECK
    assert tapback.choose_emoji(False) == THUMBS
    assert CHECK != THUMBS


# ── reaction packet shape ─────────────────────────────────────────────
def test_reaction_packet_shape():
    from meshtastic.protobuf import portnums_pb2
    mp = tapback.build_reaction_packet(3, 0x11223344, 0xAABBCCDD, THUMBS, packet_id=0x00ABCDEF)
    d = mp.decoded
    assert d.emoji == 1                                   # reaction FLAG
    assert d.payload == THUMBS.encode("utf-8")             # glyph in the payload
    assert bytes(d.payload).decode("utf-8") == THUMBS
    assert d.reply_id == 0xAABBCCDD                       # references the reacted message
    assert d.portnum == portnums_pb2.PortNum.TEXT_MESSAGE_APP
    assert mp.channel == 3
    assert mp.id == 0x00ABCDEF
    # a generated id when none supplied
    assert tapback.build_reaction_packet(0, 1, 2, THUMBS).id != 0


def test_reaction_packet_omits_reply_id_when_absent():
    mp = tapback.build_reaction_packet(1, 1, None, THUMBS, packet_id=5)
    assert mp.decoded.reply_id == 0 and mp.decoded.emoji == 1


# ── wardriving-position filter ────────────────────────────────────────
def test_wardriving_position_signatures():
    # the `0|lat|lon` contract is unambiguously a wardriving report
    assert tapback.is_wardriving_position(
        portnum="TEXT_MESSAGE_APP", has_position=True, text_contract=True,
        arrived_channel=0, ward_channel_index=None)
    # no position -> never
    assert not tapback.is_wardriving_position(
        portnum="TEXT_MESSAGE_APP", has_position=False, text_contract=True,
        arrived_channel=1, ward_channel_index=1)
    # POSITION_APP only counts when it rode the Wardriving channel
    assert tapback.is_wardriving_position(
        portnum="POSITION_APP", has_position=True, text_contract=False,
        arrived_channel=1, ward_channel_index=1)
    assert not tapback.is_wardriving_position(
        portnum="POSITION_APP", has_position=True, text_contract=False,
        arrived_channel=0, ward_channel_index=1)


# ── maybe_react (toggle + iface) ──────────────────────────────────────
def test_maybe_react_disabled_sends_nothing(monkeypatch):
    monkeypatch.setenv("WARD_TAPBACK", "off")
    f = FakeIface()
    assert tapback.maybe_react(f, glyph=THUMBS, dest_num=10, reply_id=7, channel_index=1) is None
    assert f.sent == []


def test_maybe_react_sends_when_enabled(monkeypatch):
    monkeypatch.setenv("WARD_TAPBACK", "on")
    f = FakeIface()
    mp = tapback.maybe_react(f, glyph=THUMBS, dest_num=2000000002, reply_id=7, channel_index=1)
    assert mp is not None
    assert len(f.sent) == 1
    sent_mp, dest = f.sent[0]
    assert dest == tapback.BROADCAST_NUM
    assert sent_mp.decoded.emoji == 1
    assert bytes(sent_mp.decoded.payload).decode("utf-8") == THUMBS
    assert sent_mp.decoded.reply_id == 7


# ── ingest integration ────────────────────────────────────────────────
def test_ingest_tapbacks_first_check_then_thumbs(monkeypatch):
    monkeypatch.setenv("WARD_TAPBACK", "on")
    iface = FakeIface()
    sink = FakeSink(status=COV_RX, proven=False)   # cell not yet green
    ing = _ing(sink, iface)

    ing._handle(_pos_packet(0x1111))
    _settle()
    assert len(iface.sent) == 1
    mp0, dest0 = iface.sent[0]
    assert bytes(mp0.decoded.payload).decode("utf-8") == CHECK   # FIRST -> ✅
    assert dest0 == tapback.BROADCAST_NUM and mp0.decoded.reply_id == 0x1111

    sink.proven = True                              # cell now green
    ing._handle(_pos_packet(0x2222))
    _settle()
    assert len(iface.sent) == 2
    mp1, _ = iface.sent[1]
    assert bytes(mp1.decoded.payload).decode("utf-8") == THUMBS  # subsequent -> 👍
    assert mp1.decoded.reply_id == 0x2222


def test_ingest_no_tapback_when_disabled(monkeypatch):
    monkeypatch.setenv("WARD_TAPBACK", "off")
    iface = FakeIface()
    ing = _ing(FakeSink(status=COV_RX), iface)
    ing._handle(_pos_packet(0x3333))
    assert iface.sent == []


def test_ingest_no_tapback_when_not_green(monkeypatch):
    monkeypatch.setenv("WARD_TAPBACK", "on")
    iface = FakeIface()
    ing = _ing(FakeSink(status=COV_DROP), iface)   # map not updated -> no reaction
    ing._handle(_pos_packet(0x4444))
    assert iface.sent == []


def test_ingest_no_tapback_for_non_wardriving_text(monkeypatch):
    monkeypatch.setenv("WARD_TAPBACK", "on")
    iface = FakeIface()
    ing = _ing(FakeSink(status=COV_RX), iface)
    # a plain text message (not the 0|lat|lon contract) produces no obs -> no tapback
    ing._handle({"from": 5, "channel": 0, "id": 1,
                 "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "hello there"}})
    assert iface.sent == []


def test_ingest_tapback_replies_on_wardriving_channel(monkeypatch):
    monkeypatch.setenv("WARD_TAPBACK", "on")
    iface = FakeIface()
    ing = _ing(FakeSink(status=COV_BIDIR), iface)
    ing._handle(_pos_packet(0x5555))
    _settle()
    assert len(iface.sent) == 1
    mp, _ = iface.sent[0]
    assert mp.channel == 1   # the server's local Wardriving index


# ── server_ack WS event (green-forming affirmation) ──────────────────
def test_ingest_publishes_server_ack_on_green_forming(monkeypatch):
    """(G9) When a wardriving report greens/formsa the map (RX) the ingest ear
    ALSO publishes a WS server_ack carrying the ear's listener_node + the exact
    packet id, so the client can green the producing dot without cell guessing."""
    monkeypatch.setenv("WARD_TAPBACK", "on")
    iface = FakeIface()            # myInfo.my_node_num = 0x0001
    sink = FakeSink(status=COV_RX, proven=False)
    ing = _ing(sink, iface)
    ing._handle(_pos_packet(0xAABB))
    assert len(sink.server_acks) == 1
    a = sink.server_acks[0]
    assert a["actor_node"] == 2000000002
    assert a["listener_node"] == 0x0001      # the ear node itself (server involved)
    assert a["pkt_id"] == 0xAABB
    assert a["lat"] is not None and a["lon"] is not None


def test_ingest_no_server_ack_when_not_green(monkeypatch):
    """(G9-negative) A report that does NOT update the map (COV_DROP) must not
    fabricate a server-ack — no server involvement, no green signal."""
    monkeypatch.setenv("WARD_TAPBACK", "on")
    sink = FakeSink(status=COV_DROP)
    _ing(sink, FakeIface())._handle(_pos_packet(0x0CCC))
    assert sink.server_acks == []


def test_ingest_server_ack_fires_even_when_tapback_off(monkeypatch):
    """(G9, REVISED 2026-12-06 / 948edf2) server_ack is the DOT-PROMOTION
    mechanism (cyan->green), NOT just the emoji-reaction feature. The ear
    fielded this report (status=COV_RX => the map updated), so the client MUST
    get its confirmation even with tapback OFF. The old behavior buried
    server_ack inside the tapback gate, so a tapback-off server never promoted
    client dots — Gregory's Reo/Walden drive saw cyan dots that never greens.
    Tapback (the emoji) stays gated; the ack does not."""
    monkeypatch.setenv("WARD_TAPBACK", "off")
    sink = FakeSink(status=COV_RX)
    _ing(sink, FakeIface())._handle(_pos_packet(0x0DDD))
    assert len(sink.server_acks) == 1, (
        "server_ack must fire on an ear-confirmed report regardless of tapback")


# ── WARD_TAPBACK_ANY diagnostic (react to any text on the channel) ────
def test_any_text_mode_off_by_default(monkeypatch):
    monkeypatch.setenv("WARD_TAPBACK", "on")
    monkeypatch.delenv("WARD_TAPBACK_ANY", raising=False)
    iface = FakeIface()
    ing = _ing(FakeSink(status=COV_RX), iface)
    ing._handle({"from": 5, "channel": 1, "id": 0x4444,
                 "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "test"}})
    assert iface.sent == []


def test_any_text_mode_replies_with_text_and_reaction(monkeypatch):
    monkeypatch.setenv("WARD_TAPBACK", "on")
    monkeypatch.setenv("WARD_TAPBACK_ANY", "1")
    sink, iface = FakeSink(status=COV_RX), FakeIface()
    ing = _ing(sink, iface)
    ing._handle({"from": 2000000002, "channel": 1, "id": 0x3333,
                 "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "test"}})
    _settle()
    assert len(iface.sent) == 2                       # reaction + plain ack
    kinds = [(mp.decoded.emoji, bytes(mp.decoded.payload).decode("utf-8"),
              mp.decoded.reply_id) for mp, _ in iface.sent]
    assert (1, THUMBS, 0x3333) in kinds               # 👍 anchored to the message
    assert any(e == 0 and t.startswith("server ack: test") for e, t, _ in kinds)
    assert sink.obs == []                             # not a coverage report


def test_any_text_mode_ignores_other_channels(monkeypatch):
    monkeypatch.setenv("WARD_TAPBACK", "on")
    monkeypatch.setenv("WARD_TAPBACK_ANY", "1")
    iface = FakeIface()
    ing = _ing(FakeSink(status=COV_RX), iface)
    ing._handle({"from": 5, "channel": 0, "id": 0x6666,   # Primary, not Wardriving
                 "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "hi"}})
    assert iface.sent == []


# ── outbound queue: space sends for the mesh rate limiter ─────────────
def test_tx_gap_default_and_env(monkeypatch):
    monkeypatch.delenv("WARD_TX_GAP_MS", raising=False)
    assert tapback.tx_gap_s() == 3.0          # the real default, not the test 0
    monkeypatch.setenv("WARD_TX_GAP_MS", "500")
    assert tapback.tx_gap_s() == 0.5
    monkeypatch.setenv("WARD_TX_GAP_MS", "nonsense")
    assert tapback.tx_gap_s() == 3.0


def test_queue_spaces_sends_and_preserves_order(monkeypatch):
    monkeypatch.setenv("WARD_TX_GAP_MS", "120")
    stamps = []
    for i in range(3):
        tapback.submit_send(lambda i=i: stamps.append((i, time.monotonic())), desc=f"s{i}")
    assert tapback.wait_idle(5.0)
    assert [i for i, _ in stamps] == [0, 1, 2]                    # FIFO order
    gaps = [stamps[k + 1][1] - stamps[k][1] for k in range(len(stamps) - 1)]
    assert all(g >= 0.10 for g in gaps), f"sends were not spaced: {gaps}"


def test_ingest_queues_reaction_without_blocking(monkeypatch):
    """The ingest thread must return immediately; the worker does the sending."""
    monkeypatch.setenv("WARD_TAPBACK", "on")
    monkeypatch.setenv("WARD_TX_GAP_MS", "400")
    iface = FakeIface()
    ing = _ing(FakeSink(status=COV_RX), iface)
    t0 = time.monotonic()
    ing._handle(_pos_packet(0x7777))
    elapsed = time.monotonic() - t0
    assert elapsed < 0.2, f"ingest blocked for {elapsed:.3f}s"
    assert iface.sent == []                                       # deferred
    assert tapback.wait_idle(5.0)
    assert len(iface.sent) == 1


def test_external_send_holds_back_the_queue(monkeypatch):
    """MeshMonitor's recordSend(): an out-of-band send must space the queue too."""
    monkeypatch.setenv("WARD_TX_GAP_MS", "250")
    tapback.record_external_send()            # the radio just transmitted
    t0 = time.monotonic()
    tapback.submit_send(lambda: None, desc="after-external")
    assert tapback.wait_idle(5.0)
    assert time.monotonic() - t0 >= 0.15, "queue fired into the external send's airtime"


def test_response_delay_default_and_env(monkeypatch):
    monkeypatch.delenv("WARD_RESPONSE_DELAY_MS", raising=False)
    assert tapback.response_delay_s() == 2.2      # meshing-around's responseDelay
    monkeypatch.setenv("WARD_RESPONSE_DELAY_MS", "800")
    assert tapback.response_delay_s() == 0.8


def test_response_delay_holds_back_a_reply(monkeypatch):
    """A packet-triggered send must not fire into the packet's own rebroadcast."""
    monkeypatch.setenv("WARD_RESPONSE_DELAY_MS", "250")
    t0 = time.monotonic()
    tapback.submit_send(lambda: None, desc="reply", respond=True)
    assert tapback.wait_idle(5.0)
    elapsed = time.monotonic() - t0
    assert elapsed >= 0.15, f"reply fired after only {elapsed:.3f}s"
    assert elapsed < 1.0
