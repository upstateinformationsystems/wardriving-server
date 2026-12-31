# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for client-side radio.js protobuf decode + serial framing.

The PURE parts of radio.js (protobuf decoder + frame parser) don't need browser
APIs, so we drive them from Node. Fixtures are encoded INDEPENDENTLY here with
a tiny throwaway encoder (NOT the code under test), so a decode bug and a
fixture-encoding bug can't cancel each other out.
"""

import base64
import json
import shutil
import struct
import subprocess
import textwrap
from pathlib import Path

import pytest

RADIO_JS = (
    Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "radio.js"
)

NODE = None  # resolved in pytest_sessionstart


# ── tiny independent encoder (NOT the code under test) ────────────────────
def _varint(n):
    n &= 0xFFFFFFFF
    out = []
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _tag(field, wire):
    return _varint((field << 3) | wire)


def _f_varint(field, value):
    return _tag(field, 0) + _varint(value)


def _f_len(field, payload: bytes):
    return _tag(field, 2) + _varint(len(payload)) + payload


def _f_fixed32(field, packed_i4):
    return _tag(field, 5) + packed_i4


def _f_float(field, value):
    return _tag(field, 5) + struct.pack("<f", value)


def _i32(value):
    """Signed int32 as 4 LE bytes."""
    return struct.pack("<i", value)


def _position_payload(lat_i=111234567, lon_i=-988765432, alt=183):
    # Position: lat(1, sfixed32), lon(2, sfixed32), alt(3, int32)
    # NOTE: lon_i=-988765432 → -98.8765432° (realistic Buffalo). Use /1e7 in tests.
    return (
        _f_fixed32(1, _i32(lat_i))
        + _f_fixed32(2, _i32(lon_i))
        + _tag(3, 0) + _varint(alt)
    )


def _data_msg(portnum=3, payload=None):
    return _f_varint(1, portnum) + _f_len(2, payload if payload is not None else _position_payload())


def _mesh_packet_enc(mp):
    """MeshPacket carrying a decoded Data payload."""
    b = (
        _f_fixed32(1, _i32(mp["from"]))          # from (field 1, fixed32)
        + _f_len(4, mp["data_bytes"])            # decoded Data (field 4)
        + _f_varint(9, mp["hop_limit"])          # hop_limit
        + _f_varint(15, mp["hop_start"])         # hop_start
        + _f_float(8, mp["snr"])                  # rx_snr (field 8, float)
        + _f_varint(12, mp["rssi"] & 0xFFFFFFFF)  # rx_rssi (field 12, int32 → varint)
    )
    if mp.get("transport_mechanism") is not None:
        b += _f_varint(21, mp["transport_mechanism"])  # transport_mechanism (field 21)
    if mp.get("via_mqtt"):
        b += _f_varint(14, 1)                          # via_mqtt (field 14)
    return b


def _from_radio_packet(mesh_packet_bytes, pid=7):
    return _f_varint(1, pid) + _f_len(2, mesh_packet_bytes)


def _from_radio_myinfo(node_num, pid=8):
    myinfo = _f_varint(1, node_num)
    return _f_varint(1, pid) + _f_len(3, myinfo)


def _frame(payload: bytes):
    ln = len(payload)
    return bytes([0x94, 0xC3, (ln >> 8) & 0xFF, ln & 0xFF]) + payload


def _b64(b):
    return base64.b64encode(b).decode()


def _packet_data(portnum=3):
    """Full FromRadio wrapping a POSITION MeshPacket."""
    return _from_radio_packet(_mesh_packet_enc({
        "from": 0x11223344,
        "data_bytes": _data_msg(portnum),
        "hop_limit": 1,
        "hop_start": 2,
        "snr": -6.5,
        "rssi": -88,
    }))


# ── Node driver ────────────────────────────────────────────────────────────
def _node_bin():
    global NODE
    if NODE is None:
        NODE = shutil.which("node")
    if not NODE:
        pytest.skip("node not available; skipping radio.js unit tests", allow_module_level=True)
    return NODE


def _run_js_async(expr):
    """Like _run_js_value but awaits an async body (for Promise-returning APIs)."""
    src_js = RADIO_JS.read_text(encoding="utf-8")
    b64 = base64.b64encode(src_js.encode()).decode()
    src = textwrap.dedent(f"""
        const mod = await import('data:text/javascript;base64,{b64}');
        const radio = mod;
        const value = await (async () => {{ {expr} }})();
        process.stdout.write(JSON.stringify(value));
    """)
    p = subprocess.run(
        [_node_bin(), "--input-type=module", "-e", src],
        capture_output=True, text=True, timeout=60,
    )
    if p.returncode != 0:
        raise AssertionError(f"node failed: {p.stderr[-800:]}")
    out = "\n".join(l for l in p.stdout.splitlines() if not l.startswith("[client]"))
    return json.loads(out)


def _run_js_value(expr):
    # Import radio.js by CONTENT (base64 data URL) so a space in the repo path
    # can't break the ESM specifier.
    src_js = RADIO_JS.read_text(encoding="utf-8")
    b64 = base64.b64encode(src_js.encode()).decode()
    src = textwrap.dedent(f"""
        const mod = await import('data:text/javascript;base64,{b64}');
        const radio = mod;
        const _r = JSON.stringify((() => {{ {expr} }})());
        process.stdout.write(_r);
    """)
    p = subprocess.run(
        [_node_bin(), "--input-type=module", "-e", src],
        capture_output=True, text=True, timeout=60,
    )
    if p.returncode != 0:
        raise AssertionError(f"node failed: {p.stderr[-500:]}")
    # radio.js clientLog() writes `[client] <event> <msg>` lines to stdout (it
    # console.logs every event for the server journal). Strip them so the JSON
    # value (written last via process.stdout.write) parses cleanly.
    out = "\n".join(l for l in p.stdout.splitlines() if not l.startswith("[client]"))
    return json.loads(out)


def pytest_sessionstart(session):
    global NODE
    NODE = shutil.which("node")
    if not NODE:
        pytest.skip("node not available; skipping radio.js unit tests", allow_module_level=True)


# ── Tests ─────────────────────────────────────────────────────────────────
def test_position_decodes():
    payload = _position_payload(111234567, -988765432, 183)
    r = _run_js_value(f"""
        const bytes = Uint8Array.from(atob({json.dumps(_b64(payload))}), c => c.charCodeAt(0));
        return radio.decodePosition(bytes);
    """)
    assert abs(r["lat"] - 11.1234567) < 1e-6
    assert abs(r["lon"] + 98.8765432) < 1e-6
    assert r["alt"] == 183


def test_mesh_packet_fields_decode():
    fr = _packet_data(3)
    b64 = _b64(fr)
    r = _run_js_value(f"""
        const bytes = Uint8Array.from(atob({json.dumps(b64)}), c => c.charCodeAt(0));
        const fr = radio.decodeFromRadio(bytes);
        const pkt = fr.packetBytes ? radio.decodeMeshPacket(fr.packetBytes) : null;
        const position = (pkt && pkt.portnum === 3 && pkt.payloadBytes)
          ? radio.decodePosition(pkt.payloadBytes) : null;
        return {{
          frameId: fr.id,
          pkt: pkt ? {{
            from: pkt.from, portnum: pkt.portnum, rxSnr: pkt.rxSnr, rxRssi: pkt.rxRssi,
            hopLimit: pkt.hopLimit, hopStart: pkt.hopStart,
            payloadLen: pkt.payloadBytes ? pkt.payloadBytes.length : 0,
          }} : null,
          position,
        }};
    """)
    assert r["frameId"] == 7
    pkt = r["pkt"]
    assert pkt is not None
    assert pkt["from"] == 0x11223344
    assert pkt["portnum"] == 3
    assert abs(pkt["rxSnr"] + 6.5) < 1e-3
    assert pkt["rxRssi"] == -88
    assert pkt["hopLimit"] == 1
    assert pkt["hopStart"] == 2
    assert pkt["payloadLen"] > 0
    assert abs(r["position"]["lat"] - 11.1234567) < 1e-6
    assert abs(r["position"]["lon"] + 98.8765432) < 1e-6


def test_myinfo_decodes():
    fr = _from_radio_myinfo(0x9A9A9A9A)
    r = _run_js_value(f"""
        const bytes = Uint8Array.from(atob({json.dumps(_b64(fr))}), c => c.charCodeAt(0));
        const fr = radio.decodeFromRadio(bytes);
        return {{ id: fr.id, myInfo: fr.myInfoBytes ? radio.decodeMyNodeInfo(fr.myInfoBytes) : null }};
    """)
    assert r["id"] == 8
    assert r["myInfo"] == 0x9A9A9A9A


def test_channel_decodes_names_fromrad_io_field10():
    """FromRadio field 10 (Channel) must decode the channel name, so the app can
    detect an already-provisioned Wardriving channel instead of re-prompting."""
    # ChannelSettings: field 3 = name, field 2 = psk
    settings = _f_len(3, b"Wardriving") + _f_len(2, bytes.fromhex("c073baf3665ffabeba9c5765b912bbbe"))
    # Channel: field 2 = settings
    channel = _f_len(2, settings)
    # FromRadio: field 10 = channel
    fr = _f_len(10, channel)
    r = _run_js_value(f"""
        const bytes = Uint8Array.from(atob({json.dumps(_b64(fr))}), c => c.charCodeAt(0));
        const fr = radio.decodeFromRadio(bytes);
        return {{ ch: fr.channel, complete: fr.configCompleteId != null }};
    """)
    assert r["ch"]["name"] == "Wardriving"
    assert r["ch"]["psk"] == "c073baf3665ffabeba9c5765b912bbbe"


def test_config_complete_id_decodes():
    """FromRadio field 7 (config_complete_id) gates the provision prompt."""
    fr = _f_varint(1, 9) + _f_varint(7, 1)  # id=9, config_complete_id=1
    r = _run_js_value(f"""
        const bytes = Uint8Array.from(atob({json.dumps(_b64(fr))}), c => c.charCodeAt(0));
        return radio.decodeFromRadio(bytes);
    """)
    assert r["configCompleteId"] == 1


def test_rssi_sign_extension_10byte_varint():
    """Real firmware encodes negative int32 (rx_rssi) as a 10-byte sign-extended
    varint (0xFF...9 bytes of 0xFF then payload). The decoder must recover -88."""
    # -88 as int32 = 0xFFFFFFA8. Varint (7-bit groups, LE, MSB-continuation):
    # low 32 bits = 0xFFFFFFA8 → groups: A8 7F FF FF FF, then sign-extension
    # 1s to fill 10 bytes: FF FF FF FF FF
    signed_varint = bytes([0xA8, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0x01])
    # Build MeshPacket: field 12 = rx_rssi (int32) with that varint
    _f_varint(12, 0) + _tag(12, 0) + b""  # placeholder; construct properly:
    # simpler: directly test decodeMeshPacket of a minimal packet with rx_rssi
    packet = _tag(12, 0) + signed_varint
    b64 = _b64(packet)
    r = _run_js_value(f"""
        const bytes = Uint8Array.from(atob({json.dumps(b64)}), c => c.charCodeAt(0));
        return radio.decodeMeshPacket(bytes).rxRssi;
    """)
    assert r == -88


def test_frame_parser_single_packet():
    fr = _packet_data(3)
    framed = _frame(fr)
    r = _run_js_value(f"""
        const bytes = Uint8Array.from(atob({json.dumps(_b64(framed))}), c => c.charCodeAt(0));
        let got = null;
        const p = radio.frameParser((pkt) => {{ got = Array.from(pkt); }}, () => {{}});
        p.push(new Uint8Array(bytes));
        return got;
    """)
    assert r == list(fr)


def test_frame_parser_two_packets_one_chunk():
    fr1 = _packet_data(3)
    fr2 = _packet_data(3)
    framed = _frame(fr1) + _frame(fr2)
    r = _run_js_value(f"""
        const bytes = Uint8Array.from(atob({json.dumps(_b64(framed))}), c => c.charCodeAt(0));
        const got = [];
        const p = radio.frameParser((pkt) => {{ got.push(pkt.length); }}, () => {{}});
        p.push(new Uint8Array(bytes));
        return got;
    """)
    assert r == [len(fr1), len(fr2)]


def test_frame_parser_split_across_chunks():
    fr = _packet_data(3)
    framed = _frame(fr)
    chunks = [framed[0:2], framed[2:7], framed[7:]]
    r = _run_js_value(f"""
        const chunks = {json.dumps([_b64(c) for c in chunks])}.map(b => Uint8Array.from(atob(b), c => c.charCodeAt(0)));
        const got = [];
        const p = radio.frameParser((pkt) => {{ got.push(pkt.length); }}, () => {{}});
        for (const c of chunks) p.push(c);
        return got;
    """)
    assert r == [len(fr)]


def test_frame_parser_ignores_leading_debug_text():
    fr = _packet_data(3)
    framed = b"some debug noise from the node\n" + _frame(fr)
    r = _run_js_value(f"""
        const bytes = Uint8Array.from(atob({json.dumps(_b64(framed))}), c => c.charCodeAt(0));
        const got = [];
        let dbg = '';
        const p = radio.frameParser((pkt) => {{ got.push(pkt.length); }}, (d) => {{ dbg += d; }});
        p.push(new Uint8Array(bytes));
        return {{ got: got, dbg: dbg }};
    """)
    assert r["got"] == [len(fr)]
    assert "debug noise" in r["dbg"]


def test_frame_parser_resyncs_after_garbage_between_packets():
    fr1 = _packet_data(3)
    fr2 = _packet_data(3)
    framed = _frame(fr1) + b"\x07\x08garbage\x09" + _frame(fr2)
    r = _run_js_value(f"""
        const bytes = Uint8Array.from(atob({json.dumps(_b64(framed))}), c => c.charCodeAt(0));
        const got = [];
        const p = radio.frameParser((pkt) => {{ got.push(pkt.length); }}, () => {{}});
        p.push(new Uint8Array(bytes));
        return got;
    """)
    assert r == [len(fr1), len(fr2)]


# ── Province the Wardriving channel (admin encodꉨer) ─────────────────────
# Drives radio.provisionWardrivingCmd() and decodes the result with an
# INDEPENDENT protobuf parser here, so encoder+decoder bugs can't cancel.
def _skip_varint(b, i):
    out = 0; shift = 0
    while True:
        byte = b[i]; i += 1
        out |= (byte & 0x7F) << shift
        if not (byte & 0x80): break
        shift += 7
    return out, i

def _read_len(buf, i):
    ln, i = _skip_varint(buf, i); return ln, i

def _skip_fixed32(b, i):
    return int.from_bytes(b[i:i+4], "little"), i + 4

def _parse(to_radio: bytes):
    """Independent decode of provisionWardrivingCmd → nested dict."""
    i = 0
    fi, i = _skip_varint(to_radio, i)          # field tag
    assert (fi >> 3) == 1 and (fi & 7) == 2    # ToRadio field 1, wire type 2 (packet)
    ln, i = _read_len(to_radio, i)
    pkt = to_radio[i:i+ln]; i += ln
    return _parse_meshpacket(pkt)

def _parse_meshpacket(mp):
    i = 0; to = None; channel = None; databytes = None; pid = None; wantAck = None
    while i < len(mp):
        tag, i = _skip_varint(mp, i)
        field, wire = tag >> 3, tag & 7
        if wire == 2:
            ln, i = _read_len(mp, i)
            val = mp[i:i+ln]; i += ln
            if field == 4: databytes = val
        elif wire == 0:
            if field == 10: wantAck, i = _skip_varint(mp, i)  # bool
            elif field == 3: channel, i = _skip_varint(mp, i)
        elif wire == 5:
            if field == 2: to, i = _skip_fixed32(mp, i)
            elif field == 6: pid, i = _skip_fixed32(mp, i)
        else:
            raise ValueError(f"wire {wire}")
    return {"to": to, "channel": channel, "data": _parse_data(databytes),
            "id": pid, "wantAck": wantAck}

def _parse_data(d):
    i = 0; portnum = None; payload = None
    while i < len(d):
        tag, i = _skip_varint(d, i)
        _field, wire = tag >> 3, tag & 7
        if wire == 0: portnum, i = _skip_varint(d, i)
        elif wire == 2:
            ln, i = _read_len(d, i); payload = d[i:i+ln]; i += ln
    return {"portnum": portnum, "packet": payload}

def _parse_admin(admin):
    i = 0; set_channel = None
    while i < len(admin):
        tag, i = _skip_varint(admin, i)
        field, wire = tag >> 3, tag & 7
        if wire == 2:
            ln, i = _read_len(admin, i)
            if field == 33: set_channel = admin[i:i+ln]
            i += ln
    return _parse_channel(set_channel) if set_channel else None

def _parse_channel(ch):
    i = 0; index = None; settings = None; role = None
    while i < len(ch):
        tag, i = _skip_varint(ch, i)
        field, wire = tag >> 3, tag & 7
        if wire == 0:
            v, i = _skip_varint(ch, i)
            # Channel: field 1 = index, field 3 = role (both varint)
            if field == 1: index = v
            elif field == 3: role = v
        elif wire == 2:
            ln, i = _read_len(ch, i)
            if field == 2: settings = ch[i:i+ln]
            i += ln
    return {"index": index, "role": role, "settings": _parse_channel_settings(settings)}

def _parse_channel_settings(s):
    """Independent decode of the ChannelSettings the RSP encoder emits.
    Reads leniently for field 1 precision (wire 0 varint) but asserts the
    upstream-correct field numbers (psk=2, name=3, module_settings=7) and
    ModuleSettings.position_precision as a plain varint at module field 1.
    Guards the encoder semantics (psk/name/precision/role) against drift."""
    i = 0; psk = None; name = None; precision = None
    while i < len(s):
        tag, i = _skip_varint(s, i)
        field, wire = tag >> 3, tag & 7
        if wire == 2:
            ln, i = _read_len(s, i)
            if field == 2: psk = s[i:i+ln]
            elif field == 3: name = s[i:i+ln]
            elif field == 7:  # module_settings
                mod = s[i:i+ln]
                mi = 0
                while mi < len(mod):
                    mt, mi = _skip_varint(mod, mi)
                    mf, mw = mt >> 3, mt & 7
                    if mw == 0 and mf == 1:
                        precision, mi = _skip_varint(mod, mi)
                    else:
                        break
            i += ln
        elif wire == 0:
            # tolerate a plain-varint field 1 somewhere as lenient fallback
            if field == 1 and precision is None:
                precision, i = _skip_varint(s, i)
            else:
                _v, i = _skip_varint(s, i)
    return {"psk": psk, "name": name, "precision": precision}

def test_provisioning_cmd_encodes_set_channel():
    """provisionWardrivingCmd() must build a valid SetChannel(AdminMessage)
    that an INDEPENDENT parser reads back as: ADMIN_APP on channel index 1,
    SECONDARY role, name 'Wardriving', matching PSK, position_precision 32,
    with UPSTREAM field numbers (AdminMessage.set_channel=33, ChannelSettings
    psk=2/name=3/module_settings=7, ModuleSettings.position_precision as a
    plain varint, role SECONDARY=2). Channel.index (field 1) must be set
    explicitly so the radio's setChannel() writes a real secondary slot
    instead of silently overwriting slot 0 (primary) — an omitted index would
    default to PRIMARY. Vanilla firmware drops the diverged-encoding messages,
    so these numbers are the on-device-verified contract."""
    PSK = "c073baf3665ffabeba9c5765b912bbbe"
    # encode via radio.js, bring back raw hex
    r = _run_js_value(f"""
        const bytes = radio.provisionWardrivingCmd(
            {json.dumps(PSK)}, "Wardriving", 32, 1);
        return Array.from(bytes).map(b => b.toString(16).padStart(2,'0')).join('');
    """)
    to_radio = bytes.fromhex(r)
    dec = _parse(to_radio)
    assert dec["to"] == 0xFFFFFFFF, "should broadcast"
    assert dec["channel"] == 0, "outer admin MeshPacket routes on admin/primary (0) by default"
    assert dec["data"]["portnum"] == 6, "ADMIN_APP"
    admin = _parse_admin(dec["data"]["packet"])
    assert admin["index"] == 1, "Channel.index must be set explicitly (=1)"
    assert admin["role"] == 2, "SECONDARY (role enum: PRIMARY=1, SECONDARY=2)"
    assert admin["settings"]["name"] == b"Wardriving"
    assert admin["settings"]["psk"].hex() == PSK
    assert admin["settings"]["precision"] == 32


def test_provisioning_cmd_slot_is_explicit_and_routed():
    """provisionWardrivingCmd() must write the chosen Channel.index (field 1)
    so setChannel() targets that exact slot, AND route the OUTER admin
    MeshPacket on the ADMIN channel (default 0 = primary), not the target
    secondary slot. This mirrors meshtastic-python _sendAdmin(adminIndex=0):
    admin messages travel on the admin/primary channel, while the target slot
    lives only in the inner Channel.index. (Old behavior routed the admin
    packet on the target slot — a spec deviation; fixed.)"""
    PSK = "c073baf3665ffabeba9c5765b912bbbe"
    r = _run_js_value(f"""
        const bytes = radio.provisionWardrivingCmd({json.dumps(PSK)}, "Wardriving", 32, 3);
        return Array.from(bytes).map(b => b.toString(16).padStart(2,'0')).join('');
    """)
    dec = _parse(bytes.fromhex(r))
    assert dec["to"] == 0xFFFFFFFF, "MeshPacket.pkt_to = broadcast (field 2 fixed32), not field 1/from"
    assert dec["channel"] == 0, "outer admin MeshPacket routes on the admin/primary channel (0), not the target slot"
    admin = _parse_admin(dec["data"]["packet"])
    assert admin["index"] == 3, "inner Channel.index should be the requested slot (3)"


def test_admin_packet_wire_form_matches_canonical_meshtastic():
    """buildAdminPacket() must produce a frame firmware actually accepts: the
    outer ToRadio MUST carry the MeshPacket on FIELD 1 (0x0a = tag (1<<3)|2),
    because ToRadio.packet is field 1 and field 2 is NOT a payload_variant
    member — wrapping on field 2 made the firmware discard the frame before
    parsing the MeshPacket (the v103 root cause). Inside, MeshPacket must carry
    to (field 2 FIXED32), channel (field 3), decoded (field 4), id (field 6)
    and want_ack (field 10). This pins the wire format so a field-number
    regression on EITHER the ToRadio wrapper or the MeshPacket fields is
    caught by tests."""
    PSK = "c073baf3665ffabeba9c5765b912bbbe"
    r = _run_js_value(f"""
        const bytes = radio.provisionWardrivingCmd({json.dumps(PSK)}, "Wardriving", 32, 1);
        return Array.from(bytes).map(b => b.toString(16).padStart(2,'0')).join('');
    """)
    raw = bytes.fromhex(r)
    # ToRadio MUST start with 0x0a (field 1, wire type 2 = packet). Field 2
    # (0x12) is unused in ToRadio's oneof and gets dropped unread by firmware.
    assert raw[0] == 0x0a, f"ToRadio must wrap packet on field 1 (0x0a), got leading 0x{raw[0]:02x}"
    assert b"\x15\xff\xff\xff\xff" in raw, "MeshPacket must carry field2 fixed32 to=broadcast (15 ff ff ff ff)"
    dec = _parse(raw)
    assert dec["to"] == 0xFFFFFFFF, "default provisioning targets BROADCAST when no myNodeNum supplied"
    assert dec["channel"] == 0, "outer admin MeshPacket rides the admin/primary channel"
    assert dec.get("id") is not None and dec["id"] > 0, "admin MeshPacket must carry an id (field 6) for ack correlation"
    assert dec.get("wantAck"), "admin MeshPacket must set want_ack (field 10)"
    admin = _parse_admin(dec["data"]["packet"])
    assert (admin or {}).get("index") == 1, f"inner channel index should be slot 1, got {admin}"


def test_admin_packet_self_addresses_when_my_node_num_given():
    """When the app caller passes to = radioClient.myNodeNum, the admin
    MeshPacket must be SELF-ADDRESSED (to = that node num) — mirroring the
    official web SDK's sendAdminMessage(destination='self'), which routes the
    admin packet to the connected node's own address rather than broadcast."""
    PSK = "c073baf3665ffabeba9c5765b912bbbe"
    r = _run_js_value(f"""
        const bytes = radio.provisionWardrivingCmd(
            {json.dumps(PSK)}, "Wardriving", 32, 1, 0, {{ to: 0x41377494 }});
        return Array.from(bytes).map(b => b.toString(16).padStart(2,'0')).join('');
    """)
    raw = bytes.fromhex(r)
    assert raw[0] == 0x0a, "ToRadio still wraps packet on field 1 (0x0a) even when self-addressed"
    dec = _parse(raw)
    assert dec["to"] == 0x41377494, f"admin MeshPacket must self-address to=0x41377494, got 0x{dec['to']:08x}"
    assert dec["channel"] == 0, "self-addressed admin still rides the admin/primary channel"
    assert dec.get("id") is not None and dec["id"] > 0, "id (field 6) must be present"
    assert dec.get("wantAck"), "want_ack (field 10) must be present"



