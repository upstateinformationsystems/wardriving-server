# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Transport flexibility: serial/tcp/ble ingest selection, TCP parsing,
auto-provisioning config, and provisioning slot safety."""

import threading
from typing import ClassVar

from wardriving import ingest as ing
from wardriving.ingest import (
    TRANSPORTS,
    BLEIngest,
    SerialIngest,
    TCPIngest,
    _provision_kwargs,
    build_ingest,
    parse_tcp_target,
)


class Sink:
    def on_observation(self, *a, **k): pass
    def on_node(self, *a, **k): pass


def _sink():
    return Sink()


def test_transports_enumerate():
    assert set(TRANSPORTS) == {"serial", "tcp", "ble"}


def test_parse_tcp_target_default_port():
    assert parse_tcp_target("192.168.1.50") == ("192.168.1.50", 4403)
    assert parse_tcp_target("mesh.local") == ("mesh.local", 4403)
    assert parse_tcp_target("") == ("localhost", 4403)


def test_parse_tcp_target_with_port():
    assert parse_tcp_target("192.168.1.50:1234") == ("192.168.1.50", 1234)
    assert parse_tcp_target("a.b:4403") == ("a.b", 4403)


def test_build_ingest_serial_default():
    ing0 = build_ingest("serial", _sink(), "/dev/ttyXX", threading.Event())
    assert isinstance(ing0, SerialIngest)


def test_build_ingest_tcp_mode():
    ing0 = build_ingest("tcp", _sink(), "10.0.0.5", threading.Event())
    assert isinstance(ing0, TCPIngest)
    assert ing0.host == "10.0.0.5"
    assert ing0.tcp_port == 4403


def test_build_ingest_tcp_target_with_port():
    ing0 = build_ingest("tcp", _sink(), "10.0.0.5:9000", threading.Event())
    assert isinstance(ing0, TCPIngest)
    assert ing0.host == "10.0.0.5"
    assert ing0.tcp_port == 9000


def test_build_ingest_serial_tcp_prefix():
    # 'serial' mode but a tcp: target still yields a TCP transport
    ing0 = build_ingest("serial", _sink(), "tcp://10.0.0.5", threading.Event())
    assert isinstance(ing0, TCPIngest)
    assert ing0.host == "10.0.0.5"


def test_build_ingest_ble_address():
    ing0 = build_ingest("ble", _sink(), "AA:BB:CC:DD:EE:FF", threading.Event())
    assert isinstance(ing0, BLEIngest)
    assert ing0.address == "AA:BB:CC:DD:EE:FF"


def test_build_ingest_ble_hint():
    ing0 = build_ingest("ble", _sink(), "|station", threading.Event())
    assert isinstance(ing0, BLEIngest)
    assert ing0.address is None
    assert ing0.hint == "station"


def test_build_ingest_sim_fallback():
    from wardriving.ingest import SimIngest
    ing0 = build_ingest("sim", _sink(), "", threading.Event())
    assert isinstance(ing0, SimIngest)


def test_provision_kwargs_defaults_off():
    kw = _provision_kwargs({})
    assert kw["auto_provision"] is False
    assert kw["ward_channel_name"] == "Wardriving"
    assert kw["ward_psk_hex"] == "c073baf3665ffabeba9c5765b912bbbe"
    assert kw["ward_precision"] == 32


def test_provision_kwargs_enabled_and_overrides():
    kw = _provision_kwargs({
        "WARD_AUTO_PROVISION": "1",
        "WARD_CHANNEL_NAME": "MeshWatch",
        "WARD_PRECISION": "10",
    })
    assert kw["auto_provision"] is True
    assert kw["ward_channel_name"] == "MeshWatch"
    assert kw["ward_precision"] == 10


def test_apply_provision_sets_attributes():
    ing0 = SerialIngest(_sink(), threading.Event(), port="/dev/ttyXXX")
    assert not hasattr(ing0, "ward_channel_name")
    out = ing._apply_provision(ing0, {"auto_provision": True, "ward_channel_name": "X"})
    assert out is ing0
    assert ing0.auto_provision is True
    assert ing0.ward_channel_name == "X"


def test_provision_skips_when_wardriving_present():
    """If the wardriving channel already exists, provisioning makes no change
    and does not writeChannel (no clobber, no duplicate)."""
    from meshtastic.protobuf import channel_pb2
    ing0 = SerialIngest(_sink(), threading.Event(), port="/dev/ttyXXX")
    ing0.auto_provision = True

    ch = channel_pb2.Channel(index=1, role=channel_pb2.Channel.Role.SECONDARY)
    ch.settings.name = "Wardriving"
    class FakeNode:
        channels: ClassVar[list] = [None, ch]  # slot1 = wardriving
        wrote: ClassVar[list] = []
        def writeChannel(self, idx): self.wrote.append(idx)
    ing0._provision_wardriving(FakeNode())
    assert FakeNode.wrote == []          # nothing written


def test_provision_picks_lowest_free_secondary():
    from meshtastic.protobuf import channel_pb2
    ing0 = SerialIngest(_sink(), threading.Event(), port="/dev/ttyXXX")
    ing0.auto_provision = True

    # slot0=primary, slot1=used secondary, slot2=free, slot3=used
    def mk(idx, role, name):
        c = channel_pb2.Channel(index=idx, role=role)
        if name: c.settings.name = name
        return c
    class FakeNode:
        channels: ClassVar[list] = [
            mk(0, channel_pb2.Channel.Role.PRIMARY, "Primary"),
            mk(1, channel_pb2.Channel.Role.SECONDARY, "Other"),
            mk(2, channel_pb2.Channel.Role.DISABLED, ""),
            None,                            # slot3 absent (also free, but 2 is lowest)
        ]
        wrote: ClassVar[list] = []
        def writeChannel(self, idx): self.wrote.append(idx)
    ing0._provision_wardriving(FakeNode())
    assert FakeNode.wrote == [2]           # lowest free secondary
    # and we did not touch primary slot 0
    assert all(idx != 0 for idx in FakeNode.wrote)


def test_provision_never_overwrites_primary():
    from meshtastic.protobuf import channel_pb2
    ing0 = SerialIngest(_sink(), threading.Event(), port="/dev/ttyXXX")
    # all 7 secondary slots full → nothing written
    class FakeNode:
        channels = [None] + [channel_pb2.Channel(role=channel_pb2.Channel.Role.SECONDARY) for _ in range(7)]
        def writeChannel(self, idx): raise AssertionError("should not write when full")
    ing0._provision_wardriving(FakeNode())  # no exception = correctly skipped


def test_provision_no_channels_uses_disabled():
    """When the node exposes no channel list, fall back to getDisabledChannel."""
    from meshtastic.protobuf import channel_pb2
    ing0 = SerialIngest(_sink(), threading.Event(), port="/dev/ttyXXX")
    class FakeNode:
        channels = None
        written: ClassVar[list] = []
        def getDisabledChannel(self):
            c = channel_pb2.Channel(index=3)
            return c
        def writeChannel(self, idx): self.written.append(idx)
    ing0._provision_wardriving(FakeNode())
    assert FakeNode.written == [3]
