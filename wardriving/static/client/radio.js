// Radio connection module — Meshtastic over Web Serial AND Web BLE (adaptive).
// Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
// GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
//
// Self-contained, no external deps. Implements the Meshtastic radio protocol
// at the wire level so the PWA can talk directly to a phone-paired node:
//   - Serial transport: 0x94 0xC3 + 2-byte big-endian length + protobuf payload
//   - BLE   transport:  Meshtastic GATT service + ToRadio/FromRadio/FromNum chars
//   - Minimal protobuf wire decoder (varint / fixed32 / length-delimited) for the
//     FromRadio → MeshPacket → Data{Position,Telemetry,NodeInfo} decode path we need.
//
// Field numbers are from the official meshtastic protobufs (v2.7.x), verified
// against @meshtastic/protobufs + @meshtastic/core source 2026-08-12.
//
// Usage:
//   import { createRadioClient, hasSerial, hasBluetooth } from "./radio.js";
//   const radio = createRadioClient();
//   radio.onPacket = (p) => { /* p: {portnum, from, to, rssi, snr, hops, payload} */ };
//   radio.onStatus = (s) => { /* 'idle' | 'connecting' | 'connected' | 'error' */ };
//   await radio.connect();   // auto-picks BLE if available else Serial
//   radio.disconnect();

// ── PortNum constants (from meshtastic.proto) ────────────────────────────
export const PORTNUM = {
  TEXT_MESSAGE_APP: 1,
  POSITION_APP: 3,
  NODEINFO_APP: 4,
  ROUTING_APP: 5,
  ADMIN_APP: 6,
  TEXT_MESSAGE_COMPRESSED_APP: 7,
  TELEMETRY_APP: 67,
  TRACEROUTE_APP: 70,
  NEIGHBORINFO_APP: 71,
  MAP_REPORT_APP: 73,
};

// ── Feature detection ─────────────────────────────────────────────────────
export function hasSerial() {
  return typeof navigator !== "undefined" && "serial" in navigator;
}
export function hasBluetooth() {
  return typeof navigator !== "undefined" && "bluetooth" in navigator;
}

// ── Debug telemetry helper ───────────────────────────────────────────────
// console.log + fire-and-forget POST to /api/client-debug so a browser
// console that can't be read headlessly still surfaces in the server log
// (journalctl, "CLIENT-DEBUG"). Never awaited; never blocks the radio path.
export function clientLog(event, msg = "") {
  try {
    const line = `[client] ${event} ${msg}`;
    if (typeof console !== "undefined") console.log(line);
    if (typeof navigator !== "undefined") {
      // Resolve the debug endpoint relative to the app base (APP_BASE), so it
      // works both at the root (http://host:8000/client/) and behind a proxy
      // prefix (/ward/client/). The endpoint is app.js's /api/client-debug.
      let base = "";
      try {
        const p = (location.pathname || "").replace(/\/+$/, "");
        const ci = p.lastIndexOf("/client");
        if (ci >= 0) base = p.slice(0, ci);
      } catch (_e) {}
      fetch(`${base}/api/client-debug`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ event, msg }),
      }).catch(() => {});
    }
  } catch (_e) {}
}

// ── Minimal protobuf wire reader ─────────────────────────────────────────-
// Reads sequential fields from a Uint8Array. Wire types: 0=varint,1=64bit,
// 2=length-delimited,5=32bit. Tolerant reader: returns {ok:false} on EOF.
class ProtoReader {
  constructor(bytes) {
    this.b = bytes;
    this.p = 0;
  }
  get eof() {
    return this.p >= this.b.length;
  }
  _u8() {
    if (this.p >= this.b.length) throw new Error("EOF");
    return this.b[this.p++];
  }
  varint() {
    // Protobuf varint. Accumulate 32-bit low bits correctly even for 10-byte
    // sign-extended int32/int64 (JS bitwise ops truncate to 32 bits, so we mask
    // each 7-bit group into a 32-bit accumulator and ignore high sign bytes).
    let result = 0;
    let shift = 0;
    for (let i = 0; i < 10; i++) {
      const byte = this._u8();
      if (shift < 32) result |= (byte & 0x7f) << shift;
      if (!(byte & 0x80)) break;
      shift += 7;
    }
    return result >>> 0;
  }
  // Read a single tag = (fieldNum << 3) | wireType. Returns null at clean EOF.
  readTag() {
    if (this.eof) return null;
    const tag = this.varint();
    const field = tag >>> 3;
    const wireType = tag & 7;
    return { field, wireType };
  }
  // Skip a value of the given wire type.
  skip(wireType) {
    switch (wireType) {
      case 0:
        this.varint();
        break;
      case 1:
        this.p += 8;
        break;
      case 2: {
        const len = this.varint();
        this.p += len;
        break;
      }
      case 5:
        this.p += 4;
        break;
      default:
        throw new Error("unsupported wire type " + wireType);
    }
  }
  // Length-delimited bytes at current position (caller read tag+wiretype 2).
  bytes() {
    const len = this.varint();
    const start = this.p;
    this.p += len;
    return this.b.subarray(start, start + len);
  }
  // fixed32 little-endian (protobuf 'fixed32'/'sfixed32'/'float')
  fixed32() {
    const dv = new DataView(this.b.buffer, this.b.byteOffset + this.p, 4);
    this.p += 4;
    return { u32: dv.getUint32(0, true), i32: dv.getInt32(0, true), f32: dv.getFloat32(0, true) };
  }
  // float (wire type 5, little-endian) — convenience for LoRaConfig field 14
  float32() {
    return this.fixed32().f32;
  }
  // String (length-delimited UTF-8)
  utf8() {
    return new TextDecoder().decode(this.bytes());
  }
}

// ── Decode a MeshPacket (field numbers from meshtastic.proto) ────────────-
// Returns a plain object with {from,to,id,channel,rxTime,rxSnr,rxRssi,hopLimit,
// portnum,payload,payloadBytes}. Encrypted packets (no decoded) → null portnum.
export function decodeMeshPacket(bytes) {
  const r = new ProtoReader(bytes);
  const pkt = {
    portnum: null,
    payload: null,
    payloadBytes: null,
    from: null, to: null, id: null, channel: null,
    rxTime: null, rxSnr: null, rxRssi: null,
    hopStart: null, viaMqtt: false, relayNode: null,
  };
  try {
    while (!r.eof) {
      const tag = r.readTag();
      if (!tag) break;
      const { field, wireType } = tag;
      if (field === 1 && wireType === 5) pkt.from = r.fixed32().u32;          // from
      else if (field === 2 && wireType === 5) pkt.to = r.fixed32().u32;        // to
      else if (field === 3) pkt.channel = r.varint();                          // channel
      else if (field === 4 && wireType === 2) {                                // decoded (Data)
        pkt._decoded = r.bytes();
      }
      else if (field === 5 && wireType === 2) { pkt.encrypted = true; r.skip(2); } // encrypted
      else if (field === 6 && wireType === 5) pkt.id = r.fixed32().u32;        // id
      else if (field === 7 && wireType === 5) pkt.rxTime = r.fixed32().u32;    // rx_time
      else if (field === 8 && wireType === 5) pkt.rxSnr = r.fixed32().f32;     // rx_snr (float)
      else if (field === 9) pkt.hopLimit = r.varint();                         // hop_limit
      else if (field === 12 && wireType === 0) { const v = r.varint(); pkt.rxRssi = v > 0x7fffffff ? v - 0x100000000 : v; } // rx_rssi (int32)
      else if (field === 14) pkt.viaMqtt = r.varint() !== 0;                   // via_mqtt
      else if (field === 21) pkt.transportMechanism = r.varint();               // transport_mechanism
      else if (field === 15) pkt.hopStart = r.varint();                        // hop_start
      // relay_node (proto field 19): the node that relayed this packet into
      // OUR radio — for a recon node, WHO passed the observed ping along. A
      // hop is proof of another observer (user model 2026-10-28).
      else if (field === 19 && wireType === 0) {
        const v = r.varint();
        pkt.relayNode = v > 0x7fffffff ? v - 0x100000000 : v;
      }
      else r.skip(wireType);
    }
    if (pkt._decoded) {
      const d = decodeData(pkt._decoded);
      pkt.portnum = d.portnum;
      pkt.requestId = d.requestId;
      pkt.replyId = d.replyId;
      pkt.emoji = d.emoji;
      // decodeData returns {portnum, payload} where payload is the raw bytes
      pkt.payloadBytes = d.payload;
      pkt.payload = d.payload ? decodePayloadMessage(d.portnum, d.payload) : null;
      // The ack payload is a Routing message: decode its error_reason (absent == NONE).
      if (d.portnum === PORTNUM.ROUTING_APP && d.payload) pkt.routingError = decodeRoutingError(d.payload);
    }
    delete pkt._decoded;
    delete pkt.encrypted;
  } catch (_e) {
    // partial/corrupt — return what we got
  }
  return pkt;
}

// Data message: field 1 = portnum (enum), field 2 = payload (bytes)
function decodeData(bytes) {
  const r = new ProtoReader(bytes);
  let portnum = null;
  let payload = null;
  let requestId = null;   // field 6 fixed32 — the ack carries the acked packet's id here
  let replyId = null;     // field 7 fixed32 — the message this one replies to / reacts to
  let emoji = 0;          // field 8 fixed32 — FLAG: payload is a reaction glyph
  try {
    while (!r.eof) {
      const tag = r.readTag();
      if (!tag) break;
      if (tag.field === 1) portnum = r.varint();
      else if (tag.field === 2 && tag.wireType === 2) { payload = r.bytes(); if (!payload.length) payload = null; }
      else if (tag.field === 6 && tag.wireType === 5) requestId = r.fixed32().u32;
      else if (tag.field === 7 && tag.wireType === 5) replyId = r.fixed32().u32;
      else if (tag.field === 8 && tag.wireType === 5) emoji = r.fixed32().u32;
      else r.skip(tag.wireType);
    }
  } catch (_e) {}
  return { portnum, payload, requestId, replyId, emoji };
}
// ── Implicit-ack classifier (design: WARD_MODE_DESIGN §0.1) ──────────────
// A relay of OUR OWN broadcast, heard back over LoRa, is the honest "the mesh
// relayed my ping" signal. True only when: from == our node (we're the original
// sender), id matches one of our pending survey broadcast ids, transport is a
// genuine LoRa value (1..4), and the packet did NOT come via MQTT. An
// MQTT/API/UDP/INTERNAL copy is NOT RF reachability and must never count.
export function isImplicitAckRelayPure(pkt, myNodeNum, pendingSurveyIds) {
  return !!(
    pkt && pkt.from != null && myNodeNum != null &&
    pkt.from === myNodeNum &&
    pkt.id != null && pendingSurveyIds && pendingSurveyIds.has(pkt.id) &&
    Number.isFinite(pkt.transportMechanism) &&
    pkt.transportMechanism >= 1 && pkt.transportMechanism <= 4 &&
    !pkt.viaMqtt
  );
}