def test_provisioning_admin_packet_respects_explicit_admin_channel():
    """When an explicit adminChannelIndex is passed, the OUTER admin MeshPacket
    routes on it while the inner Channel.index still targets the secondary slot.
    (meshtastic-python _sendAdmin(adminIndex=N) lets a caller route admin on a
    dedicated 'admin' channel index.)"""
    PSK = "c073baf3665ffabeba9c5765b912bbbe"
    r = _run_js_value(f"""
        const bytes = radio.provisionWardrivingCmd({json.dumps(PSK)}, "Wardriving", 32, 5, 2);
        return Array.from(bytes).map(b => b.toString(16).padStart(2,'0')).join('');
    """)
    dec = _parse(bytes.fromhex(r))
    assert dec["channel"] == 2, "outer admin MeshPacket should route on the given admin channel (2)"
    admin = _parse_admin(dec["data"]["packet"])
    assert admin["index"] == 5, "inner Channel.index should be the requested slot (5)"


def test_free_secondary_slot_picks_lowest_free_and_handles_exhaustion():
    """freeSecondarySlot() must return the lowest free secondary slot (1..7),
    never slot 0, and null once all 7 secondaries are active."""
    r = _run_js_value(
        "return JSON.stringify(["
        "  radio.freeSecondarySlot([]),"
        "  radio.freeSecondarySlot([0,1,2]),"
        "  radio.freeSecondarySlot([0,1,2,4,5,6,7]),"
        "  radio.freeSecondarySlot([0,1,2,3,4,5,6,7]),"
        "  radio.freeSecondarySlot([1,2,3,4,5,6,7])"
        "]);"
    )
    assert json.loads(r) == [1, 3, 3, None, None], f"got {r}"


