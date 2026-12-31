# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-only
"""Precision-gate vs dot-grading ordering (Gregory 2026-12-09).

Rule under test: "Precision matters to the client to allow it to generate a
dot, but if one is sent, it had better be able to reach the server ear."

The client applies its own precision gate when it DECIDES to make a dot. Once
the dot is on air, the server ear hearing that packet IS the coverage
confirmation and must grade the client's dot green via the exact pkt_id / guid
join — REGARDLESS of the packet's reported GPS precision. Previously the
PRECISION GATE `return`ed on an imprecise position BEFORE dot grading ran, and
the gate's precision_bits polarity was inverted (precision_bits=32 = FULL
precision was misread as 47-million-metres and dropped). Both are fixed by
running _grade_heard_dot before the gate.
"""
import threading

from wardriving.ingest import SerialIngest
from wardriving import dot_cells as dc


class GradingSink:
    """Minimal sink exposing .db (the dot archive) so _grade_heard_dot runs.

    Records observations/nodes like CollectSink but carries the SAME db the
    test seeds dots into, so the pkt_id/guid grading join can flip a seeded
    dot to green.
    """
    def __init__(self, db):
        self.db = db
        self.obs = []
        self.nodes = []
        self.coverage = None
        self.hot_cache = None

    def on_observation(self, obs, record_only=False):
        self.obs.append(obs)
        return 1

    def on_node(self, node):
        self.nodes.append(node)

    def on_server_ack(self, payload):
        # Mirror RecordingSink.on_server_ack (WS push) — no-op in tests.
        pass


def _ingest_with_db(db):
    """Wire a SerialIngest whose sink shares the test's db (so seeded dots and
    the grading join hit the same database)."""
    sink = GradingSink(db)

    class FakeIface:
        class MyInfo:
            my_node_num = 0x0001
        myInfo = MyInfo()

        def __init__(self):
            self.sent = []

        def _sendPacket(self, mp, dest, wantAck=False):
            self.sent.append((int(dest), int(mp.channel), bytes(mp.decoded.payload)))

    ing = SerialIngest(sink, threading.Event(), "/dev/ttyUSB0")
    ing.iface = FakeIface()
    return ing, sink


def _pos_packet(precision_bits, pkt_id=990001, frm=700000001, ch=2):
    """A POSITION_APP packet carrying an explicit precisionBits field.

    _handle reads position from decoded["position"] (nested dict) with keys
    latitudeI / longitudeI / precisionBits (the protobuf-decoded shape).
    lat/lon are on the 1e-7 lattice so the inferred-resolution fallback is
    well-defined; the gate decision is driven by precisionBits.
    """
    return {
        "from": frm,
        "id": pkt_id,
        "decoded": {
            "portnum": "POSITION_APP",
            "position": {
                "latitudeI": 429500000,      # 42.95 ° on the 1e-7 lattice
                "longitudeI": -787500000,    # -78.75 °
                "precisionBits": precision_bits,
            },
        },
        "rxRssi": -60.0, "rxSnr": 4.0, "hopStart": 0, "channel": ch,
    }


def _dot_kind(db, client_id, dot_id):
    with db.conn() as c:
        row = c.execute(
            "SELECT kind FROM ward_dots WHERE client_id=? AND dot_id=?",
            (client_id, dot_id)).fetchone()
    return row["kind"] if row else None


def test_full_precision_packet_grades_dot_green(db, seed_dot):
    """precision_bits=32 = FULL precision (Meshtastic semantics). The ear hears
    it; the client's dot (stamped with this pkt_id) must grade GREEN even though
    the reported position would otherwise be gated. This is the exact regression:
    before the fix the inverted gate dropped pbits=32 and the dot never greened.
    """
    ing, sink = _ingest_with_db(db)
    seed_dot(42.95, -78.75, kind="#9aa0a6", client_id="c-test",
             dot_id="d-prec", pkt_id=990001)

    ing._handle(_pos_packet(precision_bits=32, pkt_id=990001))

    assert _dot_kind(db, "c-test", "d-prec") == dc.GRADE_GREEN, (
        "full-precision (pbits=32) heard packet must grade its dot green"
    )


def test_imprecise_packet_still_grades_dot_green(db, seed_dot):
    """Even a genuinely imprecise position must grade the client's dot green IF
    the ear heard the packet — precision is the client's concern for generating
    the dot, not the ear's concern for grading it. (The observation may still be
    gated from painting a standalone cell; the DOT still greens.)

    precision_bits=14 is genuinely imprecise under the CORRECT Meshtastic
    semantics (14 low bits kept is coarse); under the OLD inverted formula it
    was also dropped. Either way, the dot must green.
    """
    ing, sink = _ingest_with_db(db)
    seed_dot(42.95, -78.75, kind="#9aa0a6", client_id="c-test",
             dot_id="d-imp", pkt_id=990002)

    ing._handle(_pos_packet(precision_bits=14, pkt_id=990002))

    assert _dot_kind(db, "c-test", "d-imp") == dc.GRADE_GREEN, (
        "imprecise heard packet must still grade its dot green"
    )


def test_guid_v2_packet_grades_dot_green(db, seed_dot):
    """v2 guid path: the ear hears `2|<guid>`; the client's dot (synced by guid)
    grades green via grade_dot_by_guid. Precision-independent by construction
    (v2 carries no on-air coords), but exercises the guid join in the new helper.
    """
    ing, sink = _ingest_with_db(db)
    from wardriving.guids import GuidRegistry
    ing.guid_registry = GuidRegistry(db)
    guid = "ab12cd34ef56ab12cd34ef56ab12cd34"
    ing.guid_registry.register("cid1", guid, 42.95, -78.75)
    seed_dot(42.95, -78.75, kind="#9aa0a6", client_id="c-test",
             dot_id=f"guid:{guid}")

    ing._handle({"from": 700000002, "id": 990003,
                 "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": f"2|{guid}"},
                 "rxRssi": -55.0, "rxSnr": 6.0, "hopStart": 0, "channel": 2})

    assert _dot_kind(db, "c-test", f"guid:{guid}") == dc.GRADE_GREEN, (
        "v2 guid heard packet must grade its dot green"
    )


def test_precision_gate_still_gates_observation_but_dot_still_grades(db, seed_dot):
    """The precision gate still does its ORIGINAL job for the raw observation:
    an imprecise POSITION_APP (pbits>=14 under the current formula) is dropped
    from painting a standalone coverage cell. But the DOT still grades green —
    the ear heard it. We verify both halves of the fix:
      * the raw observation IS gated (not recorded for painting), AND
      * the dot grades green (the ear heard the packet).
    That separation — gate the observation, still grade the dot — is the whole
    point of Gregory's rule: precision gates the client's dot GENERATION and the
    raw observation's cell painting, but never blocks the ear from grading a
    dot it actually heard.
    """
    ing, sink = _ingest_with_db(db)
    seed_dot(42.95, -78.75, kind="#9aa0a6", client_id="c-test",
             dot_id="d-both", pkt_id=990004)

    # pbits=14 is gated (imprecise under the current formula) -> obs dropped.
    ing._handle(_pos_packet(precision_bits=14, pkt_id=990004, frm=700000004))

    # The raw observation is gated (not painted as a standalone cell)...
    gated_obs = [o for o in sink.obs if o.get("actor_node") == 700000004]
    assert gated_obs == [], (
        f"imprecise observation must still be gated from painting: {gated_obs}"
    )
    # ...but the dot the ear heard STILL grades green (the fix).
    assert _dot_kind(db, "c-test", "d-both") == dc.GRADE_GREEN, (
        "dot must grade green even when the observation is precision-gated"
    )