// Routing message (the ack payload): field 3 = error_reason (Routing.Error varint)
// absent/NONE(0) = positive ack; non-zero = NAK. Field 1 = route (len-delim).
function decodeRoutingError(bytes) {
  if (!bytes) return null;
  const r = new ProtoReader(bytes);
  try {
    while (!r.eof) {
      const tag = r.readTag();
      if (!tag) break;
      if (tag.field === 3 && tag.wireType === 0) return r.varint();  // error_reason
      else r.skip(tag.wireType);
    }
  } catch (_e) {}
  return 0; // absent == NONE == positive ack
}

// Position payload (field 1 = latitude_i sfixed32 /1e7, 2 = longitude_i /1e7)
export function decodePosition(bytes) {
  const r = new ProtoReader(bytes);
  let lat = null, lon = null, alt = null, precisionBits = null;
  try {
    while (!r.eof) {
      const tag = r.readTag();
      if (!tag) break;
      if (tag.field === 1 && tag.wireType === 5) lat = r.fixed32().i32 / 1e7;
      else if (tag.field === 2 && tag.wireType === 5) lon = r.fixed32().i32 / 1e7;
      else if (tag.field === 3 && tag.wireType === 0) { const v = r.varint(); alt = v > 0x7fffffff ? v - 0x100000000 : v; }
      else if (tag.field === 23 && tag.wireType === 0) precisionBits = r.varint();
      else r.skip(tag.wireType);
    }
  } catch (_e) {}
  return { lat, lon, alt, precisionBits };
}

// NodeInfo payload: field 1 = num (uint32), 2 = user (User msg)
function decodeNodeInfo(bytes) {
  const r = new ProtoReader(bytes);
  let num = null;
  try {
    while (!r.eof) {
      const tag = r.readTag();
      if (!tag) break;
      if (tag.field === 1) num = r.varint();
      else r.skip(tag.wireType);
    }
  } catch (_e) {}
  return { num };
}

// Telemetry payload (PORTNUM.TELEMETRY_APP=67). Field 1 = time, 2 = deviceMetrics.
// DeviceMetrics: 1 battery_level(u32) 2 voltage(f32) 3 channel_utilization(f32)
//                4 air_util_tx(f32) 5 uptime_seconds(u32).
// channel_utilization is the signal the smart-ping gate / Tapback throttle use.
export function decodeTelemetry(bytes) {
  const r = new ProtoReader(bytes);
  const out = { time: null, batteryLevel: null, voltage: null,
                channelUtilization: null, airUtilTx: null, uptimeSeconds: null };
  try {
    while (!r.eof) {
      const tag = r.readTag();
      if (!tag) break;
      if (tag.field === 1 && tag.wireType === 5) { out.time = r.fixed32().u32; continue; }
      if (tag.field === 2 && tag.wireType === 2) {          // deviceMetrics submessage
        const dr = new ProtoReader(r.bytes());
        try {
          while (!dr.eof) {
            const t2 = dr.readTag();
            if (!t2) break;
            if (t2.field === 1 && t2.wireType === 0) out.batteryLevel = dr.varint();
            else if (t2.field === 2 && t2.wireType === 5) out.voltage = dr.fixed32().f32;
            else if (t2.field === 3 && t2.wireType === 5) out.channelUtilization = dr.fixed32().f32;
            else if (t2.field === 4 && t2.wireType === 5) out.airUtilTx = dr.fixed32().f32;
            else if (t2.field === 5 && t2.wireType === 0) out.uptimeSeconds = dr.varint();
            else dr.skip(t2.wireType);
          }
        } catch (_e) {}
        continue;
      }
      r.skip(tag.wireType);
    }
  } catch (_e) {}
  return out;
}

// Decode a typed payload based on its portnum into a plain object.
export function decodePayloadMessage(portnum, bytes) {
  if (bytes == null) return null;
  switch (portnum) {
    case PORTNUM.TEXT_MESSAGE_APP:
      // TEXT_MESSAGE_APP payload is raw UTF-8 text (the `0|lat|lon` /
      // `2|<guid>` wardriving contracts ride here). Without this case the
      // payload stayed null and reconForwardBody's TEXT branch could never
      // fire — the PWA forwarded no TEXT hearings at all, while the native
      // apps (full protobuf libs) did. Surface {text} so the recon forward
      // carries the packet's true id + rxRssi/rxSnr like POSITION does.
      return { text: new TextDecoder().decode(bytes) };
    case PORTNUM.POSITION_APP:
      return decodePosition(bytes);
    case PORTNUM.NODEINFO_APP:
      return decodeNodeInfo(bytes);
    case PORTNUM.TELEMETRY_APP:
      return decodeTelemetry(bytes);
    default:
      return null; // other payloads not decoded client-side
  }
}

// FromRadio decode: field 1=id, 2=packet(MeshPacket), 3=my_info, 4=node_info ─
export function decodeFromRadio(bytes) {
  const r = new ProtoReader(bytes);
  let id = null;
  let packetBytes = null, myInfoBytes = null, nodeInfoBytes = null, configBytes = null;
  let channel = null;          // {index, role, name, psk} when field 10 present
  let configCompleteId = null; // field 7 — config burst finished
  try {
    while (!r.eof) {
      const tag = r.readTag();
      if (!tag) break;
      if (tag.field === 1 && tag.wireType === 0) id = r.varint();
      else if (tag.field === 2 && tag.wireType === 2) packetBytes = r.bytes();
      else if (tag.field === 3 && tag.wireType === 2) myInfoBytes = r.bytes();
      else if (tag.field === 4 && tag.wireType === 2) nodeInfoBytes = r.bytes();
      else if (tag.field === 5 && tag.wireType === 2) configBytes = r.bytes(); // Config (contains LoRaConfig)
      else if (tag.field === 10 && tag.wireType === 2) channel = decodeChannel(r.bytes());
      else if (tag.field === 7 && tag.wireType === 0) configCompleteId = r.varint();
      else r.skip(tag.wireType);
    }
  } catch (_e) {}
  return { id, packetBytes, myInfoBytes, nodeInfoBytes, channel, configCompleteId, configBytes };
}

// FromRadio.config (field 5) → Config message → LoRaConfig. Wire-format field
// numbers verified against the installed meshtastic protobufs (2026-10-18):
//   Config         field 6 = lora (LoRaConfig)
//   LoRaConfig     field 1 = use_preset(bool), 2 = modem_preset(enum),
//                  7 = region(enum), 11 = channel_num(uint32),
//                  14 = override_frequency(float)
// Returns {usePreset, modemPreset, region, channelNum, overrideFrequencyHz} or
// null when the bytes don't parse.
export function decodeLoRaConfig(configBytes) {
  if (!configBytes) return null;
  const r = new ProtoReader(configBytes);
  let loraBytes = null;
  try {
    while (!r.eof) {
      const tag = r.readTag();
      if (!tag) break;
      if (tag.field === 6 && tag.wireType === 2) loraBytes = r.bytes();
      else r.skip(tag.wireType);
    }
  } catch (_e) { return null; }
  if (!loraBytes) return null;
  const l = new ProtoReader(loraBytes);
  const out = { usePreset: null, modemPreset: null, region: null, channelNum: null, overrideFrequencyHz: null };
  try {
    while (!l.eof) {
      const tag = l.readTag();
      if (!tag) break;
      if (tag.field === 1 && tag.wireType === 0) out.usePreset = !!l.varint();
      else if (tag.field === 2 && tag.wireType === 0) out.modemPreset = l.varint();
      else if (tag.field === 7 && tag.wireType === 0) out.region = l.varint();
      else if (tag.field === 11 && tag.wireType === 0) out.channelNum = l.varint();
      else if (tag.field === 14 && tag.wireType === 5) out.overrideFrequencyHz = l.float32();
      else l.skip(tag.wireType);
    }
  } catch (_e) { /* partial parse ok — fields we got are still informative */ }
  return out;
}

// ── LoRa-equivalence check (kanban t_f12805ab, 2026-10-18) ────────────
// The radio's LoRa settings need not be byte-identical to the server's ear —
// they must be EQUIVALENT enough to contribute to the same coverage map.
// Key rule: a configured value of 0 often stands in for the preset DEFAULT and
// must be computed to its meaningful value before comparing. E.g. on the
// LongFast preset, Frequency Slot 0 is equivalent to Frequency Slot 20.
export const LORA_REF = {
  region: 1,        // US
  modemPreset: 0,   // LONG_FAST
  channelNum: 20,   // effective LongFast frequency slot
  defaultChannelForPreset: { 0: 20 },   // preset LONG_FAST(0) default slot
  overrideFrequencyHz: null,            // no explicit frequency override
  usePreset: true,
};

// Normalise a channel_num for comparison: 0 means "use this preset's default".
export function effectiveChannelNum(actual, ref) {
  const def = (ref && ref.defaultChannelForPreset) || LORA_REF.defaultChannelForPreset;
  if (actual && actual.channelNum === 0 && actual.modemPreset != null && def[actual.modemPreset] != null) {
    return def[actual.modemPreset];
  }
  return actual ? actual.channelNum : null;
}

// Compare a radio's decoded LoRaConfig against a reference (default LORA_REF).
// Returns { equivalent: bool, mismatches: [reason...] }. UNSET region(0) is
// treated leniently as "probably default" (surfaced as a note via mismatches
// only when it conflicts), not a hard fail.
export function loraEquivalenceCheck(actual, ref) {
  ref = ref || LORA_REF;
  const mismatches = [];
  if (!actual) return { equivalent: false, mismatches: ["no LoRa config read from radio"] };
  // Absent modem_preset means the enum DEFAULT 0 = LONG_FAST (protobuf drops
  // default-valued fields on serialize), so treat null as LONG_FAST.
  const preset = (actual.modemPreset == null) ? 0 : actual.modemPreset;
  if (preset !== ref.modemPreset) {
    mismatches.push(`modem preset ${preset} != ${ref.modemPreset} (LONG_FAST)`);
  }
  // Region: US(1) reference. UNSET(0) is lenient (default); any OTHER explicit
  // region is a different RF band and a real mismatch.
  if (actual.region != null && actual.region !== 0 && actual.region !== ref.region) {
    mismatches.push(`region ${actual.region} != US(${ref.region})`);
  }
  const eff = effectiveChannelNum(actual, ref);
  if (eff != null && eff !== ref.channelNum) {
    mismatches.push(`frequency slot ${eff} != ${ref.channelNum} (LongFast default where 0==${ref.channelNum})`);
  }
  // override_frequency: set on one side but not the other is a real mismatch.
  const aOv = (actual.overrideFrequencyHz != null && Math.abs(actual.overrideFrequencyHz) >= 1e-6) ? actual.overrideFrequencyHz : null;
  const rOv = (ref.overrideFrequencyHz != null && Math.abs(ref.overrideFrequencyHz) >= 1e-6) ? ref.overrideFrequencyHz : null;
  if (Boolean(aOv) !== Boolean(rOv)) {
    mismatches.push(`frequency override ${aOv != null ? aOv.toFixed(3) : "unset"} != ref ${rOv != null ? rOv.toFixed(3) : "unset"}`);
  }
  return { equivalent: mismatches.length === 0, mismatches };
}