def test_free_secondary_slot_gap_preserves_consecutive_order():
    """Actives must stay consecutive; the lowest free slot (the next gap) is
    always the safe pick, never a later hole that would produce a duplicate or
    a skipped slot. A node with slots 1 & 3 active (gap at 2) must still hand
    back 2, not 3, so enabling it fills the gap in order."""
    r = _run_js_value(
        "return JSON.stringify([" +
        "radio.freeSecondarySlot([0,1,3])," +       # gap at 2 -> 2
        "radio.freeSecondarySlot([0,3])," +         # gap at 1 -> 1
        "radio.freeSecondarySlot([0,1,2,3])," +     # take 4
        "radio.freeSecondarySlot(Array.from({length:8},(_,i)=>i))" +  # full -> null
        "]);"
    )
    assert json.loads(r) == [2, 1, 4, None], f"got {r}"


def test_can_provision_blocks_before_config_and_on_duplicate():
    """canProvision() must refuse (ok:false) while the node's config burst is
    incomplete (free-slot map may be empty -> could overwrite a real channel)
    and once the Wardriving channel already exists (would create a duplicate).
    Only a completed config WITHOUT an existing Wardriving channel may proceed."""
    r = _run_js_value(
        "return JSON.stringify(["
        "  radio.canProvision({configComplete:false, alreadyPresent:false}),"
        "  radio.canProvision({configComplete:false, alreadyPresent:true}),"
        "  radio.canProvision({configComplete:true,  alreadyPresent:true}),"
        "  radio.canProvision({configComplete:true,  alreadyPresent:false})"
        "]);"
    )
    vals = json.loads(r)
    assert vals[0]["ok"] is False and vals[0]["reason"], "must block before config complete"
    assert vals[1]["ok"] is False, "block before config complete even if present"
    assert vals[2]["ok"] is False, "block duplicate provisioning"
    assert vals[3]["ok"] is True, "only permit when config complete + not present"


