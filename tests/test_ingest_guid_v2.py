# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-only
"""v2 GUID mesh reports at the RF edge (board t_db1a19b3, Gregory 2026-11-28).

Wire property under test: the on-air body is `2|<guid>` — the server's coverage
path gets coordinates ONLY from its internet-side registry resolution. An
unregistered guid paints nothing. PRIMARY-leak guard covers v2 too.
"""
import threading

from tests.test_ingest import CollectSink, _survey_packet  # shared fixtures/helpers


class GuidSink(CollectSink):
    def __init__(self, registry=None):
        super().__init__()
        self.registry = registry


def _guid_ingest(tmp_path):
    from wardriving.ingest import SerialIngest
    from wardriving.guids import GuidRegistry

    class FakeIface:
        class MyInfo:
            my_node_num = 0x0001
        myInfo = MyInfo()

        def __init__(self):
            self.sent = []

        def _sendPacket(self, mp, dest, wantAck=False):
            self.sent.append((int(dest), int(mp.channel), bytes(mp.decoded.payload)))

    sink = CollectSink()
    ing = SerialIngest(sink, threading.Event(), "/dev/ttyUSB0")
    ing.iface = FakeIface()
    ing.guid_registry = GuidRegistry(__import__("wardriving.db", fromlist=["DB"]).DB(str(tmp_path / "g.db")))
    return ing, sink


def _v2_packet(guid, ch=1, frm=700000002):
    return {"from": frm,
            "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": f"2|{guid}"},
            "rxRssi": -55.0, "rxSnr": 6.0, "hopStart": 0, "channel": ch}


GUID = "ab12cd34ef56ab12cd34ef56ab12cd34"


def test_v2_guid_resolves_to_coverage(tmp_path):
    """G1: registered guid (internet path) + v2 packet on air -> coverage obs at
    the INTERNET-reported coords, contract_v='2', guid carried for recon."""
    ing, sink = _guid_ingest(tmp_path)
    assert ing.guid_registry.register("cid1", GUID, 10.1234567, -98.7654321)
    ing._handle(_v2_packet(GUID))
    assert len(sink.obs) == 1
    o = sink.obs[0]
    assert abs(o["lat"] - 10.1234567) < 1e-6 and abs(o["lon"] + 98.7654321) < 1e-6
    assert o["contract_v"] == "2" and o["survey_guid"] == GUID
    assert o["src"] == "rf"


def test_v2_unresolved_guid_paints_nothing(tmp_path):
    """G2: a guid the internet path never registered -> no obs, no node badge,
    no transmit (silent; a reaction would itself signal guid validity)."""
    ing, sink = _guid_ingest(tmp_path)
    ing._handle(_v2_packet("ffffffffffffffffffffffffffffffff", ch=2))
    assert sink.obs == []
    assert sink.nodes == []
    assert ing.iface.sent == []


def test_v2_primary_leak_dropped(tmp_path):
    """G3: `2|guid` on channel 0 is dropped with the provisioning DM — same
    guard as v0 (a v2 client on PRIMARY still means a missing channel config)."""
    from wardriving import ingest as ing_mod
    ing, sink = _guid_ingest(tmp_path)
    ing.guid_registry.register("cid1", GUID, 42.0, -78.0)  # resolvable: guard must run BEFORE resolve effects
    ing_mod._LEAK_NOTICED_AT.clear()
    ing._handle(_v2_packet(GUID, ch=0))
    assert sink.obs == []
    dm = [s for s in ing.iface.sent if s[0] == 700000002]
    assert len(dm) == 1 and b"Wardriving" in dm[0][2]


def test_v2_no_coord_on_air_g10(tmp_path):
    """G10 structural: nothing on the v2 path carries a decimal point — a
    coordinate is unrepresentable in an accepted body."""
    ing, sink = _guid_ingest(tmp_path)
    ing.guid_registry.register("cid1", GUID, 42.5, -78.5)
    body = _v2_packet(GUID)["decoded"]["text"]
    assert "." not in body
    # malformed v2 bodies with coordinate-shaped payloads are not v2 at all
    for bad in ("2|42.9", "2|42.9|-78.7"):
        sink.obs.clear()
        ing._handle({"from": 1, "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": bad}, "channel": 1})
        assert sink.obs == []


def test_v0_legacy_still_records(tmp_path):
    """G4 (ingest edge): v0 coordinates on air still parse — additive only."""
    ing, sink = _guid_ingest(tmp_path)
    ing._handle(_survey_packet(ch=2))
    assert len(sink.obs) == 1
    assert sink.obs[0]["contract_v"] == "0" and sink.obs[0]["survey_guid"] is None