// ── Radio-settings alignment screen (read-only; NEVER writes) ──────────
// The app never auto-fixes a radio's LoRa or channel config (a config write
// reboots the node + could put the client's live location on a wrong band).
// Instead, once the node reports its settings, we VERIFY the radio is aligned
// with the wardriving mesh (region US, LONG_FAST, LongFast slot 20, no
// frequency override; a 'Wardriving' secondary channel with the shared PSK)
// and surface a SCREEN telling the user to fix any mismatch in the official
// Meshtastic app. Pure function → unit-testable without a radio.
export const WARD_CHANNEL_REF = {
  name: "Wardriving",
  pskHex: "c073baf3665ffabeba9c5765b912bbbe",
  roleSecondary: 2,           // SECONDARY
};

// Combine the LoRa equivalence + Wardriving-channel checks into one read-only
// verdict: { aligned: bool, issues: [ {area, ok, message} ] }. Absent/Wardriving
// channel and null LoRa config are reported as non-aligned (can't verify).
export function radioSettingsCheck(loraCfg, wardChannel, ref) {
  const lr = (ref && ref.lora) || LORA_REF;
  const wr = (ref && ref.channel) || WARD_CHANNEL_REF;
  const issues = [];
  const lv = loraEquivalenceCheck(loraCfg, lr);
  if (!lv.equivalent) {
    for (const m of lv.mismatches) issues.push({ area: "lora", ok: false, message: m });
  } else if (loraCfg) {
    issues.push({ area: "lora", ok: true, message: "LoRa aligned (US · LONG_FAST · slot 20 · no override)" });
  } else {
    issues.push({ area: "lora", ok: false, message: "no LoRa config read from radio yet" });
  }
  if (!wardChannel) {
    issues.push({ area: "channel", ok: false, message: `no '${wr.name}' channel reported by the node` });
  } else {
    const nameOk = wardChannel.name && String(wardChannel.name).toLowerCase() === String(wr.name).toLowerCase();
    const pskHex = wardChannel.psk ? wardChannel.psk.toLowerCase().replace(/^0x/, "") : null;
    const pskOk = !!pskHex && pskHex.replace(/^0x/, "") === String(wr.pskHex).toLowerCase();
    const roleOk = wardChannel.role === wr.roleSecondary;
    issues.push({ area: "channel", ok: true, message: `'${wr.name}' channel found` });
    if (!nameOk) issues.push({ area: "channel", ok: false, message: `channel name '${wardChannel.name}' != '${wr.name}'` });
    if (!pskOk) issues.push({ area: "channel", ok: false, message: `channel PSK ${pskHex ? "mismatch" : "missing/unknown"} (must match the wardriving mesh, set in Meshtastic app → Channels → PSK)` });
    if (!roleOk) issues.push({ area: "channel", ok: false, message: `channel role ${wardChannel.role} != SECONDARY(${wr.roleSecondary})` });
  }
  return { aligned: issues.every((i) => i.ok), issues };
}

// Human line summarizing a radio-settings verdict for the screen.
export function radioSettingsScreenText(verdict) {
  const bad = verdict.issues.filter((i) => !i.ok);
  if (verdict.aligned) {
    return "Your radio matches the wardriving mesh.";
  }
  const lines = bad.map((i) => "• " + i.message);
  return [
    "This radio's settings don't match the wardriving mesh.",
    "Set them in the official Meshtastic app (Settings → Radio):",
    ...lines,
    "Read-only check — the app will not change your radio.",
  ].join("\n");
}

// FromRadio.channel (field 10) → Channel message:
//   field 1 index, 2 settings(ChannelSettings), 3 role
//   ChannelSettings: field 3 name, field 2 psk
function decodeChannel(bytes) {
  const r = new ProtoReader(bytes);
  const c = { index: null, role: null, name: null, psk: null };
  try {
    while (!r.eof) {
      const tag = r.readTag();
      if (!tag) break;
      if (tag.field === 1 && tag.wireType === 0) c.index = r.varint();
      else if (tag.field === 3 && tag.wireType === 0) c.role = r.varint();
      else if (tag.field === 2 && tag.wireType === 2) {
        const s = new ProtoReader(r.bytes());
        while (!s.eof) {
          const st = s.readTag();
          if (!st) break;
          if (st.field === 3 && st.wireType === 2) c.name = s.utf8();
          else if (st.field === 2 && st.wireType === 2) {
            const p = s.bytes();
            c.psk = p.length ? [...p].map(b => b.toString(16).padStart(2, "0")).join("") : null;
          }
          else s.skip(st.wireType);
        }
      }
      else r.skip(tag.wireType);
    }
  } catch (_e) {}
  return c;
}

// MyNodeInfo: field 1 = my_node_num
export function decodeMyNodeInfo(bytes) {
  const r = new ProtoReader(bytes);
  try {
    while (!r.eof) {
      const tag = r.readTag();
      if (!tag) break;
      if (tag.field === 1 && tag.wireType === 0) return r.varint();
      else r.skip(tag.wireType);
    }
  } catch (_e) {}
  return null;
}

// ── ToRadio encode: field 3 = want_config_id (uint32) ────────────────────
export function encodeWantConfig(id) {
  // field 3, wiretype 0 = varint → tag = (3<<3)|0 = 24 = 0x18
  const bytes = [0x18];
  // varint id
  let v = id >>> 0;
  while (v >= 0x80) { bytes.push((v & 0x7f) | 0x80); v = Math.floor(v / 0x80); }
  bytes.push(v);
  return new Uint8Array(bytes);
}

// ── ToRadio / MeshPacket / Data encoders (want_ack position send) ───────
// Byte-level protobuf writers for sending a reliable position packet over
// LoRa ("cyan = client app saw the ack"). Field numbers verified against
// meshtastic/protobufs mesh.proto + portnums.proto (2026-09-07):
//   ToRadio.packet=1 (len)  MeshPacket.to=2(fixed32) decoded=4(len)
//   id=6(fixed32) want_ack=10(bool)  Data.portnum=1(varint) payload=2(len)
//   BROADCAST_NUM=0xFFFFFFFF  POSITION_APP=3
// Ack comes back as a ROUTING_APP(5) Data whose request_id==our MeshPacket.id.
function pvarint(v) {
  const out = [];
  let u = v >>> 0;
  while (u >= 0x80) { out.push((u & 0x7f) | 0x80); u = Math.floor(u / 0x80); }
  out.push(u);
  return out;
}
function pfixed32le(v) {
  const u = v >>> 0;
  return [u & 0xff, (u >>> 8) & 0xff, (u >>> 16) & 0xff, (u >>> 24) & 0xff];
}
// position payload (Data.payload): lat_i/lon_i = sfixed32 /1e7
export function encodePositionPayload(lat, lon) {
  return new Uint8Array([...pfixed32le(Math.round(lat * 1e7)), ...pfixed32le(Math.round(lon * 1e7))]);
}
// Data { portnum, payload }  ->  field1 varint, field2 len
export function encodeData(portnum, payloadBytes) {
  const p = [...pvarint(portnum)];
  const plen = [...pvarint(payloadBytes.length)];
  return new Uint8Array([0x08, ...p, 0x12, ...plen, ...payloadBytes]);
}
// MeshPacket { to:BROADCAST, decoded, id, want_ack } (from set by fw)
// OPTIONAL channel index (field 3): when given, the radio transmits on THAT
// configured channel instead of its primary/default. This is how the survey
// poll rides the PRIVATE Wardriving channel (so it never leaks onto the public
// default) — see sendPositionWithAck / app.js _surveyPing. Omitted => primary.
export function encodeMeshPacket(dataBytes, id, channelIndex) {
  const bytes = [0x15, ...pfixed32le(0xffffffff)];        // field2 to=BROADCAST
  if (Number.isFinite(channelIndex) && channelIndex >= 0) {
    // field3 channel (varint) — tag (3<<3)|0 = 0x18
    const v = channelIndex >>> 0;
    const vv = [];
    let n = v;
    while (n >= 0x80) { vv.push((n & 0x7F) | 0x80); n = Math.floor(n / 128); }
    vv.push(n);
    bytes.push(0x18, ...vv);
  }
  bytes.push(0x22);                                      // field4 decoded (len-delim)
  bytes.push(...pvarint(dataBytes.length));
  bytes.push(...dataBytes);
  bytes.push(0x35, ...pfixed32le(id));                    // field6 id (tag (6<<3)|5 = 0x35
  bytes.push(0x50, 0x01);                                // field10 want_ack=true
  return bytes;
}
// ToRadio { packet = MeshPacket }
export function encodeSendPositionPacket(lat, lon, id, channelIndex) {
  const data = encodeData(PORTNUM.POSITION_APP, encodePositionPayload(lat, lon));
  const mp = encodeMeshPacket(data, id, channelIndex);
  // ToRadio field1 = packet (len-delim)
  return new Uint8Array([0x0a, ...pvarint(mp.length), ...mp]);
}