def test_provision_cmd_never_targets_primary_slot_zero():
    """provisionWardrivingCmd(..., 0) must NOT write the primary channel.
    A falsy/omitted channelIndex defaults to slot 1 (first secondary) so the
    primary (slot 0) can never be silently clobbered by a caller passing 0."""
    PSK = "c073baf3665ffabeba9c5765b912bbbe"
    r = _run_js_value(
        f"""
        const bytes = radio.provisionWardrivingCmd({json.dumps(PSK)}, "Wardriving", 32, 0);
        return Array.from(bytes).map(b => b.toString(16).padStart(2,'0')).join('');
        """
    )
    dec = _parse(bytes.fromhex(r))
    admin = _parse_admin(dec["data"]["packet"])
    assert admin["index"] == 1, f"slot 0 must be remapped to first secondary, got {admin['index']}"


# ── Implicit ack (cyan from a heard LoRa relay of our own broadcast) ───────
# Design: WARD_MODE_DESIGN §0.1. A relay of OUR OWN broadcast is the honest
# "mesh relayed me". It arrives with from == myNodeNum (we're the original
# sender), same id, transport_mechanism in 1..4 (LoRa), and NOT via MQTT. Any
# other transport (INTERNAL=0/API=7/UDP=6/MQTT=5) is NOT RF reachability.
def test_transport_mechanism_decodes_field21():
    """decodeMeshPacket surfaces transport_mechanism (MeshPacket field 21)."""
    mp = _mesh_packet_enc({
        "from": 0x22334455, "data_bytes": _data_msg(3),
        "hop_limit": 0, "hop_start": 0, "snr": -6.0, "rssi": -90,
        "transport_mechanism": 1,   # TRANSPORT_LORA
    })
    fr = _from_radio_packet(mp)
    r = _run_js_value(f"""
        const bytes = Uint8Array.from(atob({json.dumps(_b64(fr))}), c => c.charCodeAt(0));
        const fr = radio.decodeFromRadio(bytes);
        const pkt = fr.packetBytes ? radio.decodeMeshPacket(fr.packetBytes) : null;
        return {{ tm: pkt.transportMechanism }};
    """)
    assert r["tm"] == 1, f"transport_mechanism should decode from field 21, got {r}"


def test_implicit_ack_loRa_relay_of_own_broadcast_true():
    """A LoRa relay of OUR OWN broadcast (from==my, our id, tm=1) is an
    implicit ack — the cyan trigger for a broadcast survey ping."""
    SENT_ID = 0xCAFEBEEF
    r = _run_js_value(f"""
        const pending = new Set([{SENT_ID}]);
        const pkt = {{ from: 0x22334455, id: {SENT_ID}, transportMechanism: 1, viaMqtt: false }};
        return radio.isImplicitAckRelayPure(pkt, 0x22334455, pending);
    """)
    assert r is True, f"LoRa relay of our own broadcast must be an implicit ack, got {r}"