// ── Human-readable position message (v104) ──────────────────────────
// Contract (agreed 2026-10-02): one TEXT_MESSAGE_APP per dot, riding the
// Wardriving channel, body = `0|lat|lon` (format version 0 | lat | lon).
// No WDRV prefix — the channel name + PSK imply wardriving. No node id —
// MeshPacket.from implies it. HUMAN-READABLE is non-negotiable so the driver
// + observer nodes can read each dot in any Meshtastic app.
// Optional 4th field (privacy, kanban t_861750f8, Gregory
// 2026-12-24): `0|lat|lon|<tok>` — a short ANONYMOUS token minted per radio
// session (NOT derived from node identity) so the server can correlate one
// session's pings without treating the on-air identity as the correlation
// key. Absent token => byte-identical v0 body. The v2 `2|<guid>` contract
// below is a SEPARATE interface and is untouched.
// Mint a session-anonymous token: 6 lowercase hex chars (3 random bytes via
// crypto.getRandomValues where available). Charset is a subset of the wire
// contract's [A-Za-z0-9_-] so a minted token always survives the server's
// anchored parser.
export function mintAnonToken() {
  const b = new Uint8Array(3);
  if (globalThis.crypto?.getRandomValues) globalThis.crypto.getRandomValues(b);
  else for (let i = 0; i < 3; i++) b[i] = (Math.random() * 256) | 0;
  return Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
}
export function formatPositionText(lat, lon, anonToken) {
  const base = `0|${Number(lat).toFixed(7)}|${Number(lon).toFixed(7)}`;
  if (!anonToken) return base;
  // Defensive sanitize: only wire-safe chars, capped at the server's 32-char
  // limit. A token that sanitizes to nothing degrades to the 3-field body
  // rather than emitting a body the server would reject wholesale.
  const tok = String(anonToken).replace(/[^A-Za-z0-9_-]/g, "").slice(0, 32);
  return tok ? `${base}|${tok}` : base;
}
// Build a ToRadio frame carrying the readable position as TEXT_MESSAGE_APP
// (portnum 1) on the given channel index (the Wardriving slot), with the
// working ToRadio field-1 wrapper + MeshPacket to/decoded/id/want_ack.
export function encodeSendTextPacket(lat, lon, id, channelIndex, anonToken) {
  const body = new TextEncoder().encode(formatPositionText(lat, lon, anonToken));
  const data = encodeData(PORTNUM.TEXT_MESSAGE_APP, body);
  const mp = encodeMeshPacket(data, id, channelIndex);
  return new Uint8Array([0x0a, ...pvarint(mp.length), ...mp]);
}

// ── GUID privacy contract (v2, board t_db1a19b3, Gregory 2026-11-28) ────
// The v0 body above puts PLAIN COORDINATES on the air: anyone holding the
// Wardriving channel key reads every dot's position. v2 sends only
// `2|<guid>` — an opaque per-dot id minted here — while guid -> coords rides
// the INTERNET path only (/api/dots registration + /api/report). On-air bytes
// carry no '.' at all: a coordinate cannot appear in a v2 body by construction.
// v0 stays supported forever (versioned-interface rule); the server parses
// both shapes keyed on the leading version token.
export const GUID_BODY_PREFIX = "2|";
export const SURVEY_CONTRACT_V = (() => {
  try { return (new URL(location.href)).searchParams.get("survey_contract") || "2"; }
  catch { return "2"; }
})();
export function mintSurveyGuid() {
  if (globalThis.crypto?.randomUUID) return globalThis.crypto.randomUUID().replace(/-/g, "");
  let s = "";
  const b = new Uint8Array(16);
  if (globalThis.crypto?.getRandomValues) globalThis.crypto.getRandomValues(b);
  else for (let i = 0; i < 16; i++) b[i] = (Math.random() * 256) | 0;
  for (const x of b) s += x.toString(16).padStart(2, "0");
  return s;
}
export function formatPositionGuid(guid) {
  return GUID_BODY_PREFIX + String(guid || "").slice(0, 64);
}
// Build a ToRadio TEXT_MESSAGE_APP frame carrying the v2 guid body. Same
// ToRadio field-1 wrapper + want_ack flow as the v0 text sender so implicit
// acks keep turning dots cyan unchanged.
export function encodeSendGuidTextPacket(guid, id, channelIndex) {
  const body = new TextEncoder().encode(formatPositionGuid(guid));
  const data = encodeData(PORTNUM.TEXT_MESSAGE_APP, body);
  const mp = encodeMeshPacket(data, id, channelIndex);
  return new Uint8Array([0x0a, ...pvarint(mp.length), ...mp]);
}

// ── Location TX guard (PRIMARY-LEAK block, incident 🍳 568772415 2026-10-19) ──
// A survey poll whose channel resolves to null/0 is transmitted by the radio on
// its PRIMARY (public default) channel — that leaked a new user's live location
// onto LongFast (journal 2026-10-19T15:25:34 send-text-pos ch=-). Location data
// must NEVER ride outside the private Wardriving secondary, so BOTH position
// senders below refuse to transmit unless the channel index is a valid
// secondary (>= 1). Rejections carry name=WARD_CHANNEL_MISSING so the app can
// surface the "missing channel config" notification instead of silently leaking.
// (Reactions/text chat are NOT location data and are NOT guarded here.)
export const WARD_CHANNEL_MISSING = "WARD_CHANNEL_MISSING";
export function locationSendDecision({ configComplete, channelIndex } = {}) {
  const ch = Number(channelIndex);
  if (Number.isFinite(ch) && ch >= 1) return { ok: true, channelIndex: ch };
  const reason = configComplete ? "wardriving-channel-missing" : "config-incomplete";
  return { ok: false, blocked: true, reason };
}

// ── Tapback reaction (observer transmits the SERVER-CHOSEN glyph) ───────
// Data { portnum: TEXT_MESSAGE_APP(1), payload: glyph, reply_id, emoji:1 }.
// Proto tags verified vs meshtastic/protobufs (2026-10-05): field1 varint
// (0x08), field2 len-delim (0x12), field7 reply_id fixed32 (0x3d),
// field8 emoji fixed32 (0x45). The observer NEVER chooses the glyph — it
// only ever transmits what the server's /api/report + WS direction told it.
export function encodeReactionData(glyph, replyId) {
  const payload = new TextEncoder().encode(glyph);
  const out = [0x08, 0x01, 0x12, ...pvarint(payload.length), ...payload];
  out.push(0x3d, ...pfixed32le(replyId >>> 0));      // reply_id
  out.push(0x45, ...pfixed32le(1));                     // emoji=1 (flag)
  return new Uint8Array(out);
}
export function encodeSendReactionPacket(glyph, replyId, id, channelIndex) {
  const data = encodeReactionData(glyph, replyId);
  const mp = encodeMeshPacket(data, id, channelIndex);
  return new Uint8Array([0x0a, ...pvarint(mp.length), ...mp]);
}

// ── Serial framing ───────────────────────────────────────────────────────
const MAGIC_A = 0x94, MAGIC_B = 0xc3;

// Split a byte stream into framed packets: [0x94 0xC3 msb lsb payload...]
export function frameParser(onPacket, onDebug) {
  let buf = new Uint8Array([]);
  return {
    push(chunk) {
      buf = new Uint8Array([...buf, ...chunk]);
      let exhausted = false;
      while (buf.length > 0 && !exhausted) {
        // find magic
        let idx = -1;
        for (let i = 0; i < buf.length - 1; i++) {
          if (buf[i] === MAGIC_A && buf[i + 1] === MAGIC_B) { idx = i; break; }
        }
        if (idx === -1) { // no magic → drop (debug text / noise)
          buf = new Uint8Array([]);
          break;
        }
        // anything before magic = debug text
        if (idx > 0 && onDebug) {
          onDebug(new TextDecoder().decode(buf.subarray(0, idx)));
        }
        buf = buf.subarray(idx);
        if (buf.length < 4) { exhausted = true; break; }
        const msb = buf[2], lsb = buf[3];
        const len = (msb << 8) | lsb;
        if (buf.length < 4 + len) { exhausted = true; break; } // wait for rest
        const packet = buf.subarray(4, 4 + len);
        buf = buf.subarray(4 + len);
        onPacket(packet);
      }
    },
  };
}

// The serial framing uses `frameParser` (above) directly on the RAW
// port.readable stream, mirroring client.meshtastic.org's framing — but
// WITHOUT pipeThrough(), which would lock port.readable (see connectSerial).

// ── The client (adaptive transport) ───────────────────────────────────────
export function createRadioClient() {
  let transport = null;      // 'serial' | 'ble'
  let reader = null;
  let parser = null;
  let connected = false;
  let wantConfigId = (Math.floor(Math.random() * 0xffffffff)) >>> 0;
  const remote = {
    port: null,
    device: null,
    isSerial: false,
    isBLE: false,
    // Cached GATT handles (resolved once at connect). The official Meshtastic
    // web transport caches the ToRadio characteristic and never re-acquires it
    // per write — re-running getPrimaryService/getCharacteristic on every send
    // collides with the FromRadio read pump on Android (GATT op failed).
    gatt: null,
    toRadioChar: null,
    fromRadioChar: null,
    fromNumChar: null,
  };

  const state = {
    onPacket: null,   // fn({portnum, from, to, rssi, snr, hops, position, ...})
    onStatus: null,   // fn('connecting'|'connected'|'disconnected'|'error', err?)
    onMyInfo: null,   // fn(myNodeNum)
    onLoRaConfig: null, // fn(cfg) — LoRaConfig read from the radio's config burst
    onChannel: null,  // fn({index, role, name, psk}) — a channel seen from the node
    onAck: null,    // fn({requestId, positive, error, pkt}) — ack/NAK for a sent packet
    onHeard: null,  // fn({count, at}) — client radio heard a packet (any channel)
    onImplicitAck: null, // fn({requestId, pkt}) — heard a LoRa relay of our own broadcast
  };

  // ── GATT op serialization ──────────────────────────────────────────
  // Android Chrome rejects a SECOND GATT operation while one is in flight
  // ("GATT operation failed for unknown reason."). Our FromRadio read pump
  // (readValue) and a ToRadio write can overlap → the write fails and nothing
  // transmits. The official Meshtastic web transport avoids this: writes go
  // through a serialized WritableStream and it caches the characteristic.
  // Funnel EVERY GATT read+write through one FIFO chain so they never overlap.
  let _gattChain = Promise.resolve();
  function gattOp(fn) {
    const run = _gattChain.then(fn, fn);      // run even if the previous op failed
    _gattChain = run.then(() => {}, () => {}); // keep the chain alive on rejection
    return run;
  }
  // Normalize to a plain ArrayBuffer when the view doesn't span the whole
  // buffer — matches the official transport's toArrayBuffer() (some Android
  // builds reject subarray-backed BufferSource in writeValue).
  function toArrayBuffer(u8) {
    if (u8.buffer instanceof ArrayBuffer && u8.byteOffset === 0 && u8.byteLength === u8.buffer.byteLength) {
      return u8.buffer;
    }
    return u8.slice().buffer;
  }

  // The connected node's own node_num, from MyNodeInfo field 1. Used by the
  // app to attribute reports to the real radio node instead of a placeholder.
  let myNodeNum = null;
  // Session-anonymous token (privacy, kanban t_861750f8,
  // Gregory 2026-12-24): minted fresh on every connect() — NOT derived from
  // node identity — and carried as the optional 4th field of the v0/v1 survey
  // body (`0|lat|lon|<tok>`) so the server can correlate one session's pings
  // without treating the on-air identity as the correlation key. Cleared on
  // disconnect(); a BLE GATT reconnect to the SAME device keeps it (same
  // session), a fresh connect() always mints a new one.
  let anonToken = null;
  // Channels the node reported during the config handshake (FromRadio field 10).
  // Keyed by index; lets the app detect an already-provisioned Wardriving channel.
  const channels = new Map();
  let configComplete = false;   // true once the node signals config-complete
  // Decoded LoRaConfig from the config burst (FromRadio field 5 → Config → lora).
  // Null until the node reports it; drives the provisioning-time LoRa-equivalence
  // verdict (detect+warn, kanban t_f12805ab). Never auto-fixes.
  let loraConfig = null;
  // ── Acks / heard-traffic (cyan/purple confirmation) ────────────────
  // The app can request a reliable send; we remember its id+position so an
  // incoming ROUTING_APP ack (request_id matching) can be matched back to it.
  // Union on all acked ids (an id is only ever sent once per session).
  const ackedIds = new Set();          // MeshPacket.id we got a positive ack for
  const nackedIds = new Set();         // ids we got a NAK for
  let heardCount = 0;                  // packets the client's radio received (any ch)
  // Unique MeshPacket.ids of broadcast survey pings we have sent that have NOT
  // yet been implicitly acked. A relay of OUR OWN broadcast heard back over
  // LoRa (from == myNodeNum, id in this set) is the implicit ack for that ping.
  const pendingSurveyIds = new Set();
  // LoRa transport values (MeshPacket.transport_mechanism): 1..4. Anything
  // else (INTERNAL=0, MQTT=5, MULTICAST_UDP=6, API=7) is NOT a genuine RF
  // relay of our broadcast and must never count as an implied ack.
  // used in handleAckOrHeard and exported for testing.
  function isLoRaTransport(mech) {
    return Number.isFinite(mech) && mech >= 1 && mech <= 4;
  }
  function isImplicitAckRelay(pkt) {
    return isImplicitAckRelayPure(pkt, myNodeNum, pendingSurveyIds);
  }
  function handleAckOrHeard(pkt) {
    // Implicit ack first: a relay of OUR OWN broadcast (from == ours, LoRa)
    // heard back is the honest "the mesh relayed me" signal — surface it to the
    // app so it can mark THE matching survey dot cyan. Must run BEFORE the
    // onHeard filter (that filter drops from==myNodeNum as "uninteresting echo").
    if (isImplicitAckRelay(pkt)) {
      if (state.onImplicitAck) state.onImplicitAck({ requestId: pkt.id, pkt });
    }
    // Any decoded packet the radio received (that isn't our own just-sent echo)
    // counts as "client node heard traffic on the mesh at this moment".
    // Filter: ignore our own transmissions (from == myNodeNum) and the config burst.
    if (pkt && pkt.from != null && pkt.from !== myNodeNum && pkt.portnum != null) {
      heardCount++;
      if (state.onHeard) state.onHeard({ count: heardCount, at: pkt, });
    }
    // An ack/NAK is a ROUTING_APP packet whose request_id == the id we sent.
    if (pkt && pkt.portnum === PORTNUM.ROUTING_APP && pkt.requestId != null && ackedIds.has(pkt.requestId)) {
      // Already handled this id.
      return;
    }
    if (pkt && pkt.portnum === PORTNUM.ROUTING_APP && pkt.requestId != null) {
      const err = pkt.routingError;   // null if Routing missing, else error_reason
      const positive = (err == null || err === 0);
      if (positive) ackedIds.add(pkt.requestId);
      else nackedIds.add(pkt.requestId);
      if (state.onAck) state.onAck({ requestId: pkt.requestId, positive, error: err, pkt });
    }
  }
  function onMyInfoReceived(num) {
    clientLog("my-info-set", `${num} (0x${(num>>>0).toString(16)})`);
    if (Number.isFinite(num) && num > 0) myNodeNum = num >>> 0;
    if (state.onMyInfo) state.onMyInfo(myNodeNum);
  }

  // Channel ingestion: called by BOTH the serial and BLE decode paths so a
  // channel reported during the config handshake is stored (for
  // hasChannel/channelIndexByName) AND surfaced to the app. Single source of
  // truth so the unit test can drive channelIndexByName through it.
  function registerChannel(c) {
    if (!c || c.index == null) return;
    channels.set(Number(c.index), c);
    clientLog("channel", `${c.index} ${c.role || ""} name=${c.name || ""} psk=${pskFingerprint(c.psk)}`);
    if (state.onChannel) state.onChannel(c);
  }
  // LoRa config ingestion: called by BOTH the serial and BLE decode paths so a
  // Config burst's LoRaConfig is stored (for the equivalence verdict) AND
  // surfaced once. Fires state.onLoRaConfig with the coded settings.
  function registerLoRaConfig(cfg) {
    if (!cfg) return;
    loraConfig = cfg;
    clientLog("lora-config", `preset=${cfg.modemPreset} region=${cfg.region} slot=${cfg.channelNum} ovf=${cfg.overrideFrequencyHz != null ? cfg.overrideFrequencyHz.toFixed(3) : "none"}`);
    if (state.onLoRaConfig) state.onLoRaConfig(cfg);
  }
  // Short, non-secret fingerprint of a channel PSK (length + first 4 bytes hex)
  // so provisioning mismatches are visible in the journal without logging keys.
  function pskFingerprint(psk) {
    try {
      if (psk == null) return "none";
      let bytes = null;
      if (typeof psk === "string") {
        const s = psk.trim();
        if (s.length && /^[0-9a-fA-F]+$/.test(s) && s.length % 2 === 0) {
          bytes = new Uint8Array(s.length / 2);
          for (let i = 0; i < bytes.length; i++) bytes[i] = parseInt(s.substr(i * 2, 2), 16);
        } else {
          try {
            const bin = atob(s);
            bytes = new Uint8Array(bin.length);
            for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
          } catch (_e) { bytes = null; }
        }
      } else {
        bytes = new Uint8Array(psk);
      }
      if (!bytes) return "str:" + String(psk).slice(0, 8);
      return `${bytes.length}b:${Array.from(bytes.slice(0, 4)).map((x) => x.toString(16).padStart(2, "0")).join("")}`;
    } catch (_e) { return "?"; }
  }

  function setStatus(s, err) { if (state.onStatus) state.onStatus(s, err); }

  function handlePacketFromRadio(decoded) {
    if (!decoded.packetBytes) return;
    const pkt = decodeMeshPacket(decoded.packetBytes);
    if (!state.onPacket) return;
    let position = null;
    if (pkt.portnum === PORTNUM.POSITION_APP && pkt.payloadBytes) {
      position = decodePosition(pkt.payloadBytes);
      pkt.position = position;
    }
    if (pkt.portnum === PORTNUM.TELEMETRY_APP && pkt.payloadBytes) {
      pkt.telemetry = decodeTelemetry(pkt.payloadBytes);
      if (state.onTelemetry) state.onTelemetry(pkt.telemetry, pkt);
    }
    // hops = hopStart - hopLimit (meshtastic convention)
    if (pkt.hopStart != null && pkt.hopLimit != null) {
      pkt.hops = pkt.hopStart - pkt.hopLimit;
    }
    handleAckOrHeard(pkt);
    state.onPacket(pkt);
  }

  // ── Serial ──
  async function connectSerial(existingPort) {
    clientLog("connect-start", "serial");
    // Reuse a cached SerialPort on background-recovery (resume()) so we don't
    // re-show the browser's port chooser; a fresh connect passes none and the
    // chooser is required to satisfy the initial user gesture.
    const port = existingPort || await navigator.serial.requestPort();
    await port.open({ baudRate: 115200 });
    remote.port = port;
    remote.isSerial = true;
    transport = "serial";
    clientLog("port-opened", "baud=115200");
    // Fresh connect — clear the old attributed node so an earlier connect's
    // identity isn't carried into a new session (and thus stale).
    myNodeNum = null;
    // wire up writable (ToRadio) + readable (FromRadio) via framing.
    // Keep the lock handles on `remote` so disconnect() can release them
    // before port.close() — without a release, close() fails with
    // "The port is already open" and the port can't be reconnected.
    const writer = port.writable.getWriter();
    remote.serialWriter = writer;

    // Consume the byte stream through a TransformStream, exactly like
    // client.meshtastic.org (meshtastic/web transport-web-serial) does —
    // port.readable.pipeThrough(fromDeviceStream()). The previous manual
    // reader+frameParser path received zero bytes; the official pattern is
    // the proven read path. Note: pipeThrough() locks port.readable, so we
    // must NOT also call port.readable.getReader() here (one reader only);
    // remote.serialReader is set to the transformed reader for cleanup.
    const decodeFrame = (packet) => {
      try {
        const decoded = decodeFromRadio(packet);
        clientLog("frame", `len=${packet.length} hasMyInfo=${!!decoded.myInfoBytes} hasPacket=${!!decoded.packetBytes} hasCh=${!!decoded.channel}`);
        if (decoded.channel) {
          registerChannel(decoded.channel);
        }
        if (decoded.configBytes) {
          registerLoRaConfig(decodeLoRaConfig(decoded.configBytes));
        }
        if (decoded.configCompleteId != null) configComplete = true;
        if (state.onMyInfo && decoded.myInfoBytes) {
          const num = decodeMyNodeInfo(decoded.myInfoBytes);
          clientLog("my-info-decode", `bytes=${[...(decoded.myInfoBytes||[])].length} num=${num} ($${num ? (num>>>0).toString(16) : 'none'})`);
          if (num) onMyInfoReceived(num);
        }
        handlePacketFromRadio(decoded);
      } catch (e) { clientLog("frame-error", String(e && e.message || e)); }
    };
    // Read the serial stream DIRECTLY off port.readable (no pipeThrough).
    // pipeThrough() locks port.readable at its source, and only releasing the
    // RAW port.readable reader frees the port for close(). The previous
    // implementation kept the transformed (piped) reader, so port.close() threw
    // "port is already open" and Chrome kept /dev/ttyACM0 claimed forever.
    const parser = frameParser(decodeFrame, (d) => {});
    const write = (bytes) => {
      // Must frame ToRadio payloads for the serial protocol: [0x94 0xC3
      // len-msb len-lsb payload]. Without the frame header the device can't
      // parse the request (e.g. want_config), so it never replies with
      // FromRadio.my_info -> the browser's myNodeNum stays null -> 0xDEADBEEF.
      const framed = new Uint8Array(4 + bytes.length);
      framed[0] = MAGIC_A; framed[1] = MAGIC_B;
      framed[2] = (bytes.length >> 8) & 0xFF;
      framed[3] = bytes.length & 0xFF;
      framed.set(bytes, 4);
      return writer.write(framed);
    };
    // request config so the device starts emitting my_info + node_info.
    // Build the framed bytes up front (for logging), WRITE them from inside
    // the read loop so the reader is actively consuming before the burst.
    const wc = encodeWantConfig(wantConfigId);
    clientLog("want-config", `id=${wantConfigId} framed=${[...wc].length+4}bytes ${[...wc].map(b=>b.toString(16).padStart(2,"0")).join("")}`);

    // Read loop over the RAW port.readable stream; push chunks through the
    // frame parser (which buffers partial frames + drops debug text).
    let readLoopErr = null;
    const reader = port.readable.getReader();
    remote.serialReader = reader;  // RAW reader — releasing it frees the port
    (async () => {
      let chunkIdx = 0;
      let sentWant = false;
      try {
        for (;;) {
          if (!sentWant) {
            sentWant = true;
            // Await the write so we can log whether the node accepted the
            // bytes (resolves when the writable stream acknowledges the chunk).
            write(wc).then(
              () => clientLog("want-config-written", "ok"),
              (e) => clientLog("want-config-error", String(e && e.message || e)),
            );
          }
          const { value, done } = await reader.read();
          if (done) break;
          chunkIdx++;
          if (value && value.length) {
            const first = [...value.subarray(0,4)].map(b => b.toString(16).padStart(2,"0")).join("");
            clientLog("read-packet", `#${chunkIdx} len=${value.length} head=${first}`);
            // feed the raw chunk to the frame parser → decodeFrame per packet
            parser.push(value);
          } else {
            clientLog("read-empty", `#${chunkIdx} len=0`);
          }
        }
      } catch (e) {
        readLoopErr = e;
        clientLog("read-error", String(e && e.message || e));
      } finally {
        try { reader.releaseLock(); } catch (_ee) {}
      }
    })();
    // Listening heartbeat: if the read loop is alive but got no bytes in 2.5s,
    // log it — distinguishes "loop idle/no data" from "loop not running".
    setTimeout(() => {
      if (connected && !readLoopErr) clientLog("read-listening", `chunks=${(()=>{try{return window.__radCk||0}catch(_e){return 0}})()} awaitsPending`);
    }, 2500);
    connected = true;
    // Re-request the config burst once after a settle (my_info refill).
    setTimeout(() => {
      if (connected) write(encodeWantConfig(wantConfigId)).catch(() => {});
    }, 400);
  }

  // ── BLE ──
  const BLE = {
    ServiceUuid: "6ba1b218-15a8-461f-9fa8-5dcae273eafd",
    ToRadioUuid: "f75c76d2-129e-4dad-a1dd-7866124401e7",
    FromRadioUuid: "2c55e69e-4993-11ed-b878-0242ac120002",
    FromNumUuid: "ed9da18c-a800-4f66-a670-aa7547e34453",
  };

  // Auto-reconnect gate (t_ced230b2): persisted "wardriving-autoreconnect"
  // JSON {enabled}. Absent/corrupt => ON (existing installs keep today's
  // behavior). Read FRESH at every reconnect entry point (connectBLE's silent
  // path, reconnect(), resume()) — never cached at toggle-click time, so a
  // persisted OFF survives reload and actually suppresses auto-reconnect.
  function autoReconnectEnabled() {
    try {
      const raw = localStorage.getItem("wardriving-autoreconnect");
      if (!raw) return true;
      const saved = JSON.parse(raw);
      return saved && typeof saved.enabled === "boolean" ? saved.enabled : true;
    } catch (_e) { return true; }
  }

  async function connectBLE() {
    // Prefer an already-granted device: getDevices() returns every radios this
    // origin has permission to use WITHOUT the chooser/pairing prompt. This is
    // the key to "pair once, then silently reconnect after every build" — we
    // only call requestDevice() (which re-shows the picker) when NO granted
    // device is available yet. Pick the most recently used one if several.
    // Auto-reconnect OFF: skip the silent getDevices() path entirely so a
    // manual Connect radio always shows the picker (no silent re-attach).
    let device = null;
    if (autoReconnectEnabled() && navigator.bluetooth && typeof navigator.bluetooth.getDevices === "function") {
      try {
        const granted = await navigator.bluetooth.getDevices();
        const lastId = localStorage.getItem("wd-bt-device");
        const ok = granted.filter((d) =>
          lastId ? d.id === lastId : true);
        device = ok.length ? ok[0] : granted[0] || null;
      } catch (_e) { device = null; }
    }
    // A granted device can go stale ("Bluetooth Device is no longer in range or
    // was removed") — the OS keeps the grant but the link is dead. Probe it, and
    // on failure fall back to the picker so the operator can re-pair ONCE; the
    // refreshed grant lets future page-loads silently reconnect again.
    if (device) {
      try { await device.gatt.connect(); }
      catch (e) { clientLog("ble-granted-stale", (e && e.message) || String(e)); device = null; }
    }
    if (!device) {
      device = await navigator.bluetooth.requestDevice({
        filters: [{ services: [BLE.ServiceUuid] }],
      });
    }
    // Remember which device this origin has rights to, so next page-load can
    // reconnect via getDevices() with no prompt.
    try { localStorage.setItem("wd-bt-device", device.id); } catch (_e) {}
    const gatt = device.gatt.connected ? device.gatt : await device.gatt.connect();
    const service = await gatt.getPrimaryService(BLE.ServiceUuid);
    const toRadio = await service.getCharacteristic(BLE.ToRadioUuid);
    const fromRadio = await service.getCharacteristic(BLE.FromRadioUuid);
    const fromNum = await service.getCharacteristic(BLE.FromNumUuid);

    remote.device = device;
    remote.isBLE = true;
    remote.gatt = gatt;
    remote.toRadioChar = toRadio;
    remote.fromRadioChar = fromRadio;
    remote.fromNumChar = fromNum;
    transport = "ble";

    const write = (bytes) => gattOp(() => toRadio.writeValue(toArrayBuffer(bytes)));

    // Decode a single FromRadio frame. Handles channel, config-complete,
    // MyNodeInfo (→ myNodeNum) and forwarded packets.
    const handleFrame = async (value) => {
      if (value.byteLength === 0) return false;      // no more queued
      const raw = new Uint8Array(value.buffer);
      try {
        const decoded = decodeFromRadio(raw);
        if (decoded.channel) {
          registerChannel(decoded.channel);
        }
        if (decoded.configBytes) {
          registerLoRaConfig(decodeLoRaConfig(decoded.configBytes));
        }
        if (decoded.configCompleteId != null) configComplete = true;
        if (state.onMyInfo && decoded.myInfoBytes) {
          const num = decodeMyNodeInfo(decoded.myInfoBytes);
          if (num) onMyInfoReceived(num);
        }
        handlePacketFromRadio(decoded);
      } catch (_e) {}
      return true;
    };

    // The official Meshtastic radio DELAYS its FromNum notify by ~100ms expecting
    // the client to actively pull FromRadio. So we poll FromRadio directly.
    // BOUNDED: read up to MAX_PER_PUMP frames per interval then yield (never an
    // unbounded while-loop against a GATT read, which previously crashed the
    // renderer). The FromNum handler stays as a fast wake-up when it does fire.
    const MAX_PER_PUMP = 25;
    let reading = false;
    const readPump = async () => {
      if (reading || !connected) return;
      reading = true;
      try {
        for (let i = 0; i < MAX_PER_PUMP; i++) {
          const value = await gattOp(() => fromRadio.readValue());
          const had = await handleFrame(value);
          if (!had) break;                          // empty → drained for now
        }
      } catch (_e) {}
      finally { reading = false; }
    };

    fromNum.addEventListener("characteristicvaluechanged", () => { readPump(); });
    await fromNum.startNotifications();

    write(encodeWantConfig(wantConfigId)).catch(() => {});
    connected = true;
    // First pump a beat after connected (radio may still be waking); then poll.
    setTimeout(() => { if (connected) readPump().catch(() => {}); }, 120);
    const pollTimer = setInterval(() => { if (connected) readPump().catch(() => {}); }, 800);
  }

  return {
    get isConnected() { return connected; },
    get transport() { return transport; },
    get configId() { return wantConfigId; },
    get myNodeNum() { return myNodeNum; },   // connected radio's own node_num (or null)
    get anonToken() { return anonToken; },   // session-anon token for survey pings (t_861750f8)
    set onPacket(fn) { state.onPacket = fn; },
    set onStatus(fn) { state.onStatus = fn; },
    set onMyInfo(fn) { state.onMyInfo = fn; },
    set onChannel(fn) { state.onChannel = fn; },
    set onAck(fn) { state.onAck = fn; },
    set onHeard(fn) { state.onHeard = fn; },
    set onImplicitAck(fn) { state.onImplicitAck = fn; },
    // Expose the channel-ingestion helper so the config-handshake decoder
    // (serial + BLE) and the unit tests share the SAME path into the channel
    // map that hasChannel/channelIndexByName read.
    registerChannel,
    get heardCount() { return heardCount; },

    /** True once the node's config/channel burst has fully arrived. */
    get configComplete() { return configComplete; },

    /** Decoded LoRaConfig from the config burst, or null before it arrives. */
    get loraConfig() { return loraConfig; },

    /** True if any channel reported by the node matches `name` (case-insensitive). */
    hasChannel(name) {
      if (!name) return false;
      const want = String(name).toLowerCase();
      for (const c of channels.values()) {
        if (c.name && String(c.name).toLowerCase() === want) return true;
      }
      return false;
    },
    /** Index (slot) of the named channel, or null if absent. The survey poll
     *  passes this to sendPositionWithAck so the ping rides the PRIVATE
     *  Wardriving channel instead of the node's primary/default. */
    channelIndexByName(name) {
      if (!name) return null;
      const want = String(name).toLowerCase();
      for (const [ix, c] of channels.entries()) {
        if (c.name && String(c.name).toLowerCase() === want && Number.isFinite(ix)) {
          return Number(ix);
        }
      }
      return null;
    },
    /** Admin channel index per the Meshtastic admin protocol: a channel named
     *  "admin", else 0 (primary). Mirrors meshtastic-python _getAdminChannelIndex
     *  so provisioning routes its SetChannel admin packet on the ADMIN channel,
     *  not on the target secondary slot. */
    adminChannelIndex() {
      const admin = Number(this.channelIndexByName("admin"));
      return Number.isFinite(admin) && admin >= 0 ? admin : 0;
    },
    /** List of channel names reported by the node. */
    channelNames() {
      return [...channels.values()].map(c => c.name).filter(Boolean);
    },
    /**
     * Lowest free secondary slot index (1..7), or null if all are active.
     * A slot is "used" when a channel with an active role (PRIMARY or SECONDARY)
     * was reported there during the config handshake; DISABLED or absent slots
     * are free. Pass the result to provisionWardrivingCmd() so SetChannel writes
     * the intended slot instead of silently overwriting a configured channel.
     * NB: actives must stay consecutive — a gap means an earlier free slot, so
     * we always return the lowest available, which also preserves order.
     */
    nextFreeSecondaryChannel() {
      const used = [];
      for (const c of channels.values()) {
        if (c.index != null && (c.role === 1 || c.role === 2)) used.push(c.index); // PRIMARY=1, SECONDARY=2
      }
      return freeSecondarySlot(used);
    },
    /** Detailed channel list (index, role, name, psk, precision) reported by node. */
    channelDetails() {
      return [...channels.entries()].map(([ix, c]) => ({
        index: ix, role: c.role, name: c.name,
        psk: c.psk ? `${c.psk.slice(0, 8)}…(${c.psk.length}B)` : null,
        hasPsk: !!(c.psk && c.psk.length),
        precision: c.precision,
      }));
    },

    /** The decoded Wardriving channel (full name/psk/role/precision), or null
     *  when the node reported no channel by that name. Used read-only by the
     *  radio-settings alignment screen (never to write). */
    wardrivingChannelSettings() {
      for (const c of channels.values()) {
        if (c.name && String(c.name).toLowerCase() === "wardriving") {
          return { index: c.index, role: c.role, name: c.name, psk: c.psk || null, precision: c.precision };
        }
      }
      return null;
    },

    /**
     * Connect to a paired node.
     * @param {string} [preferred] 'serial' | 'ble' | 'auto' (default auto).
     *   NB: desktop Chrome exposes Web Bluetooth too, so 'auto' preferring BLE
     *   is WRONG for a USB node — let the caller/UI pass an explicit preference.
     */
    async connect(preferred) {
      if (connected) return;
      setStatus("connecting");
      channels.clear();   // fresh session: re-learn channels from config handshake
      configComplete = false;
      anonToken = mintAnonToken();   // fresh session => fresh anon token (t_861750f8)
      const want = preferred || "auto";
      try {
        if (want === "ble" && hasBluetooth()) {
          await connectBLE();
        } else if (want === "serial" && hasSerial()) {
          await connectSerial();
        } else if (want === "auto") {
          // auto: prefer Serial on desktop (USB), BLE on mobile/handheld.
          const isMobile = /Android|iPhone|iPad|iPod|Mobile/i.test(
            (typeof navigator !== "undefined" && navigator.userAgent) || "");
          if (!isMobile && hasSerial()) await connectSerial();
          else if (hasBluetooth()) await connectBLE();
          else if (hasSerial()) await connectSerial();
          else throw new Error("No Web Bluetooth or Web Serial available in this browser");
        } else {
          throw new Error(`Requested transport '${want}' is not available`);
        }
        setStatus("connected");
      } catch (e) {
        setStatus("error", e && e.message ? e.message : String(e));
        throw e;
      }
    },

    async reconnect() {
      // Auto-reconnect OFF: no silent re-attach to the last radio — the user
      // must reconnect manually via Connect radio (which still works).
      if (!autoReconnectEnabled()) throw new Error("auto-reconnect disabled");
      connected = false;
      if (remote.device && remote.device.gatt && remote.isBLE) {
        // BLE bluetooth.device survives disconnect; try to reconnect the GATT
        try { await remote.device.gatt.disconnect(); } catch (_e) {}
        try { await connectBLE(); setStatus("connected"); } catch (e) {
          setStatus("error", e && e.message ? e.message : String(e));
          throw e;
        }
      } else {
        await this.connect(transport || "auto");
      }
    },

    /**
     * Graceful recovery after the tab was backgrounded. A BluetoothDevice and a
     * SerialPort both survive tab-hide, so we re-attach using the SAME cached
     * handle (gatt.connect() / port.open()) with NO chooser re-prompt. Only when
     * there is no cached handle does the caller fall back to connect().
     * Returns true if the link is live again, false if the caller must re-prompt.
     */
    async resume() {
      // Auto-reconnect OFF: suppress the background-recovery auto re-attach.
      // Stay paused; the caller shows "paused - tap Connect radio to resume"
      // and manual Connect radio still works. Gate is read fresh from
      // persisted config on every call, not cached at toggle time.
      if (!autoReconnectEnabled()) return false;
      if (connected) {
        // Still flagged connected — but a BLE GATT link can silently drop on
        // tab-hide. Probe the cached handle; if it's gone, re-attach below.
        if (remote.isBLE && remote.device && remote.device.gatt && !remote.device.gatt.connected) {
          connected = false;
        } else {
          return true;
        }
      }
      if (remote.isBLE && remote.device && remote.device.gatt) {
        try { await connectBLE(); setStatus("connected"); return true; }
        catch (_e) { connected = false; return false; }
      }
      if (remote.isSerial && remote.port) {
        try {
          // Drop any stale stream locks from before the tab was hidden, then
          // reopen the SAME SerialPort (never requestPort — no prompt).
          try { if (remote.serialReader && remote.serialReader.releaseLock) remote.serialReader.releaseLock(); } catch (_e) {}
          try { if (remote.serialWriter && remote.serialWriter.releaseLock) remote.serialWriter.releaseLock(); } catch (_e) {}
          remote.serialReader = null;
          remote.serialWriter = null;
          await connectSerial(remote.port);
          setStatus("connected");
          return true;
        } catch (_e) { connected = false; return false; }
      }
      return false;
    },

    async disconnect() {
      connected = false;
      anonToken = null;   // session over — next connect() mints a fresh one (t_861750f8)
      try {
        if (remote.isBLE && remote.device && remote.device.gatt) {
          remote.device.gatt.disconnect();
        } else if (remote.isSerial && remote.port) {
          // Must release the reader+writer locks BEFORE port.close(), or
          // close() fails: Web Serial refuses to close a port whose
          // read/write streams still have active locks, leaving the port
          // "already open" for any subsequent connect (until page reload).
          // Tracked on `remote` in connectSerial() so they survive here.
          if (remote.serialReader instanceof Object && typeof remote.serialReader.cancel === "function") {
            try { await remote.serialReader.cancel(); } catch (_e) {}
          }
          if (remote.serialReader && typeof remote.serialReader.releaseLock === "function") {
            try { remote.serialReader.releaseLock(); } catch (_e) {}
          }
          if (remote.serialWriter && typeof remote.serialWriter.releaseLock === "function") {
            try { remote.serialWriter.releaseLock(); } catch (_e) {}
          }
          remote.serialReader = null;
          remote.serialWriter = null;
          await remote.port.close();
        }
      } catch (e) {
        setStatus("error", e && e.message ? e.message : String(e));
        return;
      }
      setStatus("disconnected");
    },

    /** Send raw ToRadio bytes to the connected node (for admin commands). */
    async sendRaw(bytes) {
      if (!connected) throw new Error("not connected");
      if (remote.isSerial && remote.port && remote.port.writable) {
        // REPORT: `port.writable` is locked by the persistent writer held on
        // remote.serialWriter (established at connect). Requesting a NEW
        // getWriter() on a locked WritableStream throws "Cannot create writer
        // when WritableStream is locked" — exactly the provisioning failure
        // seen live. Reuse the held writer instead.
        clientLog("send-raw", `serial isSerial=${remote.isSerial} hasSW=${!!remote.serialWriter} hasWrit=${!!remote.port.writable} len=${bytes.length}`);
        const writer = (() => {
          if (remote.serialWriter) return remote.serialWriter;
          clientLog("send-raw-warn", "serialWriter null on connected serial — falling back to getWriter (may throw if locked)");
          return remote.port.writable.getWriter();
        })();
        const framed = new Uint8Array(4 + bytes.length);
        framed[0] = 0x94; framed[1] = 0xC3;
        framed[2] = (bytes.length >> 8) & 0xFF;
        framed[3] = bytes.length & 0xFF;
        framed.set(bytes, 4);
        await writer.write(framed);
      } else if (remote.isBLE) {
        // Reuse the cached ToRadio characteristic (resolved at connect). Fall
        // back to resolving it ONCE if a stale session lost the handle.
        await gattOp(async () => {
          const ch = remote.toRadioChar
            || await (await remote.device.gatt.getPrimaryService(BLE.ServiceUuid))
                 .getCharacteristic(BLE.ToRadioUuid);
          remote.toRadioChar = ch;
          await ch.writeValue(toArrayBuffer(bytes));
        });
      } else {
        throw new Error("no transport");
      }
    },

    /**
     * Send the connected node's position over LoRa asking for an ack.
     * Returns the sent packet's id so the caller can match a "cyan" ack to
     * this location. The ack (a ROUTING_APP packet with request_id == id)
     * is surfaced via the onAck callback.
     * @param {number|null} channelIndex optional MeshPacket channel (field 3);
     *   when provided the poll rides THAT configured channel (the survey app
     *   passes the Wardriving slot) so it never leaks onto the primary/default.
     */
    async sendPositionWithAck(lat, lon, channelIndex) {
      // Location TX guard FIRST — refuse before any transport write when the
      // poll would ride PRIMARY (channel missing). See locationSendDecision.
      const d = locationSendDecision({ configComplete, channelIndex });
      if (!d.ok) {
        clientLog("send-blocked", `pos reason=${d.reason} ch=${channelIndex ?? "-"}`);
        const e = new Error(`wardriving channel required (${d.reason})`);
        e.name = WARD_CHANNEL_MISSING;
        throw e;
      }
      if (!connected) throw new Error("not connected");
      const id = (Math.floor(Math.random() * 0xffffffff)) >>> 0;   // per-sender unique
      // Track this id so a later LoRa relay of our own broadcast (implicit ack)
      // can be matched back to this ping and the app can turn its dot cyan.
      pendingSurveyIds.add(id);
      const bytes = encodeSendPositionPacket(lat, lon, id, channelIndex);
      clientLog("send-ack-pos", `id=0x${id.toString(16).padStart(8,"0")} lat=${lat} lon=${lon} ch=${channelIndex ?? "-"} bytes=${bytes.length}`);
      try {
        await this.sendRaw(bytes);
      } catch (e) {
        clientLog("send-ack-pos-err", String(e && e.message || e));
        throw e;
      }
      return id;
    },
    /** Send the HUMAN-READABLE position message (TEXT_MESSAGE_APP, body
     * `0|lat|lon`) on the given channel — the Wardriving slot. One per dot.
     * v104: this is the authoritative per-dot message observers + the server
     * read; never falls back to opaque binary. Same want_ack + id flow as
     * sendPositionWithAck so a heard relay can still turn the dot cyan. */
    async sendPositionTextWithAck(lat, lon, channelIndex) {
      // Location TX guard FIRST — refuse before any transport write when the
      // poll would ride PRIMARY (channel missing). See locationSendDecision.
      const d = locationSendDecision({ configComplete, channelIndex });
      if (!d.ok) {
        clientLog("send-blocked", `pos-text reason=${d.reason} ch=${channelIndex ?? "-"}`);
        const e = new Error(`wardriving channel required (${d.reason})`);
        e.name = WARD_CHANNEL_MISSING;
        throw e;
      }
      if (!connected) throw new Error("not connected");
      const id = (Math.floor(Math.random() * 0xffffffff)) >>> 0;
      pendingSurveyIds.add(id);
      const bytes = encodeSendTextPacket(lat, lon, id, channelIndex, anonToken);
      clientLog("send-text-pos", `id=0x${id.toString(16).padStart(8,"0")} body="${formatPositionText(lat, lon, anonToken)}" ch=${channelIndex ?? "-"} bytes=${bytes.length}`);
      try {
        await this.sendRaw(bytes);
      } catch (e) {
        clientLog("send-text-pos-err", String(e && e.message || e));
        throw e;
      }
      return id;
    },
    /** v2 GUID survey send (board t_db1a19b3): body `2|<guid>` — NO
     * coordinates on air. Caller registers guid -> (lat,lon) over the internet
     * path (POST /api/dots with guid). Same channel guard, want_ack and id
     * flow as the v0 text sender so implicit-ack dot promotion is unchanged.
     * Returns {id, guid}; a v0 caller never invokes this. */
    async sendPositionGuidWithAck(guid, channelIndex) {
      const d = locationSendDecision({ configComplete, channelIndex });
      if (!d.ok) {
        clientLog("send-blocked", `pos-guid reason=${d.reason} ch=${channelIndex ?? "-"}`);
        const e = new Error(`wardriving channel required (${d.reason})`);
        e.name = WARD_CHANNEL_MISSING;
        throw e;
      }
      if (!connected) throw new Error("not connected");
      const id = (Math.floor(Math.random() * 0xffffffff)) >>> 0;
      pendingSurveyIds.add(id);
      const bytes = encodeSendGuidTextPacket(guid, id, channelIndex);
      clientLog("send-guid-pos", `id=0x${id.toString(16).padStart(8,"0")} body="${formatPositionGuid(guid)}" ch=${channelIndex ?? "-"} bytes=${bytes.length}`);
      try {
        await this.sendRaw(bytes);
      } catch (e) {
        clientLog("send-guid-pos-err", String(e && e.message || e));
        throw e;
      }
      return { id, guid };
    },
    /** Transmit a tapback REACTION (✅/👍) reacting to `replyId` on the given
     *  channel. The glyph is ALWAYS server-chosen (tapback_direction over WS);
     *  the client is the transmitter only. */
    async sendReaction(glyph, replyId, channelIndex) {
      if (!connected) throw new Error("not connected");
      const id = (Math.floor(Math.random() * 0xffffffff)) >>> 0;
      const bytes = encodeSendReactionPacket(glyph, replyId, id, channelIndex);
      clientLog("send-reaction", `glyph=${glyph} reply=0x${(replyId >>> 0).toString(16)} tx_id=0x${id.toString(16).padStart(8, "0")} ch=${channelIndex ?? "-"} bytes=${bytes.length}`);
      await this.sendRaw(bytes);
      return id;
    },
  };
}