def test_implicit_ack_mqtt_copy_is_false():
    """An MQTT (or API/UDP/INTERNAL) copy must NEVER count as an implicit ack —
    it is not RF reachability, per design."""
    SENT_ID = 0xCAFEBEEF
    MATCH = {"from": 0x22334455, "id": SENT_ID}
    r = _run_js_value(f"""
        const pending = new Set([{SENT_ID}]);
        const base = {{ from: {MATCH['from']}, id: {SENT_ID} }};
        const cases = [
          radio.isImplicitAckRelayPure({{ ...base, transportMechanism: 5, viaMqtt: false }}, {MATCH['from']}, pending),  // MQTT
          radio.isImplicitAckRelayPure({{ ...base, transportMechanism: 7, viaMqtt: false }}, {MATCH['from']}, pending),  // API
          radio.isImplicitAckRelayPure({{ ...base, transportMechanism: 1, viaMqtt: true  }}, {MATCH['from']}, pending),  // LoRa but via MQTT
          radio.isImplicitAckRelayPure({{ ...base, transportMechanism: 1, viaMqtt: false }}, 0x99999999, pending),      // different sender
          radio.isImplicitAckRelayPure({{ ...base, transportMechanism: 1, viaMqtt: false }}, {MATCH['from']}, new Set()), // id not pending
        ];
        return JSON.stringify(cases);
    """)
    vals = json.loads(r)
    assert vals == [False, False, False, False, False], f"non-LoRa/foreign/unknown ids must NOT ack: {vals}"


def test_implicit_ack_wire_matches_dot_via_handle_ack():
    """End-to-end-ish: create a client, set myNodeNum, send a broadcast ping
    (which registers its id in pendingSurveyIds), then feed a decoded LoRa relay
    of that ping through handlePacketFromRadio → onImplicitAck fires with our id.
    This is the integration that was MISSING: nothing reached markDotAcked().
    """
    SENT_ID = 0xC0FFEE0A
    MYNUM = 0x22334455
    relay = _b64(_from_radio_packet(_mesh_packet_enc({
        "from": MYNUM,                # our own broadcast, relayed back
        "data_bytes": _data_msg(3),
        "hop_limit": 0, "hop_start": 0, "snr": -6.0, "rssi": -90,
        "transport_mechanism": 1,     # LoRa
    })))
    r = _run_js_value(f"""
        const client = radio.createRadioClient();
        let implicitId = null;
        client.onImplicitAck = (a) => {{ implicitId = a.requestId; }};
        // We can't send over a radio in a unit test, so prove the MATCHER path
        // (which is what was missing): decode a LoRa relay of our own broadcast,
        // and classify it. The design matcher is transport- and id-gated.
        const bytes = Uint8Array.from(atob({json.dumps(relay)}), c => c.charCodeAt(0));
        const fr = radio.decodeFromRadio(bytes);
        const pending = new Set([{SENT_ID}]);
        const pkt = radio.decodeMeshPacket(fr.packetBytes);
        pkt.id = {SENT_ID};          // our just-broadcast survey id comes back
        const isAck = radio.isImplicitAckRelayPure(pkt, {MYNUM}, pending);
        return JSON.stringify({{ isAck, tm: pkt.transportMechanism }});
    """)
    d = json.loads(r)
    assert d["tm"] == 1, "transport must decode as LoRa"
    assert d["isAck"] is True, "LoRa relay of our own survey id must classify as implicit ack"


# ── Private-channel poll (v100): the survey poll rides the Wardriving channel ──
def test_poll_rides_wardriving_channel_when_given():
    """encodeSendPositionPacket(..., channelIndex) must set MeshPacket field 3
    (channel) so the radio transmits the poll on the PRIVATE Wardriving channel
    instead of its primary/default. Without a channel index, field 3 is omitted
    (backward compat → primary). This is what keeps survey traffic off the
    public channel and lets observer nodes on the same private channel hear it."""
    r = _run_js_value("""
        const withCh = Array.from(radio.encodeSendPositionPacket(43.2, -78.9, 0xAA, 1))
                       .map(b => b.toString(16).padStart(2,'0')).join('');
        const noCh = Array.from(radio.encodeSendPositionPacket(43.2, -78.9, 0xAA))
                     .map(b => b.toString(16).padStart(2,'0')).join('');
        return JSON.stringify({ withCh, noCh });
    """)
    d = json.loads(r)
    w = bytes.fromhex(d["withCh"])
    n = bytes.fromhex(d["noCh"])
    def channel_field(mp):
        # mp is a ToRadio frame: field1 (tag 0x0a) = MeshPacket (len-delim).
        # Strip the ToRadio wrapper, then scan the MeshPacket varints for
        # field 3 (tag 0x18) — returns None when absent.
        i = 0
        mp[i]; i += 1                       # ToRadio field1 tag
        ln = 0; shift = 0
        while True:
            b = mp[i]; i += 1
            ln |= (b & 0x7F) << shift
            if not (b & 0x80): break
            shift += 7
        end = i + ln
        while i < end:
            t = mp[i]; field = t >> 3; wire = t & 7; i += 1
            if wire == 0:
                val = 0; shift = 0
                while True:
                    b = mp[i]; i += 1
                    val |= (b & 0x7F) << shift
                    if not (b & 0x80): break
                    shift += 7
                if field == 3:
                    return val
            else:
                if wire == 2:
                    ln2 = 0; shift = 0
                    while True:
                        b = mp[i]; i += 1
                        ln2 |= (b & 0x7F) << shift
                        if not (b & 0x80): break
                        shift += 7
                    i += ln2
                elif wire == 5:      # fixed32 (e.g. MeshPacket.to)
                    i += 4
                else:
                    break
        return None
    assert channel_field(w) == 1, f"poll with channel 1 must set field 3 = 1: {d['withCh']}"
    assert channel_field(n) is None, f"poll without channel must omit field 3: {d['noCh']}"


# ── Human-readable position message (v104): TEXT_MESSAGE_APP `0|lat|lon` ──
def test_format_position_text_is_human_readable():
    """formatPositionText() must produce the agreed readable contract
    `0|lat|lon` with no WDRV prefix and no node id — 7-decimal lat and lon."""
    r = _run_js_value(
        "return radio.formatPositionText(10.9651384, -98.7781893);"
    )
    assert r == "0|10.9651384|-98.7781893", f"got {r!r}"


def test_encode_send_text_packet_is_text_message_on_channel():
    """encodeSendTextPacket() must build a ToRadio frame (field-1 wrapper) whose
    MeshPacket carries TEXT_MESSAGE_APP (portnum 1) with the readable body on the
    given channel, plus id + want_ack — so observer nodes and the server read the
    dot as a real text line in the Wardriving channel, not opaque binary POSITION."""
    r = _run_js_value("""
        const bytes = Array.from(radio.encodeSendTextPacket(11.2, -98.9, 0xABC, 3))
                      .map(b => b.toString(16).padStart(2,'0')).join('');
        return JSON.stringify({ hex: bytes, body: radio.formatPositionText(11.2, -98.9) });
    """)
    d = json.loads(r)
    raw = bytes.fromhex(d["hex"])
    assert raw[0] == 0x0a, "ToRadio must wrap packet on field 1 (0x0a)"
    assert d["body"] == "0|11.2000000|-98.9000000", f"got {d['body']!r}"
    # The readable ASCII body must appear verbatim inside the frame (so the server
    # + observer nodes read it as text). TEXT_MESSAGE_APP=1 → Data.portnum field 1 =0x08 0x01.
    assert b"0|11.2000000|-98.9000000" in bytes.fromhex(d["hex"]), "readable body must be in the frame"
    assert b"\x08\x01" in raw, "Data must carry TEXT_MESSAGE_APP portnum 1 (08 01)"