// ── Admin message encoding — channel provisioning ────────────────────
// Minimal Meshtastic protobuf encoder for AdminMessage (portnum 6 →
// SetChannel with Wardriving config). Encodes by hand to avoid deps.

function _varint(n) { // n is unsigned 32-bit
  n = n >>> 0;
  const b = [];
  while (n >= 0x80) { b.push((n & 0x7F) | 0x80); n = Math.floor(n / 128); }
  b.push(n); return b;
}
function _tag(field, wire) { return _varint((field << 3) | wire); }
function _f_varint(field, v) { return [..._tag(field, 0), ..._varint(v)]; }
function _f_fixed(field, u32) { return [..._tag(field, 5), ...pfixed32le(u32 >>> 0)]; }
function _f_len(field, bytes) {
  return [..._tag(field, 2), ..._varint(bytes.length), ...bytes];
}
function _f_bytes(field, hex) {
  const b = hex.match(/.{2}/g).map(x => parseInt(x, 16));
  return _f_len(field, b);
}

/** Build a SetChannel AdminMessage to provision the Wardriving secondary
 *  channel with the given PSK (hex), channel name, and position precision.
 *  @param {number} channelIndex target slot (0=primary, 1..7 secondary);
 *    defaults to 1. MUST be set explicitly so the radio's setChannel() writes
 *    the intended slot — an omitted Channel.index defaults to 0 (PRIMARY) and
 *    silently overwrites the primary channel.
 *
 *  NOTE: field numbers are UPSTREAM-correct (verified against the Meshtastic
 *  Python protobufs + channel.proto/admin.proto): AdminMessage.set_channel=33,
 *  ChannelSettings psk=2/name=3/module_settings=7, ModuleSettings.
 *  position_precision=1 (plain varint), Channel role SECONDARY=2. Earlier
 *  builds diverged (set_channel=3, psk=4/name=7/module_settings=11, wrapped
 *  precision, role=1) which vanilla firmware silently ignored — provisioning
 *  appeared to work only because the client decoded the channel it thought it
 *  sent. */
function buildSetChannelMsg(pskHex, channelName, precision, channelIndex) {
  channelIndex = channelIndex || 1;
  // ChannelSettings: field 2 = psk, field 3 = name, field 7 = ModuleSettings
  const moduleSettings = _f_varint(1, precision); // field 1 = position_precision (plain varint)
  const settings = [
    ..._f_bytes(2, pskHex),
    ..._f_len(3, new TextEncoder().encode(channelName)),
    ..._f_len(7, moduleSettings),
  ];
  // Channel: field 1 = index (target slot), field 2 = settings, field 3 = role
  const channel = [
    ..._f_varint(1, channelIndex),
    ..._f_len(2, settings),
    ..._f_varint(3, 2), // role = SECONDARY (1=PRIMARY, 2=SECONDARY)
  ];
  // AdminMessage: field 33 = set_channel
  return Uint8Array.from([
    ..._tag(33, 2), ..._varint(channel.length), ...channel
  ]);
}

/** Build a full ToRadio frame containing a MeshPacket with the given
 *  Data payload (admin message) targeting the specified channel index.
 *  @param {number} channelIndex MeshPacket.channel (field 3) — the channel the
 *    admin packet rides on (admin/primary by default). The target secondary
 *    slot lives ONLY in the inner Channel.index (buildSetChannelMsg).
 *  @param {{to?:number,id?:number,wantAck?:boolean}} [opts] to = destination
 *    node num (self-address for a local admin write; default BROADCAST),
 *    id = MeshPacket id (field 6, default random), wantAck (field 10, default true). */