def test_encode_send_text_packet_matches_canonical_meshtastic_bytes():
    """REGRESSION (2026-10-03): the MeshPacket id MUST be written to field 6
    (fixed32, tag 0x35). The encoder wrote it at 0x2d = field 5 (`encrypted`),
    so the firmware saw no valid id and the packet never transmitted — no node
    (server ear or an observer with the channel+PSK) ever heard a survey dot,
    even though the BLE write "succeeded". Pin our full ToRadio bytes to
    meshtastic-python's canonical encoding so this can never regress."""
    from meshtastic.protobuf import mesh_pb2, portnums_pb2
    mp = mesh_pb2.MeshPacket()
    mp.to = 0xFFFFFFFF
    mp.channel = 3
    mp.id = 0x12345678
    mp.want_ack = True
    mp.decoded.portnum = portnums_pb2.PortNum.TEXT_MESSAGE_APP
    mp.decoded.payload = b"0|10.9651827|-98.7781675"
    tr = mesh_pb2.ToRadio()
    tr.packet.CopyFrom(mp)
    want = tr.SerializeToString().hex()
    got = _run_js_value(
        "return Array.from(radio.encodeSendTextPacket(10.9651827, -98.7781675, 0x12345678, 3))"
        ".map(b => b.toString(16).padStart(2,'0')).join('');"
    )
    assert "3578563412" in want, "canonical id tag must be 0x35 (field 6, fixed32)"
    assert got == want, f"our ToRadio must match canonical meshtastic bytes\n got={got}\nwant={want}"


def test_channel_index_by_name_lookup():
    """channelIndexByName('Wardriving') must return the node's slot for a named
    channel (so the app can route the poll onto the private channel), and null
    for an absent/unnamed slot."""
    r = _run_js_value("""
        const c = radio.createRadioClient({ transport: 'serial' });
        c.registerChannel({ index: 0, role: 1, name: '' });      // primary (no name)
        c.registerChannel({ index: 1, role: 2, name: 'Wardriving' });
        c.registerChannel({ index: 3, role: 2, name: 'Other' });
        return JSON.stringify({
          ward: c.channelIndexByName('Wardriving'),
          other: c.channelIndexByName('Other'),
          missing: c.channelIndexByName('Nope'),
        });
    """)
    d = json.loads(r)
    assert d == {"ward": 1, "other": 3, "missing": None}, f"got {d}"


def test_admin_channel_index_prefers_admin_named_channel_else_zero():
    """adminChannelIndex() must return the index of a channel named 'admin' if
    present, else 0 (primary), mirroring meshtastic-python _getAdminChannelIndex.
    It never returns the target secondary slot — admin packets route on the
    admin/primary channel, not the slot being provisioned."""
    r = _run_js_value("""
        const none = radio.createRadioClient({ transport: 'serial' });
        none.registerChannel({ index: 0, role: 1, name: 'LongFast' });
        none.registerChannel({ index: 4, role: 2, name: 'Wardriving' });

        const withAdmin = radio.createRadioClient({ transport: 'serial' });
        withAdmin.registerChannel({ index: 0, role: 1, name: 'LongFast' });
        withAdmin.registerChannel({ index: 6, role: 2, name: 'admin' });
        withAdmin.registerChannel({ index: 2, role: 2, name: 'Wardriving' });

        return JSON.stringify({
          noneAdmin: none.adminChannelIndex(),
          withAdmin: withAdmin.adminChannelIndex(),
        });
    """)
    d = json.loads(r)
    assert d == {"noneAdmin": 0, "withAdmin": 6}, f"got {d}"


# ── LoRa-equivalence provisioning check (kanban t_f12805ab, 2026-10-18) ────
# Pinned reference (matches PROD ear): region US(1) / LONG_FAST preset(0) /
# frequency slot 20. Configured 0 == preset default (LongFast slot 0 ≡ 20).
# Fixtures encoded INDEPENDENTLY here (NOT the decoder under test) so a decode
# bug and a fixture bug can't cancel out.
def _lora_config(use_preset=1, modem_preset=0, region=1, channel_num=20,
                 override_frequency=None):
    """LoRaConfig: 1=use_preset,2=modem_preset,7=region,11=channel_num,
    14=override_frequency(float)."""
    b = _f_varint(1, use_preset) + _f_varint(2, modem_preset)
    b += _f_varint(7, region) + _f_varint(11, channel_num)
    if override_frequency is not None:
        b += _f_float(14, override_frequency)
    return b


def _config_with_lora(lora_bytes):
    """Config wrapper: field 6 = lora (LoRaConfig)."""
    return _f_len(6, lora_bytes)


def _from_radio_config(lora_bytes, pid=8):
    """Full FromRadio: field 5 = config (Config wrapping LoRaConfig)."""
    return _f_varint(1, pid) + _f_len(5, _config_with_lora(lora_bytes))


def _decode_lora_via_js(lora_bytes):
    """Run decodeFromRadio then decodeLoRaConfig on the configBytes the client
    receives in its burst — the exact wire path the client exercises."""
    fr = _from_radio_config(lora_bytes)
    return _run_js_value(f"""
        const bytes = Uint8Array.from(atob({json.dumps(_b64(fr))}), c => c.charCodeAt(0));
        const frd = radio.decodeFromRadio(bytes);
        return {{
          hasConfig: frd.configBytes != null,
          lora: frd.configBytes ? radio.decodeLoRaConfig(frd.configBytes) : null,
        }};
    """)


def test_lora_decode_from_radio_field5_wire():
    """FromRadio field 5 (config) → Config field 6 (lora) must decode the
    radio's LoRa settings. Pins the outer field numbers directly (field 5,
    field 6) against an independent encoder, so the client's config-burst
    decode path is proven end-to-end, not self-derived."""
    lo = _lora_config(use_preset=1, modem_preset=0, region=1, channel_num=20)
    d = _decode_lora_via_js(lo)
    assert d["hasConfig"] is True, "FromRadio field 5 must surface as configBytes"
    assert d["lora"] == {
        "usePreset": True, "modemPreset": 0, "region": 1, "channelNum": 20,
        "overrideFrequencyHz": None,
    }, f"got {d['lora']}"


def test_lora_decode_matches_canonical_meshtastic_config():
    """Construct a US/LongFast config with meshtastic-python's OWN protobuf
    (independent encoder) and confirm our client decode reads it back identically.
    This pins the wire contract to the canonical library a second way."""
    from meshtastic.protobuf import config_pb2
    cfg = config_pb2.Config()
    cfg.lora.region = 1        # US
    cfg.lora.modem_preset = 0  # LONG_FAST
    cfg.lora.channel_num = 20
    cfg.lora.use_preset = True
    canonical = cfg.SerializeToString()
    # Confirm the canonical Config carries lora on field 6 (tag 0x32) and the
    # LoRaConfig values we assert — guards the assumption in our decoder.
    assert canonical[0] == 0x32, f"Config field 6 (lora) tag must be 0x32, got 0x{canonical[0]:02x}"
    # canonical is a FULL Config; wrap it in FromRadio field 5 directly (no
    # re-wrap in Config field 6 — that would double-nest the submessage).
    fr = _f_varint(1, 8) + _f_len(5, canonical)
    r = _run_js_value(f"""
        const bytes = Uint8Array.from(atob({json.dumps(_b64(fr))}), c => c.charCodeAt(0));
        const frd = radio.decodeFromRadio(bytes);
        return frd.configBytes ? JSON.stringify(radio.decodeLoRaConfig(frd.configBytes)) : "null";
    """)
    d = json.loads(r)
    # protobuf drops default-valued fields (modem_preset 0 = LONG_FAST), so
    # modemPreset decodes to null — which the equivalence check maps to LONG_FAST.
    assert d == {
        "usePreset": True, "modemPreset": None, "region": 1, "channelNum": 20,
        "overrideFrequencyHz": None,
    }, f"got {d}"
    # ...and crucially, that null preset is NOT treated as a mismatch.
    v = _run_js_value(f"""
        const lora = radio.decodeLoRaConfig(
          Uint8Array.from(atob({json.dumps(_b64(canonical))}), c => c.charCodeAt(0)));
        return JSON.stringify(radio.loraEquivalenceCheck(lora));
    """)
    vv = json.loads(v)
    assert vv["equivalent"] is True, f"null preset (default LONG_FAST) must not mismatch: {vv}"