export function buildAdminPacket(adminBytes, channelIndex, opts = {}) {
  channelIndex = channelIndex || 0;
  // Data: field 1 = portnum (6 = ADMIN_APP), field 2 = payload
  const data = [
    ..._f_varint(1, 6), // ADMIN_APP
    ..._f_len(2, [...adminBytes]),
  ];
  // MeshPacket: field 2 = to (fixed32), field 3 = channel, field 4 = decoded,
  // field 6 = id, field 10 = want_ack. NOTE: field 1 is `from` — must NOT be
  // set for a local admin write (firmware forces from=0 on client-injected
  // packets; AdminModule accepts mp.from == 0 && !is_managed).
  const to = Number.isFinite(opts.to) ? (opts.to >>> 0) : 0xffffffff;
  const id = Number.isFinite(opts.id)
    ? (opts.id >>> 0)
    : ((Math.random() * 0xffffffff) >>> 0) || 1;
  const meshPacket = [
    ..._f_fixed(2, to),           // field2 to fixed32 (self or broadcast)
    ..._f_varint(3, channelIndex),// field3 channel
    ..._f_len(4, data),           // field4 decoded
    ..._f_fixed(6, id),           // field6 id fixed32
    ...(opts.wantAck === false ? [] : [0x50, 0x01]), // field10 want_ack=true
  ];
  // ToRadio: field 1 = packet (the ONLY MeshPacket bearer in ToRadio's oneof
  // payload_variant — fields 1,3,4,5,6,7). Earlier builds wrapped on field 2,
  // which is NOT a member, so the firmware discarded the frame before parsing
  // the MeshPacket — THIS was the provisioning root cause (v103). The poll
  // path (encodeSendPositionPacket) already used field 1 correctly.
  return Uint8Array.from([
    ..._tag(1, 2), ..._varint(meshPacket.length), ...meshPacket
  ]);
}

/** Pure slot-allocation helper: given the list of active slot indexes,
 *  return the lowest free secondary slot in 1..7, or null if all are active.
 *  Extracted for headless unit testing. Slots 1..7 are usable secondaries;
 *  slot 0 (PRIMARY) is never offered. Actives must stay consecutive, so the
 *  lowest free slot also preserves order. */
export function freeSecondarySlot(activeIndexes) {
  const used = new Set(activeIndexes);
  for (let i = 1; i < 8; i++) {
    if (!used.has(i)) return i;
  }
  return null; // all 7 secondary slots are active
}

/** Destructive-provisioning guard. Returns {ok:true} to proceed, or
 *  {ok:false, reason} with a user-facing message. Provisioning must NOT run
 *  until the node's config burst is complete (otherwise the free-slot map is
 *  empty and we could overwrite a real channel) and must not run when the
 *  Wardriving channel is already present (would create a duplicate). */
export function canProvision({ configComplete, alreadyPresent }) {
  if (!configComplete) {
    return {
      ok: false,
      reason: "Radio config still loading — wait for it to finish, then retry.",
    };
  }
  if (alreadyPresent) {
    return { ok: false, reason: "Wardriving channel is already provisioned." };
  }
  return { ok: true };
}

/** Convenience: provision the Wardriving secondary channel on a connected
 *  node. Call radio.sendRaw(buildAdminPacket(...)) to send.
 *  @param {number} channelIndex target slot (1..7); defaults to 1. Pass the
 *    result of nextFreeSecondaryChannel() to avoid clobbering a used slot.
 *  @param {number} adminChannelIndex which channel the OUTER admin MeshPacket
 *    travels on. Per the Meshtastic admin protocol (meshtastic-python
 *    _sendAdmin / _getAdminChannelIndex) admin messages go on the ADMIN channel
 *    (index of a channel named "admin", else 0 = primary) — NOT on the target
 *    secondary slot. The target slot is set ONLY in the inner Channel.index
 *    field (buildSetChannelMsg), so setChannel writes the right slot. Routing
 *    the admin packet on the target secondary (old behavior) could make the
 *    node try to decrypt with that slot's key before it exists.
 *    Default 0 (primary/admin). */
export function provisionWardrivingCmd(pskHex, channelName, precision, channelIndex, adminChannelIndex, opts) {
  channelIndex = channelIndex || 1; // first secondary slot by default
  const admin = buildSetChannelMsg(pskHex, channelName, precision, channelIndex);
  adminChannelIndex = adminChannelIndex || 0; // admin/primary channel
  return buildAdminPacket(admin, adminChannelIndex, opts);
}