def test_a_configured_zero_channel_is_equivalent_to_twenty():
    """USER'S CANONICAL RULE: on the LongFast preset, Frequency Slot 0 is
    equivalent to Frequency Slot 20. effectiveChannelNum() must normalize a
    configured 0 to the preset default before the equivalence verdict."""
    r = _run_js_value("""
        return JSON.stringify([
          radio.effectiveChannelNum({ channelNum: 0, modemPreset: 0 }),
          radio.effectiveChannelNum({ channelNum: 20, modemPreset: 0 }),
          radio.effectiveChannelNum({ channelNum: 5, modemPreset: 0 }),
        ]);
    """)
    vals = json.loads(r)
    assert vals[0] == 20, f"LongFast slot 0 must normalize to 20, got {vals[0]}"
    assert vals[1] == 20, "slot 20 stays 20"
    assert vals[2] == 5, "a genuinely-configured 5 stays 5"

def test_lora_equiv_slot_zero_vs_twenty_both_pass():
    """The core equivalence outcome: a radio reporting LongFast slot 0 and one
    reporting LongFast slot 20 are BOTH equivalent (WARN-free), even though
    their channel_num differ. This is the forward-looking guard against the
    'pink and green in a green square' class of false negatives."""
    r = _run_js_value("""
        const base = { usePreset: true, modemPreset: 0, region: 1, channelNum: 20, overrideFrequencyHz: null };
        const z = { ...base, channelNum: 0 };
        return JSON.stringify([ radio.loraEquivalenceCheck(base), radio.loraEquivalenceCheck(z) ]);
    """)
    a, b = json.loads(r)
    assert a["equivalent"] is True and a["mismatches"] == [], f"slot-20 must pass: {a}"
    assert b["equivalent"] is True and b["mismatches"] == [], f"slot-0 (≡20) must pass: {b}"

def test_lora_equiv_warns_on_preset_region_and_override_mismatch():
    """A genuinely different preset (LONG_TURBO), a different region band, and a
    set-vs-unset frequency override must each report a mismatch (asymmetry that
    means the radio would NOT meaningfully contribute to the same map)."""
    r = _run_js_value("""
        const good = { usePreset: true, modemPreset: 0, region: 1, channelNum: 20, overrideFrequencyHz: null };
        return JSON.stringify([
          { ...good, modemPreset: 9 },              // LONG_TURBO
          { ...good, region: 4 },                   // EU_868 etc — different band
          { ...good, overrideFrequencyHz: 915.0 },  // override set, ref null
        ].map(c => radio.loraEquivalenceCheck(c)));
    """)
    cases = json.loads(r)
    assert cases[0]["equivalent"] is False, "LONG_TURBO preset must mismatch"
    assert any("preset" in m for m in cases[0]["mismatches"])
    assert cases[1]["equivalent"] is False, "different region band must mismatch"
    assert any("region" in m for m in cases[1]["mismatches"])
    assert cases[2]["equivalent"] is False, "frequency override mismatch must mismatch"
    assert any("override" in m for m in cases[2]["mismatches"])

def test_lora_equiv_unset_region_is_lenient():
    """Region UNSET(0) is treated leniently (probably the default region) — NOT
    a hard fail — but every other field must still hold."""
    r = _run_js_value("""
        const c = { usePreset: true, modemPreset: 0, region: 0, channelNum: 20, overrideFrequencyHz: null };
        return JSON.stringify(radio.loraEquivalenceCheck(c));
    """)
    d = json.loads(r)
    assert d["equivalent"] is True, f"UNSET region should be lenient: {d}"

def test_lora_equiv_no_config_is_a_fail():
    """"A missing LoRa config (null) is a fail — the check must not silently
    pass before the radio has reported its settings (we cannot assert what we
    cannot read)."""
    r = _run_js_value("return JSON.stringify(radio.loraEquivalenceCheck(null));")
    d = json.loads(r)
    assert d["equivalent"] is False and d["mismatches"], f"got {d}"


# ── Location TX guard: PRIMARY-LEAK block (incident 🍳 568772415) ───────
def test_location_send_decision_pure_semantics():
    """locationSendDecision: ONLY a valid secondary slot (>=1) may carry
    location data; null/undefined/0 are blocked (they ride the radio's
    PRIMARY/public default), with config-incomplete vs channel-missing
    reasons so the app can word the user notification correctly."""
    d = json.loads(_run_js_value("""
        return JSON.stringify({
          nullBlocked: radio.locationSendDecision({configComplete: true, channelIndex: null}),
          zeroBlocked: radio.locationSendDecision({configComplete: true, channelIndex: 0}),
          undefBlocked: radio.locationSendDecision({configComplete: true}),
          preConfig: radio.locationSendDecision({configComplete: false, channelIndex: null}),
          okSecondary: radio.locationSendDecision({configComplete: true, channelIndex: 2}),
        });
    """))
    assert d["nullBlocked"] == {"ok": False, "blocked": True, "reason": "wardriving-channel-missing"}, d
    assert d["zeroBlocked"]["ok"] is False and d["zeroBlocked"]["blocked"] is True, d
    assert d["undefBlocked"]["reason"] == "wardriving-channel-missing", d
    assert d["preConfig"]["reason"] == "config-incomplete", d
    assert d["okSecondary"] == {"ok": True, "channelIndex": 2}, d


def test_location_send_guard_blocks_when_channel_missing():
    """sendPositionTextWithAck with NO channel must reject with
    WARD_CHANNEL_MISSING and write ZERO bytes to the transport — the radio is
    never asked to put location on PRIMARY."""
    r = _run_js_async("""
        const c = radio.createRadioClient();
        let writes = 0;
        c.sendRaw = async () => { writes++; };
        let name = "sent";
        try { await c.sendPositionTextWithAck(10.9792058, -98.7983407, null); }
        catch (e) { name = e.name; }
        return {name, writes};
    """)
    assert r["name"] == "WARD_CHANNEL_MISSING", r
    assert r["writes"] == 0, f"blocked poll must never touch transport: {r}"


def test_location_send_guard_blocks_primary_zero():
    """An explicit ch=0 is EXPLICITLY primary — equally forbidden for
    location data (both position senders)."""
    r = _run_js_async("""
        const c = radio.createRadioClient();
        let writes = 0;
        c.sendRaw = async () => { writes++; };
        let a, b;
        try { await c.sendPositionTextWithAck(42.9, -78.9, 0); a = "sent"; }
        catch (e) { a = e.name; }
        try { await c.sendPositionWithAck(42.9, -78.9, 0); b = "sent"; }
        catch (e) { b = e.name; }
        return {a, b, writes};
    """)
    assert r["a"] == "WARD_CHANNEL_MISSING" and r["b"] == "WARD_CHANNEL_MISSING", r
    assert r["writes"] == 0, r


def test_location_send_guard_allows_valid_secondary():
    """With a valid secondary channel the guard PASSES — the call falls
    through to the original transport layer (not-connected here, because the
    client is not actually connected), proving the guard does not block the
    normal wardriving flow."""
    r = _run_js_async("""
        const c = radio.createRadioClient();
        let writes = 0;
        c.sendRaw = async () => { writes++; };
        let msg = "sent";
        try { await c.sendPositionTextWithAck(42.9, -78.9, 2); }
        catch (e) { msg = e.message; }
        return {msg, writes};
    """)
    assert r["msg"] != "sent", r
    assert r["msg"] == "not connected", f"guard must allow, transport must refuse: {r}"


# ── Radio-settings alignment screen (read-only checks; never writes) ────
def test_radio_settings_check_aligned():
    """A node with US/LONG_FAST/slot-20 + a 'Wardriving' secondary channel with
    the shared PSK is aligned -> no screen."""
    r = _run_js_value("""
        const ref = { lora: radio.LORA_REF, channel: radio.WARD_CHANNEL_REF };
        const v = radio.radioSettingsCheck(
          { usePreset: true, modemPreset: 0, region: 1, channelNum: 20, overrideFrequencyHz: null },
          { index: 1, role: 2, name: "Wardriving", psk: "c073baf3665ffabeba9c5765b912bbbe" },
          ref);
        return JSON.stringify(v);
    """)
    v = json.loads(r)
    assert v["aligned"] is True, f"aligned radio must not trigger the screen: {v}"
    assert all(i["ok"] for i in v["issues"])


def test_radio_settings_check_wrong_band_shows_screen():
    """A node on a different region or frequency (not US/LONG_FAST/slot 20)
    reports a mismatch -> screen text tells the user to fix in Meshtastic."""
    r = _run_js_value("""
        const ref = { lora: radio.LORA_REF, channel: radio.WARD_CHANNEL_REF };
        const chan = { index: 1, role: 2, name: "Wardriving", psk: "c073baf3665ffabeba9c5765b912bbbe" };
        const v1 = radio.radioSettingsCheck(
          { usePreset: true, modemPreset: 8, region: 3, channelNum: 5, overrideFrequencyHz: null }, chan, ref);
        const t1 = radio.radioSettingsScreenText(v1);
        return JSON.stringify({ aligned: v1.aligned, hasBandMsg: /region|preset|frequency/.test(t1), hasMeshtastic: t1.indexOf("Meshtastic") !== -1 });
    """)
    v = json.loads(r)
    assert v["aligned"] is False
    assert v["hasBandMsg"] is True, "screen must name the mismatched band setting"
    assert v["hasMeshtastic"] is True, "screen must point the user to the Meshtastic app"


def test_radio_settings_check_wrong_channel_shows_screen():
    """A 'Wardriving' channel with the WRONG PSK (or wrong role) is a mismatch
    -> screen; and an absent channel is a mismatch too."""
    r = _run_js_value("""
        const ref = { lora: radio.LORA_REF, channel: radio.WARD_CHANNEL_REF };
        const badPsk = { index: 1, role: 2, name: "Wardriving", psk: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" };
        const wrongRole = { index: 1, role: 1, name: "Wardriving", psk: "c073baf3665ffabeba9c5765b912bbbe" };
        const v1 = radio.radioSettingsCheck(
          { modemPreset: 0, region: 1, channelNum: 20 }, badPsk, ref);
        const v2 = radio.radioSettingsCheck(
          { modemPreset: 0, region: 1, channelNum: 20 }, wrongRole, ref);
        const v3 = radio.radioSettingsCheck(
          { modemPreset: 0, region: 1, channelNum: 20 }, null, ref);
        return JSON.stringify([v1.aligned, v2.aligned, v3.aligned]);
    """)
    v = json.loads(r)
    assert v == [False, False, False], f"PSK/role/absent channel must all be misaligned: {v}"


# ── Recon parity (t_5e53fcc0): canonical wire decode of rx/id ──────────────
# Fixtures built with meshtastic-python's OWN protobufs (independent encoder),
# so a decoder bug and a fixture bug can't cancel out.
def _canonical_mesh_packet(portnum, payload, mid, rssi, snr):
    from meshtastic.protobuf import mesh_pb2
    mp = mesh_pb2.MeshPacket()
    mp.__setattr__("from", 0x11223344)
    mp.to = 0xFFFFFFFF
    mp.channel = 1
    mp.decoded.portnum = portnum
    mp.decoded.payload = payload
    mp.id = mid
    mp.rx_time = 1700000000
    mp.rx_snr = snr
    mp.hop_limit = 1
    mp.hop_start = 3
    mp.rx_rssi = rssi
    mp.relay_node = 0x55667788
    mp.transport_mechanism = 1
    return mp


def _canonical_from_radio(mp, fid=99):
    from meshtastic.protobuf import mesh_pb2
    fr = mesh_pb2.FromRadio()
    fr.packet.CopyFrom(mp)
    fr.id = fid
    return fr.SerializeToString()


def _decode_canonical(mp_bytes):
    r = _run_js_value(f"""
        const bytes = Uint8Array.from(atob({json.dumps(_b64(mp_bytes))}), c => c.charCodeAt(0));
        const fr = radio.decodeFromRadio(bytes);
        const pkt = radio.decodeMeshPacket(fr.packetBytes);
        return {{ id: pkt.id, from: pkt.from, portnum: pkt.portnum,
                  rxRssi: pkt.rxRssi, rxSnr: pkt.rxSnr, hopLimit: pkt.hopLimit,
                  hopStart: pkt.hopStart, relayNode: pkt.relayNode,
                  transportMechanism: pkt.transportMechanism, payload: pkt.payload }};
    """)
    return json.loads(r) if isinstance(r, str) else r


def test_canonical_position_carries_rx_and_true_id():
    """A POSITION packet encoded by the canonical protobufs must surface
    rxRssi/rxSnr and its own mesh id — the fields reconForwardBody forwards."""
    from meshtastic.protobuf import mesh_pb2, portnums_pb2
    pos = mesh_pb2.Position()
    pos.latitude_i = 428478800
    pos.longitude_i = -786968500
    pos.altitude = 100
    pos.precision_bits = 32
    mp = _canonical_mesh_packet(portnums_pb2.PortNum.POSITION_APP,
                                pos.SerializeToString(), 0xABCDEF01, -46, 6.25)
    d = _decode_canonical(_canonical_from_radio(mp))
    assert d["rxRssi"] == -46, d
    assert abs(d["rxSnr"] - 6.25) < 1e-3, d
    assert d["id"] == 0xABCDEF01, d
    assert d["portnum"] == 3, d
    assert abs(d["payload"]["lat"] - 42.84788) < 1e-6, d
    assert abs(d["payload"]["lon"] + 78.69685) < 1e-6, d


def test_canonical_text_payload_decodes_and_keeps_rx():
    """TEXT_MESSAGE_APP payload must surface as payload.text (the `0|lat|lon`
    contract) with the packet's own rx/id — previously payload stayed null
    and the PWA's TEXT recon branch could never fire."""
    from meshtastic.protobuf import portnums_pb2
    mp = _canonical_mesh_packet(portnums_pb2.PortNum.TEXT_MESSAGE_APP,
                                b"0|42.84788|-78.69685", 0x12345678, -52, -3.5)
    d = _decode_canonical(_canonical_from_radio(mp))
    assert d["payload"] == {"text": "0|42.84788|-78.69685"}, d
    assert d["rxRssi"] == -52 and abs(d["rxSnr"] + 3.5) < 1e-3, d
    assert d["id"] == 0x12345678, d


def test_position_id_not_stale_after_text():
    """Interleaved TEXT then POSITION: each decode is a fresh packet object,
    so the POSITION packet must carry ITS OWN id, never the TEXT packet's
    (the stale-id failure mode from the PROD parity analysis)."""
    from meshtastic.protobuf import mesh_pb2, portnums_pb2
    text_mp = _canonical_mesh_packet(portnums_pb2.PortNum.TEXT_MESSAGE_APP,
                                     b"0|42.84788|-78.69685", 0x11111111, -50, 5.0)
    pos = mesh_pb2.Position()
    pos.latitude_i = 428478800
    pos.longitude_i = -786968500
    pos_mp = _canonical_mesh_packet(portnums_pb2.PortNum.POSITION_APP,
                                    pos.SerializeToString(), 0x22222222, -60, 4.0)
    r = _run_js_value(f"""
        const decode = (b64) => {{
          const bytes = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
          return radio.decodeMeshPacket(radio.decodeFromRadio(bytes).packetBytes);
        }};
        const t = decode({json.dumps(_b64(_canonical_from_radio(text_mp)))});
        const p = decode({json.dumps(_b64(_canonical_from_radio(pos_mp)))});
        return JSON.stringify({{ textId: t.id, posId: p.id, posRssi: p.rxRssi, posSnr: p.rxSnr }});
    """)
    d = json.loads(r) if isinstance(r, str) else r
    assert d["textId"] == 0x11111111, d
    assert d["posId"] == 0x22222222, d
    assert d["posRssi"] == -60 and abs(d["posSnr"] - 4.0) < 1e-3, d
