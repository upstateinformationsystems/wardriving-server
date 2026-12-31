# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Ingest driver for the server's node (the RF "ear").

The server node is a real Meshtastic radio wired to this box over USB/serial,
configured in `CLIENT_MUTE` role so it does not *rebroadcast* mesh traffic. Its
only transmit is an optional "tapback" emoji reaction on a confirmed wardriving
position report (see `tapback.py`); disable it with `WARD_TAPBACK=off`.

Modes:
  - `serial`: talks to a real node via meshtastic-python. Requires the device
    to be present and the user in the `dialout` group.
  - `sim`: generates synthetic wardriving observations with no device at all,
    so the whole stack is testable while a node is unplugged.

Both modes feed the CoverageEngine and emit live events for WebSocket push.
"""
from __future__ import annotations

import contextlib
import logging
import math
import os
import random
import re
import threading
import time

from . import metrics as _metrics
from . import tapback as _tapback
from .db import COV_BIDIR, COV_RX

log = logging.getLogger("wardriving.ingest")


# v104 human-readable position contract: TEXT_MESSAGE_APP body `0|lat|lon`.
# Groups: 1 = lat, 2 = lon (signed decimal). No WDRV prefix, no node id —
# channel + MeshPacket.from imply them. Anchored so only an exact match counts.
# Optional 4th field (privacy, kanban t_861750f8): a
# session-generated ANONYMOUS token `0|lat|lon|<tok>` lets the server correlate
# one client session's pings WITHOUT treating the on-air node identity as the
# correlation key. Charset [A-Za-z0-9_-]{1,32} — the same shape the REST leg
# accepts (/api/report anon_token) and the web client mints (radio.js
# mintAnonToken). Absent token = byte-identical v0 behavior; garbage 4th field
# still rejects the whole body (anchored match). v2 `2|<guid>` is a separate
# contract (parse_guid_body below) and is untouched by this extension.
_POS_TEXT_RE = re.compile(
    r"^\s*(?:0|1)\|(-?\d{1,3}(?:\.\d+)?)\|(-?\d{1,3}(?:\.\d+)?)"
    r"(?:\|([A-Za-z0-9_-]{1,32}))?\s*$")

# v2 privacy contract (board t_db1a19b3, Gregory 2026-11-28): body `2|<guid>` —
# an opaque client-minted GUID in place of coordinates. On-air bytes carry NO
# position at all: an observer holding the Wardriving channel key learns only
# that "some dot exists". The coordinates ride ONLY the internet path
# (/api/report, /api/dots -> GuidRegistry), and the server joins them when it
# resolves the guid. v0/v1 above stay accepted forever (versioned interfaces).
from .guids import parse_guid_body  # noqa: E402

# Coverage precision floor (user 2026-10-14): a report whose effective GPS
# precision is WORSE than this may not paint a map cell (the node is not really
# at the 300 m cell we would draw). Node BADGES are still recorded regardless.
PRECISION_FLOOR_M = float(os.environ.get("WARD_PRECISION_FLOOR_M", "100.0"))

# Watchdog hardening (2026-10-24): the ear's USB-serial link can die while the
# device node and reader thread STILL look healthy (stale fd after a passthrough
# port reset — observed: node re-registered at 14:35, ingest silent from 14:29,
# old probe never fired). New probes: (1) a per-poll serial fd probe (cheap
# FIONREAD ioctl raises on a stale/dead fd), (2) an RF-silence tripwire — if NO
# packet arrives within WARD_INGEST_SILENCE_S (default 45 min, ~2x the busiest
# observed inter-packet gap on this mesh) assume the link is stale and
# reconnect; after WARD_INGEST_SILENCE_MAX consecutive trips with no packet,
# PARK auto-reconnect and log CRITICAL (hourly) so a genuinely quiet mesh does
# not churn reconnects forever while a dead ear still escalates to a human.
SILENCE_TRIPWIRE_S = float(os.environ.get("WARD_INGEST_SILENCE_S", "2700"))
SILENCE_TRIP_MAX = int(os.environ.get("WARD_INGEST_SILENCE_MAX", "3"))

# Meshtastic reduced-precision fingerprint: when a device reports at reduced
# precision it ZEROES the low bits of latitude_i/longitude_i, so the coords land
# on a ~(2^p * 1e-7 * 111319) m lattice. Detect that quantization p. A clean
# GPS fix reports full precision (p=0..3); privacy/coarse nodes report p=16..18
# (~0.7-2.9 km). Return the effective resolution in METRES.
def reported_precision_m(lat_i: int | float | None, lon_i: int | float | None) -> float:
    if lat_i is None or lon_i is None:
        return 0.0  # no position -> not evaluable; caller decides separately
    li = round(float(lat_i))
    oi = round(float(lon_i))
    p = 0
    while p < 24 and (li % (2 ** (p + 1))) == 0 and (oi % (2 ** (p + 1))) == 0:
        p += 1
    return (2 ** p) * 1e-7 * 111319.0  # metres (lat degrees -> m approximation)


def position_is_precise(lat_i, lon_i, precision_bits=None) -> bool:
    """True when a report is precise enough to paint a cell (≤ PRECISION_FLOOR_M).
    If the packet explicitly reports precision_bits, TRUST it over the inferred
    lattice — the mesh is authoritative about its own reduction.

    Meshtastic semantics (protobuf: "bits of precision set by the sending node",
    0-32; firmware truncates the LOW (32 - precision) bits):
        latitude_i = (latitude_i & (UINT32_MAX << (32 - precision))) + (1 << (31 - precision))
    So `precision_bits` is the number of HIGH bits KEPT — MORE bits = FINER
    resolution. The effective resolution is the zeroed low-bit lattice step:
        resolution_m = 2^(32 - precision_bits) * 1e-7 * 111319
    precision_bits=32 => full precision (~0 m); 0 => coarsest (~47,811 km).

    BUG FIX (Gregory 2026-12-09): this previously used 2^(+precision_bits),
    treating precision_bits as the number of ZEROED low bits — the polarity was
    INVERTED. That misread full-precision positions (precision_bits=32) as
    2^32 * 1e-7 * 111319 ≈ 47,811 km and dropped them, while coarse positions
    (low precision_bits) slipped through. Real mesh nodes historically reported
    precision_bits ≤ 13, which the inverted formula accidentally passed, masking
    the bug until a full-precision node (pbits=32) appeared and was discarded on
    every hearing. (Dot grading is unaffected either way — it runs before this
    gate — but this gate still decides whether the raw OBSERVATION paints a
    standalone cell, so the polarity must be correct.)
    """
    if precision_bits is not None:
        pb = int(precision_bits)
        # Clamp to the valid 0-32 range; guard against absurd values.
        if pb < 0:
            pb = 0
        elif pb > 32:
            pb = 32
        # More precision_bits = finer resolution: 2^(32 - pb) lattice steps.
        return (2 ** (32 - pb)) * 1e-7 * 111319.0 <= PRECISION_FLOOR_M
    return reported_precision_m(lat_i, lon_i) <= PRECISION_FLOOR_M


# ── PRIMARY-LEAK notices (user 2026-10-19) ───────────────────────────────
# A survey `0|lat|lon` that arrives on PRIMARY (ch=0) means the sender's radio
# lacks the Wardriving channel config. We DM the leaking node on the channel it
# CAN hear (primary) so the owner sees why the map ignores them, rate-limited
# per node (WARD_LEAK_NOTICE_HOURS, default 6) so a still-misprovisioned radio
# polling every 20 s never spams the mesh. The timestamp marks the ATTEMPT
# (success or failure) — a TX-broken ear must not re-write every poll.
_LEAK_NOTICED_AT: dict = {}


def _leak_notice_window_s() -> float:
    try:
        return float(os.environ.get("WARD_LEAK_NOTICE_HOURS", "6")) * 3600.0
    except ValueError:
        return 6.0 * 3600.0


def _used_hops(packet: dict) -> int | None:
    """Relays actually used to carry a packet to this ear.

    hopStart is the packet's INITIAL hop budget (default 3 or 7); hopLimit is
    what remains after each relay decremented it. hops used = hopStart -
    hopLimit: 0 = direct (no relay), NULL when the radio did not report either
    field (older firmware / MQTT-injected — honest 'Unknown', mirroring
    MeshMonitor). Never stores hopStart alone (that is a budget, not a count),
    and never fabricates a 0 from absent fields: absent == unknown, not direct.
    """
    start = packet.get("hopStart")
    limit = packet.get("hopLimit")
    if start is None or limit is None:
        return None
    try:
        start = int(start)
        limit = int(limit)
    except (TypeError, ValueError):
        return None
    # hopStart is the budget and is always >= 1 in real firmware (default 3/7);
    # a 0 budget is malformed/absent, not a valid direct measurement.
    if start < 1:
        return None
    return (start - limit) if start >= limit else None


def _notice_channel_missing(iface, node_num: int, packet: dict) -> bool:
    """DM a node whose wardriving location text leaked onto PRIMARY."""
    key = int(node_num)
    now = time.time()
    last = _LEAK_NOTICED_AT.get(key)
    if last is not None and (now - last) < _leak_notice_window_s():
        return False
    _LEAK_NOTICED_AT[key] = now
    short = (packet.get("user") or {}).get("shortName") or f"!{key:08x}"
    text = (f"⚠️ {short}: wardriving location msgs must ride the 'Wardriving' "
            f"channel — ones on PRIMARY are ignored. Open the wardriving app, "
            f"connect this radio, tap Configure to provision it.")
    try:
        _tapback.send_dm_text(iface, dest_num=key, channel_index=0, text=text)
        log.info("PRIMARY-LEAK: DM notice sent to actor=%s", key)
        return True
    except Exception:
        log.exception("PRIMARY-LEAK: DM notice failed for actor=%s", key)
        return False


def _packet_via_mqtt(packet: dict) -> bool:
    """True when a packet arrived over MQTT rather than over RF.

    meshtastic-python delivers the MeshPacket dict with a ``viaMqtt`` flag
    (also seen as ``via_mqtt`` / ``viaMQTT``) and/or a ``transportMechanism``
    (5 = MQTT). Standard positions are RF-only: an MQTT-sourced position must
    never enter the standard_positions table, so the ear path checks this
    before recording. Absent flags = RF (the ear is a radio, not a broker).
    """
    for key in ("viaMqtt", "via_mqtt", "viaMQTT"):
        if packet.get(key):
            return True
    tm = packet.get("transportMechanism")
    if tm is not None:
        try:
            if int(tm) == 5:
                return True
        except (TypeError, ValueError):
            if str(tm).upper() == "MQTT":
                return True
    return False


def _packet_metric(packet: dict, key: str):
    """A packet's rx metric as float, or None when the hearing carried none."""
    v = packet.get(key)
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# Throttle the precision-gate log line so a flood of coarse reports doesn't spam
# the ingest journal (one entry per actor per minute).
_precision_log_skips: dict = {}
def _precision_gate_log_ok(actor, window_s: float = 60.0) -> bool:
    now = time.time()
    last = _precision_log_skips.get(actor, 0.0)
    if now - last < window_s:
        return False
    _precision_log_skips[actor] = now
    return True

class ObservationSink:
    """Interface the ingest backend calls for each decoded observation."""

    def on_observation(self, obs: dict) -> None:
        raise NotImplementedError

    def on_server_ack(self, obs: dict) -> None:
        """Forward a server-ack WS event (green-forming affirmation). Base no-op."""
        return


class BaseIngest(threading.Thread):
    """Base ingest worker. Subclasses implement `run()` feeding `on_observation`."""

    def __init__(self, sink: ObservationSink, stop_event: threading.Event):
        super().__init__(daemon=True)
        self.sink = sink
        self.stop = stop_event
        self.running = True

    def stop_ingest(self):
        self.stop.set()


class SimIngest(BaseIngest):
    """Synthetic wardriving data generator — no radio required.

    Simulates a wardriver driving a loop around a point, with a repeater
    node and a server-node listener, emitting Position + NeighborInfo-like
    observations with plausible RSSI/SNR/hops.
    """

    def __init__(self, sink: ObservationSink, stop_event: threading.Event, interval_s: float = 2.0):
        super().__init__(sink, stop_event)
        self.interval_s = interval_s
        # A roughly fixed geographic area so grid cells stay meaningful.
        self.center_lat = 47.6062   # Seattle
        self.center_lon = -122.3321
        self.t = 0.0

    def run(self):
        log.info("Sim ingest started (no device); generating synthetic wardriving data")
        while not self.stop.is_set():
            try:
                self._tick()
            except Exception:  # pragma: no cover
                log.exception("sim tick error")
            self.stop.wait(self.interval_s)

    def _tick(self):
        self.t += self.interval_s
        # Drive a rough loop: lat/lon around the center with a slow drift.
        radius = 0.004 + 0.001 * math.sin(self.t / 300.0)
        ang = self.t / 40.0
        lat = self.center_lat + radius * math.sin(ang)
        lon = self.center_lon + radius * math.cos(ang)

        rssi = -85 + 8 * math.sin(self.t / 12.0)
        snr = 6 + 3 * math.sin(self.t / 8.0)
        hops = 1 + int(math.sin(self.t / 20.0) > 0.5)

        # Actor A is a moving wardriver node; a "repeater" B also sees it.
        self.sink.on_observation(
            {
                "ts": int(time.time() * 1000),
                "src": "rf",                       # heard by the server node
                "actor_node": 0x00A1,              # wardriver A
                "listener_node": 0x0001,           # server node
                "lat": lat,
                "lon": lon,
                "alt": 50.0,
                "rssi": rssi,
                "snr": snr,
                "hops": hops,
                "portnum": "POSITION_APP",
                "observer_role": "server",
            }
        )
        # Occasionally a second observer app reports the same actor (DISC/BIDIR signal).
        if random.random() < 0.5:
            self.sink.on_observation(
                {
                    "ts": int(time.time() * 1000),
                    "src": "app",
                    "app_id": "sim-observer-1",
                    "actor_node": 0x00A1,
                    "listener_node": 0x00B2,       # observer node
                    "lat": lat + 0.0001,
                    "lon": lon - 0.0001,
                    "alt": 40.0,
                    "rssi": rssi - 4,
                    "snr": snr - 1,
                    "hops": 2,
                    "portnum": "POSITION_APP",
                    "observer_role": "recon",
                    "ride_id": 1,
                }
            )


class MeshIngest(BaseIngest):
    """Real ingest from a Meshtastic node via meshtastic-python.

    Transport-agnostic: the node may be reached over Serial, TCP, or BLE
    depending on the subclass. The node is expected to be `CLIENT_MUTE`
    (receives RF, never transmits). We subscribe to meshtastic-python's pubsub
    topics and forward position-like portnums to the sink. meshtastic-python is
    GPL-3.0 (project is GPL-3.0 → compatible).

    Note: modern meshtastic-python (>=2.x) uses a pubsub model; packets arrive
    on topics like `meshtastic.receive.data.POSITION_APP` with a `packet` dict.
    """

    #: meshtastic interface class constructed by subclasses
    def _build_interface(self):
        raise NotImplementedError

    def __init__(self, sink: ObservationSink, stop_event: threading.Event,
                 on_connect=None, backoff_base_s: float = 2.0, backoff_cap_s: float = 60.0,
                 auto_provision: bool = False):
        super().__init__(sink, stop_event)
        self.iface = None
        self.subscribed = False
        self.on_connect = on_connect   # callable(iface) called once connected
        self.backoff_base_s = backoff_base_s
        self.backoff_cap_s = backoff_cap_s
        self.auto_provision = auto_provision
        #: count of automatic link-loss reconnects (observability / /api/health)
        self.reconnects = 0
        # watchdog state: every decoded packet (any portnum) refreshes these,
        # so a stale fd / dead reader / silent radio all surface as growing
        # `_last_rx_mono` age and trip the RF-silence tripwire.
        self.rx_pkts = 0
        self.last_rx_ts: float | None = None
        self._last_rx_mono = time.monotonic()
        self._silence_trips = 0          # consecutive silence trips w/o a packet
        self._last_silence_crit = 0.0    # wall clock of last parked-mode CRITICAL
        self.silence_tripwire_s = SILENCE_TRIPWIRE_S
        self.silence_trip_max = SILENCE_TRIP_MAX

    # ── reconnect helpers (pure + testable) ───────────────────────────
    @staticmethod
    def next_backoff(attempt: int, base_s: float = 2.0, cap_s: float = 60.0) -> float:
        """Exponential backoff seconds for the nth failed connect attempt.

        The exponent is clamped so an unbounded attempt counter (long-lived
        reconnect loop with the device unplugged) can never overflow to float
        (2 ** huge -> OverflowError) and kill the ingest thread.
        """
        exp = min(max(0, attempt - 1), 62)          # 2**62 is far past any sane cap
        return min(cap_s, base_s * (2 ** exp))

    def _describe(self) -> str:
        return "mesh"

    # ── watchdog: liveness stamping + silence tripwire (2026-10-24) ─────
    def _note_rx(self):
        """Stamp link liveness on ANY decoded packet (any portnum).

        A packet reaching `_handle` proves the transport is delivering bytes —
        a stale USB fd or dead reader delivers none — so this timestamp is the
        ground truth feeding the RF-silence tripwire and /api/health.
        """
        self._last_rx_mono = time.monotonic()
        self._silence_trips = 0
        self.rx_pkts += 1
        self.last_rx_ts = time.time()

    @staticmethod
    def silence_trip_decision(rx_ago_s: float, trip_s: float, trips_so_far: int,
                              max_trips: int) -> str:
        """Watchdog verdict on RF silence: 'listen' | 'reconnect' | 'park'.

        Below the tripwire → keep listening. Past it with trips to spare →
        reconnect. After `max_trips` consecutive trips with no packet between
        them → park, so an ear on a genuinely quiet mesh does not reconnect
        forever while a dead ear still escalates (hourly CRITICAL).
        """
        if rx_ago_s < trip_s:
            return "listen"
        return "reconnect" if trips_so_far < max_trips else "park"

    def _transport_stale(self) -> str | None:
        """Reason if the transport's own fd is stale, else None.

        Overridden where the transport exposes a probeable fd (serial). The
        base None means 'no transport-specific probe' — the generic
        reader-thread / device-node checks still apply.
        """
        return None

    def _rescan_target(self):
        """Re-resolve the device target after a failed connect.

        A USB radio may re-attach to a different minor (ttyUSB1); re-running
        auto-detection widens the reconnect net without a service restart.
        No-op unless a transport overrides it (serial)."""
        return None

    def watchdog_snapshot(self) -> dict:
        """Live ingest/watchdog state for /api/health (no side effects)."""
        rx_ago = max(0.0, time.monotonic() - self._last_rx_mono)
        return {
            "connected": bool(self.iface is not None and self.subscribed),
            "device_present": bool(self._device_present()),
            "rx_pkts": self.rx_pkts,
            "last_rx_ts": int(self.last_rx_ts) if self.last_rx_ts else None,
            "last_rx_ago_s": int(rx_ago),
            "silence_trips": self._silence_trips,
            "reconnects": self.reconnects,
            "silence_tripwire_s": int(self.silence_tripwire_s),
            "silence_trip_max": int(self.silence_trip_max),
        }

    # ── provisioning: ensure the wardriving secondary channel exists ─────
    def _provision_wardriving(self, iface):
        """Provision the Wardriving secondary channel on the connected node IF
        absent, mirroring the client's channel-provisioning flow (same PSK/name/
        precision, lowest free secondary slot, never clobber the primary or a
        used slot). Any provisioned node becomes a usable server ear."""
        from meshtastic.protobuf import channel_pb2
        psk_hex = getattr(self, "ward_psk_hex", None) or "c073baf3665ffabeba9c5765b912bbbe"
        ch_name = getattr(self, "ward_channel_name", None) or "Wardriving"
        precision = int(getattr(self, "ward_precision", 32))

        node = getattr(iface, "localNode", None) or iface
        channels = getattr(node, "channels", None)
        if channels is None:
            log.info("Wardriving provision: channel list unknown; attempting node.getDisabledChannel()")
            try:
                ch = node.getDisabledChannel()
            except Exception:
                log.info("Wardriving provision: node exposes no channel write API; skipping")
                return
            if ch is None:
                log.info("Wardriving provision: no free secondary slots; skipping")
                return
            ch.settings.name = ch_name
            ch.settings.psk = bytes.fromhex(psk_hex)
            ch.settings.module_settings.position_precision = precision
            ch.role = channel_pb2.Channel.Role.SECONDARY
            node.writeChannel(ch.index)
            log.info("Wardriving provision: created '%s' on slot %d", ch_name, ch.index)
            return

        # channel list indexed by slot — find the wardriving channel or a free secondary
        def name_of(c):
            try:
                return getattr(c.settings, "name", None) or ""
            except Exception:
                return ""

        if any(name_of(c).lower() == ch_name.lower() for c in channels if c is not None):
            log.info("Wardriving provision: '%s' already present; no change", ch_name)
            return
        free_slot = None
        for idx, c in enumerate(channels):
            role = getattr(c, "role", 0) if c is not None else 0
            if idx == 0:
                continue  # never overwrite the primary
            if c is None or role in (0, 3):  # DISABLED/absent → free
                free_slot = idx
                break
        if free_slot is None:
            log.info("Wardriving provision: no free secondary slot (1..7); skipping")
            return
        ch = channels[free_slot] if channels[free_slot] is not None else channel_pb2.Channel()
        ch.index = free_slot
        ch.role = channel_pb2.Channel.Role.SECONDARY
        ch.settings.name = ch_name
        ch.settings.psk = bytes.fromhex(psk_hex)
        ch.settings.module_settings.position_precision = precision
        node.writeChannel(free_slot)
        log.info("Wardriving provision: created '%s' on slot %d", ch_name, free_slot)

    def _device_present(self) -> bool:
        """True if the physical device is reachable; overridden per transport.

        Serial checks the device node exists; TCP/BLE return True (reachability
        is decided by the connect attempt itself)."""
        return True

    def run(self):
        """Connect + listen forever, reconnecting with backoff when the device
        is absent or the interface dies (covers USB unplug, radio reboot, and
        device-not-present-at-boot without a manual service restart)."""
        attempt = 0
        while not self.stop.is_set():
            ok = self._connect_once()
            if self.stop.is_set():
                break
            if ok:
                attempt = 0
                self._listen_until_down()
            else:
                attempt += 1
                delay = self.next_backoff(attempt, self.backoff_base_s, self.backoff_cap_s)
                log.warning("Mesh ingest: connect failed (attempt %d); retrying in %.0fs", attempt, delay)
                self._rescan_target()          # radio may have moved minors (ttyUSB0→ttyUSB1)
                self.stop.wait(delay)

    def _connect_once(self) -> bool:
        """Establish the interface + our pubsub subscription. True on success."""
        from pubsub import pub

        if self.subscribed:
            with contextlib.suppress(Exception):
                pub.unsubscribe(self._handle, "meshtastic.receive")
            self.subscribed = False

        if not self._device_present():
            if not self.stop.is_set():
                log.info("Mesh ingest: %s not reached yet (device unplugged / unreachable?)", self)
            return False

        try:
            log.info("Mesh ingest: connecting via %s", self._describe())
            self.iface = self._build_interface()
        except Exception:
            log.exception("Failed to open interface (%s)", self._describe())
            self.iface = None
            return False

        if self.auto_provision:
            try:
                self._provision_wardriving(self.iface)
            except Exception:
                log.exception("Auto-provision wardriving channel failed (continuing listen)")

        if self.on_connect:
            try:
                self.on_connect(self.iface)
            except Exception:
                log.exception("on_connect hook failed")

        # One-shot diagnostic (WARD_SAY_ONCE="hello world"): broadcast that text on
        # the Wardriving channel exactly ONCE per process, so the server node's
        # ability to TRANSMIT on that channel can be verified by another radio.
        _say = (os.environ.get("WARD_SAY_ONCE") or "").strip()
        if _say and not getattr(self, "_said_once", False):
            self._said_once = True
            try:
                ch = self._ward_channel_index()
                _tapback.send_broadcast_text(self.iface, channel_index=ch or 0, text=_say)
                log.info("TEST: WARD_SAY_ONCE broadcast %r on channel %s (one-shot)", _say, ch)
            except Exception:
                log.exception("TEST: WARD_SAY_ONCE send failed")

        pub.subscribe(self._handle, "meshtastic.receive")
        self.subscribed = True
        log.info("Mesh ingest connected; listening (receive-only). Transport %s", self._describe())
        return True

    def _link_dead(self) -> str | None:
        """Return a human reason if the current link is dead, else None.

        Authority is the transport's own reader state. A serial link that dies
        mid-run ("device reports readiness to read but returned no data")
        leaves meshtastic-python's reader thread exited while ``iface.nodes``
        still looks populated — the previous probe only inspected ``nodes``, so
        a dead ear looked healthy forever and never reconnected (observed: an
        11.5 h ingest outage after a USB "multiple access" error).
        """
        iface = self.iface
        if iface is None:
            return "no interface"
        stale = self._transport_stale()
        if stale:
            return stale
        rx = getattr(iface, "_rxThread", None)
        if rx is not None and hasattr(rx, "is_alive") and not rx.is_alive():
            return "reader thread exited"
        if hasattr(iface, "isConnected") and not bool(getattr(iface, "isConnected")):
            return "isConnected is False"
        if hasattr(iface, "nodes") and getattr(iface, "nodes") is None:
            return "node view uninitialised"
        return None

    def _listen_until_down(self):
        """Run the receive loop until the device disappears or the link dies
        (then `run()` reconnects with backoff)."""
        last_sync = 0.0
        while not self.stop.is_set():
            # Periodic node-view sync (NodeInfo) keeps identity fresh.
            if time.time() - last_sync >= 10.0:
                self._sync_nodes()
                last_sync = time.time()
            # A device that vanishes mid-run, or a link whose reader died, must
            # trigger a reconnect rather than an idle feed. Poll every ~5 s.
            if time.time() - getattr(self, "_last_liveness", 0) >= 5.0:
                self._last_liveness = time.time()
                if not self._device_present():
                    # NB: the old code SKIPPED the probe when the device was
                    # absent, so an unplugged ear spun forever on a dead link.
                    log.warning("%s: device no longer present; reconnecting", self)
                    self._close_iface()
                    return
                why = self._link_dead()
                if why:
                    log.warning("%s: link lost (%s); reconnecting", self, why)
                    self._close_iface()
                    self.reconnects += 1
                    return
                # RF-silence tripwire: no packet at all (any portnum) for the
                # whole window → the link is stale even though node/reader/ioctl
                # all look fine. Reconnect (fresh fd); after max consecutive
                # trips with no packet, park and log CRITICAL so a dead ear
                # escalates while a genuinely quiet mesh stops churning.
                rx_ago = time.monotonic() - self._last_rx_mono
                verdict = self.silence_trip_decision(
                    rx_ago, self.silence_tripwire_s, self._silence_trips,
                    self.silence_trip_max)
                if verdict == "reconnect":
                    self._silence_trips += 1
                    log.warning(
                        "%s: no RF packet for %.0fs (silence trip %d/%d); reconnecting",
                        self, rx_ago, self._silence_trips, self.silence_trip_max)
                    # Give the fresh link a full grace window before re-tripping.
                    self._last_rx_mono = time.monotonic()
                    self._close_iface()
                    self.reconnects += 1
                    return
                if verdict == "park":
                    self._silence_trips += 1
                    now = time.time()
                    if now - self._last_silence_crit >= 3600.0:
                        self._last_silence_crit = now
                        log.critical(
                            "%s: no RF packet for %.0fs across %d trips; ear "
                            "presumptively deaf (quiet mesh or dead link) — "
                            "auto-reconnect parked; manual check advised",
                            self, rx_ago, self._silence_trips)
            self.stop.wait(0.5)
        self._close_iface()

    def _close_iface(self):
        """Tear down the current interface + pubsub subscription."""
        from pubsub import pub
        if self.subscribed:
            with contextlib.suppress(Exception):
                pub.unsubscribe(self._handle, "meshtastic.receive")
            self.subscribed = False
        with contextlib.suppress(Exception):
            if self.iface:
                self.iface.close()
        self.iface = None

    def _sync_nodes(self):
        try:
            if not self.iface:
                return

            for node in self.iface.nodes.values():
                user = node.get("user") or {}
                pos = node.get("position") or {}
                lat_i = pos.get("latitudeI")
                lon_i = pos.get("longitudeI")
                node_num = int(node.get("num") or 0)
                last_seen = node.get("last_heard")
                if last_seen:
                    # last_heard is unix seconds in firmware; store as unix ms
                    last_seen_ms = int(last_seen) * 1000 if last_seen < 10**12 else int(last_seen)
                else:
                    last_seen_ms = int(time.time() * 1000)
                rec = {
                    "node_num": node_num,
                    "long_name": user.get("longName") or user.get("id"),
                    "short_name": user.get("shortName"),
                    "last_lat": (lat_i / 1e7) if lat_i is not None else None,
                    "last_lon": (lon_i / 1e7) if lon_i is not None else None,
                    "last_alt": pos.get("altitude"),
                    "last_seen": last_seen_ms,
                }
                self.sink.on_node(rec)
        except Exception:  # pragma: no cover
            log.exception("sync nodes error")

    def _ward_channel_index(self):
        """Local channel index of the server's 'Wardriving' channel (or None).

        Tapbacks reply on the same channel the report rode, matched by NAME on
        the server node (channel indices are per-node; the name/PSK identify it).
        """
        iface = self.iface
        if iface is None:
            return None
        node = getattr(iface, "localNode", None) or iface
        channels = getattr(node, "channels", None)
        if not channels:
            return None
        want = (getattr(self, "ward_channel_name", None) or "Wardriving").lower()
        for idx, c in enumerate(channels):
            if c is None:
                continue
            try:
                if (getattr(c.settings, "name", "") or "").lower() == want:
                    return idx
            except Exception:
                continue
        return None

    def _is_self_node(self, node_num: int) -> bool:
        """Whether node_num is this radio (the server's own ear) — used to route
        its own DeviceMetrics into the utilization gate."""
        try:
            info = getattr(self.iface, "myInfo", None)
            return bool(info and int(info.my_node_num) == int(node_num))
        except Exception:
            return False

    def _grade_heard_dot(self, packet: dict, guid_v2) -> None:
        """Grade the client's dot green when the server ear hears its packet.

        Gregory 2026-12-09: "Precision matters to the client to allow it to
        generate a dot, but if one is sent, it had better be able to reach the
        server ear." The client applied its own precision gate when it DECIDED
        to make the dot; once the dot is on air, the ear hearing it IS the
        coverage confirmation. This runs BEFORE the PRECISION GATE in _handle so
        a heard dot grades green regardless of the packet's reported GPS
        precision (the gate's precision_bits polarity was also inverted, which
        previously dropped full-precision positions like precision_bits=32).

        Two join keys, tried in order:
          * pkt_id join — the client stamped this packet's mesh id on its dot as
            the ackId (contract v0 / legacy). grade_dot flips the exact dot.
          * guid join — a v2 survey ping rides `2|<guid>`; the mesh assigns the
            packet id at transmit and the client never learns it, so v2 dots
            carry no pkt_id. The guid IS the join key (grade_dot_by_guid).

        Non-fatal: a grading failure never breaks ingest (the observation is
        still retained as evidence).
        """
        _pkt_id = int(packet.get("id", 0) or 0)
        _sink_db = getattr(self.sink, "db", None)
        if _sink_db is None:
            return

        def _invalidate():
            _cov = getattr(self.sink, "coverage", None)
            if _cov is not None:
                _cov._invalidate_replay_cache()
            _hc = getattr(self.sink, "hot_cache", None)
            if _hc is not None:
                _hc.invalidate()

        try:
            from . import dot_cells as _dc
        except Exception:
            log.exception("dot grading import failed (non-fatal)")
            return

        # pkt_id join (legacy / contract v0)
        if _pkt_id:
            try:
                _dc.grade_dot(_sink_db, _pkt_id, _dc.GRADE_GREEN, on_change=_invalidate)
            except Exception:
                log.exception("dot grading (green) failed (non-fatal)")

        # guid join (contract v2) — the mesh assigns the pkt id, client never learns it
        if guid_v2:
            try:
                if _dc.grade_dot_by_guid(_sink_db, guid_v2, _dc.GRADE_GREEN,
                                         on_change=_invalidate):
                    log.info("GUID-GRADE: dot graded green by guid=%s pkt=%s",
                             guid_v2, _pkt_id)
            except Exception:
                log.exception("dot grading (guid) failed (non-fatal)")

    def _handle(self, packet=None, interface=None):
        try:
            if not packet:
                return
            self._note_rx()          # link-liveness stamp: ANY decoded packet counts
            decoded = packet.get("decoded") or {}
            portnum = decoded.get("portnum", "")

            # TELEMETRY_APP (67): DeviceMetrics carry channel utilization — the
            # signal the smart-ping gate and Tapback throttling need. Store per
            # node; when it is the EAR's OWN node, feed the utilization gate so
            # the server can hold RF tapbacks under congestion (spec R11/O4).
            if portnum == "TELEMETRY_APP":
                m = _metrics.parse_device_metrics(decoded)
                if m:
                    from_mesh = int(packet.get("from", 0))
                    sink = getattr(self, "sink", None)
                    self_node = self._is_self_node(from_mesh)
                    if sink is not None and callable(getattr(sink, "on_node_metrics", None)):
                        sink.on_node_metrics(from_mesh, m, source=("self" if self_node else "rf"))
                    elif sink is not None:
                        with contextlib.suppress(Exception):
                            sink.db.add_node_metrics(from_mesh, m)
                    if self_node and m.get("channel_util") is not None:
                        _metrics.note_utilization(m["channel_util"])
                return

            if portnum not in ("POSITION_APP", "NEIGHBORINFO_APP", "MAP_REPORT_APP", "TEXT_MESSAGE_APP"):
                return

            # Update the transmitting node's position (for node markers).
            # POSITION_APP is node telemetry — it updates the node badge
            # but does NOT create a coverage grid cell. Grid cells only come
            # from wardriving reports (client nodes hearing other nodes).
            from_mesh = int(packet.get("from", 0))
            user = packet.get("user") or {}
            pos = decoded.get("position") or {}
            lat_i = pos.get("latitudeI")
            lon_i = pos.get("longitudeI")
            # v104 human-readable position: TEXT_MESSAGE_APP body `0|lat|lon`
            # (agreed contract — no WDRV prefix, no node id). The decoded dict
            # carries the body in decoded["text"] for this portnum. Parse it
            # into coordinates when the packet has no position protobuf.
            text_contract = False
            guid_v2 = None
            anon_token = None   # optional 4th field of the v0/v1 body (t_861750f8)
            if portnum == "TEXT_MESSAGE_APP" and (lat_i is None or lon_i is None):
                raw_body = decoded.get("text") or decoded.get("payload")
                if isinstance(raw_body, (bytes, bytearray)):
                    body = bytes(raw_body).decode("utf-8", "replace").strip()
                else:
                    body = str(raw_body or "").strip()
                m = _POS_TEXT_RE.match(body)
                if m:
                    text_contract = True
                    # Optional anonymous session token (`0|lat|lon|<tok>`);
                    # None for 3-field bodies = today's behavior unchanged.
                    anon_token = m.group(3) or None
                    try:
                        lat_f = float(m[1]); lon_f = float(m[2])
                        lat_i = round(lat_f * 1e7); lon_i = round(lon_f * 1e7)
                    except (TypeError, ValueError):
                        lat_i = lon_i = None
                else:
                    # v2 (t_db1a19b3): opaque-guid survey body. Register as a
                    # wardriving report (tapback-eligible, leak-guarded) but
                    # carry NO coordinates — the position join happens ONLY
                    # server-side via the internet-registered guid store below.
                    guid_v2 = parse_guid_body(body)
                    if guid_v2 is not None:
                        text_contract = True
            # v2 resolve: a guid the server has never been told about over the
            # internet (offline server, spoofed/stale guid) resolves to nothing
            # — it must paint no cell and draw no badge. Its node badge is
            # skipped too: without coords there is nothing to place, and on_node
            # below would be a no-op pass anyway (no lat/lon).
            _v2_resolved = None
            if guid_v2 is not None:
                _reg = getattr(self, "guid_registry", None)
                if _reg is not None:
                    _v2_resolved = _reg.resolve(guid_v2)
                    if _v2_resolved is not None:
                        lat_i = round(_v2_resolved[0] * 1e7)
                        lon_i = round(_v2_resolved[1] * 1e7)
            if guid_v2 is not None and _v2_resolved is None:
                # A v2 survey body whose guid the server has never been told
                # about over the internet (offline server / spoofed / stale).
                # No coordinates exist for it, so: no badge, no cell, no
                # tapback. Silent by design (t_db1a19b3) — reacting would
                # itself be a privacy signal ("this guid is valid").
                return
            # PRIMARY-LEAK gate (user 2026-10-19, incident 🍳 568772415): survey
            # location text MUST ride the private Wardriving secondary channel.
            # A `0|lat|lon` seen on channel 0 means the sender's radio lacks the
            # Wardriving channel config (or a pre-v153 client fell back to
            # PRIMARY) — that is live LOCATION DATA on the public default. Drop
            # it entirely (no badge, no cell, no tapback), log the leak, and DM
            # the leaking node a rate-limited provisioning notice so a human
            # watching that node's app learns why the map ignores them.
            # v2 extends the guard to `2|guid` bodies (t_db1a19b3): a v2 client
            # on PRIMARY still signals a missing Wardriving channel config.
            if text_contract and int(packet.get("channel", 0) or 0) == 0:
                log.info("PRIMARY-LEAK: dropped survey text actor=%s ch=0 body=%r",
                         from_mesh, decoded.get("text"))
                _notice_channel_missing(self.iface, from_mesh, packet)
                return
            # Diagnostic (WARD_TAPBACK_ANY): react to ANY text on the Wardriving
            # channel, not just the `0|lat|lon` contract. Lets a message the user
            # sends FROM their app be tapped back — a parent the app certainly
            # holds — separating reaction DELIVERY from reaction RENDERING.
            if (
                portnum == "TEXT_MESSAGE_APP"
                and not text_contract
                and _tapback.any_text_enabled()
            ):
                _wch = self._ward_channel_index()
                _wch_i = _wch if _wch is not None else 0
                if int(packet.get("channel", -1) or -1) == int(_wch if _wch is not None else -1):
                    _raw = decoded.get("text") or decoded.get("payload") or b""
                    _txt = (
                        bytes(_raw).decode("utf-8", "replace")
                        if isinstance(_raw, (bytes, bytearray))
                        else str(_raw)
                    ).strip()
                    _tapback.queue_reaction(
                        self.iface, glyph=_tapback.EMOJI_NEXT, dest_num=from_mesh,
                        reply_id=int(packet.get("id", 0) or 0), channel_index=_wch_i,
                        desc=f"any-text reaction reply={int(packet.get('id', 0) or 0)}",
                    )
                    _tapback.queue_text(
                        self.iface, channel_index=_wch_i, text=f"server ack: {_txt[:80]}",
                    )
                    log.info("TEST: WARD_TAPBACK_ANY replied (text+reaction) to body=%r ch=%s", _txt, _wch_i)
                    return
            if lat_i is not None and lon_i is not None:
                node = {
                    "node_num": from_mesh,
                    "long_name": user.get("longName") or user.get("id"),
                    "short_name": user.get("shortName"),
                    "last_lat": lat_i / 1e7,
                    "last_lon": lon_i / 1e7,
                    "last_alt": pos.get("altitude"),
                    "last_seen": int(time.time() * 1000),
                }
                self.sink.on_node(node)

            # Only NEIGHBORINFO_APP and MAP_REPORT_APP create coverage observations.
            # POSITION_APP is also made coverage-bearing when it has a position:
            # the server's OWN RF ear hearing a node at a location IS coverage
            # confirmation (RX) — the server is itself a listener node, so a
            # node it receives at position P is in server coverage at P. We no
            # longer hold POSITION_APP record_only when a position is present
            # (that made server-heard nodes never confirm their own cells).
            # Skip entirely without coordinates — nothing to place.
            if lat_i is None or lon_i is None:
                return

            # STANDARD POSITIONS (t_30402981): record a POSITION_APP standard
            # position in its dedicated table BEFORE any paint decision — the
            # precision floor below gates painting only, never recording, and
            # the sibling admin-toggle card owns painting. RF only: a packet
            # flagged via MQTT is never written. Provenance is stamped here,
            # at ingest: the server ear heard it -> src='ear'. Server-clock
            # stamp (ts and received_at both from the server clock, per the
            # t_cb1b4a73 discipline). Best-effort: a record failure must never
            # break the badge / coverage paths below.
            if portnum == "POSITION_APP" and not _packet_via_mqtt(packet):
                try:
                    _db = getattr(self.sink, "db", None)
                    if _db is not None and hasattr(_db, "add_standard_position"):
                        _now = int(time.time() * 1000)
                        _db.add_standard_position(
                            from_mesh, lat_i / 1e7, lon_i / 1e7,
                            src="ear", ts=_now, received_at=_now,
                            lat_i=int(lat_i), lon_i=int(lon_i),
                            precision_bits=pos.get("precisionBits"),
                            snr=_packet_metric(packet, "rxSnr"),
                            rssi=_packet_metric(packet, "rxRssi"),
                            alt=pos.get("altitude"),
                            pkt_id=int(packet.get("id", 0) or 0) or None,
                            listener_node=(self.iface.myInfo.my_node_num
                                           if (self.iface and self.iface.myInfo) else None),
                            paint_ok=position_is_precise(
                                lat_i, lon_i, precision_bits=pos.get("precisionBits")),
                        )
                except Exception:
                    log.exception("standard_position (ear) record failed (non-fatal)")

            # ── DOT GRADING RUNS FIRST, INDEPENDENT OF THE PRECISION GATE ──
            # (Gregory 2026-12-09): "Precision matters to the client to allow it
            # to generate a dot, but if one is sent, it had better be able to
            # reach the server ear." The client already applied its own precision
            # gate when it DECIDED to make the dot; once the dot is on air, the
            # server ear hearing that packet IS the coverage confirmation and must
            # grade the client's dot green via the exact pkt_id / guid join.
            # Previously the PRECISION GATE below `return`ed on an imprecise
            # position BEFORE this grading ran, so a heard dot could never green
            # (and the gate's precision_bits polarity was inverted — see
            # position_is_precise). Grading first fixes both: a sent dot the ear
            # hears grades green regardless of the packet's reported GPS precision.
            self._grade_heard_dot(packet, guid_v2)

            # PRECISION GATE (user 2026-10-14): an imprecise report (effective GPS
            # resolution > PRECISION_FLOOR_M) may NOT paint a map cell — the node is
            # not demonstrably at that 300 m cell. The node BADGE was already recorded
            # above (on_node). Drop the coverage observation so the report never
            # becomes a cell. Trust an explicit precision_bits over the inferred
            # lattice when the packet supplies one.
            # NOTE: this gate now only controls whether the raw OBSERVATION paints a
            # standalone cell (legacy path). It no longer blocks dot grading — that
            # already happened above via _grade_heard_dot(), per Gregory's rule that
            # a sent dot the ear hears must be able to reach green.
            _pb = pos.get("precisionBits")
            if not position_is_precise(lat_i, lon_i, precision_bits=_pb):
                if _precision_gate_log_ok(from_mesh):
                    log.info("PRECISION-GATE: dropped coverage for actor=%s pbits=%s res=%.1fm src=%s",
                             from_mesh, _pb, reported_precision_m(lat_i, lon_i), portnum)
                return

            record_only = False

            # Server tapback (toggled): decide BEFORE recording whether this cell
            # was already green — 🟢 for the report that first greens it, 🟡 after.
            tb_on = _tapback.enabled()
            first_in_cell = None
            if tb_on:
                _look = getattr(self.sink, "cell_has_proven", None)
                if callable(_look):
                    try:
                        first_in_cell = not _look(lat_i / 1e7, lon_i / 1e7)
                    except Exception:
                        first_in_cell = None

            obs = {
                "ts": int(time.time() * 1000),
                "src": "rf",
                "actor_node": from_mesh,
                "listener_node": self.iface.myInfo.my_node_num if (self.iface and self.iface.myInfo) else None,
                "lat": lat_i / 1e7 if lat_i else None,
                "lon": lon_i / 1e7 if lon_i else None,
                "alt": float(pos.get("altitude", 0) or 0),
                "rssi": float(packet.get("rxRssi", 0) or 0),
                "snr": float(packet.get("rxSnr", 0) or 0),
                # Hops USED (0 = direct, NULL = unknown). hopStart is the
                # packet's INITIAL hop budget (default 3/7), hopLimit what
                # remains after relaying — the difference is how many relays
                # actually carried it. Storing hopStart alone (the old bug)
                # made every ear row look like a 3/7-hop packet, so max_hops
                # filters could never trust the column.
                "hops": _used_hops(packet),
                "portnum": portnum,
                # Wire contract the report rode: "0" (legacy coords on air) or
                # "2" (guid; coords resolved server-side from the internet
                # store). Carried so recon + diagnosis can tell the two apart
                # and the privacy property is auditable per row. Non-DB field.
                "contract_v": "2" if guid_v2 else "0",
                "survey_guid": guid_v2,
                # Anonymous session token from the optional 4th field of the
                # v0/v1 text body (`0|lat|lon|<tok>`, kanban t_861750f8). Lets
                # the server correlate one session's pings without treating the
                # on-air node identity as the correlation key. None when the
                # body carried no token (3-field = unchanged v0 behavior).
                # Persisted on observations.anon_token (nullable).
                "anon_token": anon_token,
                # INTERNET-PAIRING GATE (Gregory 2026-12-01): wire version the
                # row rode + the one-way pairing stamp. v2 rows are paired by
                # construction (their coords only ever arrive over the
                # internet); '0'-contract rows start UNPAIRED and the sink
                # decides immediately whether an internet report already
                # matches (paint + stamp 1) or parks the row record-only until
                # the client's report repairs it (see RecordingSink.on_observation
                # and pairing.PairCache).
                "survey_contract": "2" if guid_v2 else "0",
                "survey_paired": 1 if guid_v2 else 0,
                "observer_role": "server",
                # which configured channel this packet arrived on (MeshPacket
                # channel index / hash). Lets us confirm a poll rode the PRIVATE
                # Wardriving channel rather than the primary/default. Not a DB
                # column — carried for live "heard" fan-out + diagnosis.
                "channel": int(packet.get("channel", 0) or 0),
                # mesh packet id — the CLIENT sets this to its requestId (the
                # same value it stores as the dot's ackId), so a wardriver app
                # can green the EXACT dot that produced this packet rather than
                # any dot that merely shares its 300 m grid cell. Not a DB
                # column — carried for live "heard" fan-out + diagnosis.
                "pkt_id": int(packet.get("id", 0) or 0),
                # reported GPS precision reduction (if any); stored so precision
                # is explicit/queryable rather than only inferred (2026-10-14).
                "precision_bits": pos.get("precisionBits"),
            }
            status = self.sink.on_observation(obs, record_only=record_only)

            # DOT GRADING already happened earlier in this method (via
            # _grade_heard_dot), BEFORE the precision gate, so a heard dot grades
            # green regardless of the packet's reported GPS precision (Gregory
            # 2026-12-09). The observation recorded above is the retained evidence;
            # the dot is the paintable artifact. Nothing more to grade here.

            # Server-ack WS event: the ear AFFIRMED this report (green-forming),
            # which is the unofficial server ACK the client uses to promote the
            # matching dot (and its cell) to green. Carry listener_node (ear node)
            # + pkt_id so the client greened only the exact producing dot.
            # DECOUPLED from tapback (Gregory 2026-12-06): server_ack is the
            # dot-promotion mechanism, not just the emoji-reaction feature.
            if status in (COV_RX, COV_BIDIR):
                try:
                    _listener = self.iface.myInfo.my_node_num if (self.iface and self.iface.myInfo) else None
                    self.sink.on_server_ack({
                        "actor_node": from_mesh,
                        "listener_node": _listener,
                        "lat": lat_i / 1e7 if lat_i is not None else None,
                        "lon": lon_i / 1e7 if lon_i is not None else None,
                        "pkt_id": int(packet.get("id", 0) or 0),
                    })
                except Exception:
                    log.exception("server_ack publish failed (non-fatal)")

            # Tapback: only on a wardriving position report the server CONFIRMED
            # by updating the map (green RX/BIDIR), and only when toggled on.
            if tb_on and first_in_cell is not None and status in (COV_RX, COV_BIDIR):
                ch_idx = self._ward_channel_index()
                if _tapback.is_wardriving_position(
                    portnum=portnum, has_position=True, text_contract=text_contract,
                    arrived_channel=int(packet.get("channel", 0) or 0),
                    ward_channel_index=ch_idx,
                ):
                    _tapback.queue_reaction(
                        self.iface, glyph=_tapback.choose_emoji(first_in_cell),
                        dest_num=from_mesh, reply_id=int(packet.get("id", 0) or 0),
                        channel_index=ch_idx if ch_idx is not None else 0,
                        desc=f"tapback reply={int(packet.get('id', 0) or 0)} ch={ch_idx}",
                    )
        except Exception:  # pragma: no cover
            log.exception("handle packet error")


class SerialIngest(MeshIngest):
    """Serial transport: node attached via USB/serial (resolve_serial_port auto-detect)."""

    def __init__(self, sink: ObservationSink, stop_event: threading.Event, port: str = "/dev/ttyUSB0",
                 on_connect=None, backoff_base_s: float = 2.0, backoff_cap_s: float = 60.0,
                 auto_provision: bool = False, configured_port: str | None = None,
                 usb_serial: str | None = None):
        super().__init__(sink, stop_event, on_connect=on_connect,
                         backoff_base_s=backoff_base_s, backoff_cap_s=backoff_cap_s,
                         auto_provision=auto_provision)
        self.configured_port = configured_port or port   # home port; rescans always resolve from this
        self.usb_serial = usb_serial
        self.port = port

    def _describe(self) -> str:
        return f"serial:{self.port}"

    def _device_present(self) -> bool:
        try:
            return os.path.exists(self.port)
        except Exception:
            return False

    def _transport_stale(self) -> str | None:
        """Probe the pyserial fd with a cheap read-only ioctl (FIONREAD).

        After a USB detach / passthrough port reset the fd can hang around
        pointing at a dead tty: the device node still exists and the reader
        thread is still 'alive' (blocked inside read), so the generic probes
        miss it — but the ioctl raises OSError on the stale fd (the exact
        2026-10-24 wedge: node re-registered at 14:35, ingest silent 14:29→
        restart, zero logs because every probe looked healthy).
        """
        ser = getattr(getattr(self, "iface", None), "serial", None)
        if ser is None:
            return None
        try:
            ser.in_waiting
            return None
        except Exception as exc:          # OSError / SerialException on a dead fd
            return f"serial fd probe failed ({type(exc).__name__})"

    def _rescan_target(self):
        # Always re-resolve from the CONFIGURED port, never from wherever the
        # last attempt happened to land. Latching self.port let a boot-time
        # auto-detect strand a server on the wrong radio forever — the
        # 2026-11-11 double-hijack where BOTH ward servers fought over one
        # /dev/ttyACM0 for 6+ h while their own ears (enumerating minutes
        # later) sat unheard.
        resolved = resolve_serial_port(self.configured_port, usb_serial=self.usb_serial)
        if resolved != self.port:
            log.info("Serial ingest: re-resolved target -> %s (configured %s)",
                     resolved, self.configured_port)
            self.port = resolved

    def _build_interface(self):
        from meshtastic.serial_interface import SerialInterface
        return SerialInterface(self.port)


class TCPIngest(MeshIngest):
    """TCP transport: node reachable over the Meshtastic TCP bridge (default port 4403).

    GPLv3-informed: mirrors MeshMonitor direct-TCP + TC2-BBS `type=tcp` via
    meshtastic-python's TCPInterface (hostname:port). No HTTP/websocket proxy.
    """

    def __init__(self, sink: ObservationSink, stop_event: threading.Event, host: str,
                 tcp_port: int = 4403, on_connect=None, backoff_base_s: float = 2.0,
                 backoff_cap_s: float = 60.0, auto_provision: bool = False):
        super().__init__(sink, stop_event, on_connect=on_connect,
                         backoff_base_s=backoff_base_s, backoff_cap_s=backoff_cap_s,
                         auto_provision=auto_provision)
        self.host = host
        self.tcp_port = int(tcp_port)

    def _describe(self) -> str:
        return f"tcp:{self.host}:{self.tcp_port}"

    def _build_interface(self):
        from meshtastic.tcp_interface import TCPInterface
        return TCPInterface(self.host, portNumber=self.tcp_port)


class BLEIngest(MeshIngest):
    """BLE transport: node reachable over Bluetooth. Optional `address` (MAC/nRF
    addr) or a `hint` for scan filtering; None lets meshtastic scan for a node.
    BLEInterface needs `bleak` (added to requirements)."""

    def __init__(self, sink: ObservationSink, stop_event: threading.Event, address: str | None = None,
                 hint: str | None = None, on_connect=None, backoff_base_s: float = 2.0,
                 backoff_cap_s: float = 60.0, auto_provision: bool = False):
        super().__init__(sink, stop_event, on_connect=on_connect,
                         backoff_base_s=backoff_base_s, backoff_cap_s=backoff_cap_s,
                         auto_provision=auto_provision)
        self.address = address
        self.hint = hint

    def _describe(self) -> str:
        return f"ble:{self.address or (self.hint or 'scan')}"

    def _build_interface(self):
        try:
            from meshtastic.ble_interface import BLEInterface
        except Exception:
            raise RuntimeError("BLE transport requires 'bleak'. Run: pip install bleak") from None
        return BLEInterface(address=self.address, hint=self.hint)


#: supported ingest transport modes (serial, tcp, ble) + simulators
TRANSPORTS = ("serial", "tcp", "ble")


class UrbanSimIngest(BaseIngest):
    """Runs the urban Buffalo simulator as a live ingest feed (no device needed).

    Use with WARD_INGEST_MODE=sim-urban. Same downstream pipeline as real RF so
    the grid / WebSocket / PWA map light up with simulated wardrivers driving
    Buffalo streets in & out of coverage pockets.
    """

    def __init__(self, sink: ObservationSink, stop_event: threading.Event, n_drivers: int = 7,
                 seed: int | None = None, tick_s: float = 2.0, emit_interval_s: float = 5.0):
        super().__init__(sink, stop_event)
        from .simulator import UrbanSimulator

        if seed is None:
            seed = 42 if "WARD_SIM_SEED" not in __import__("os").environ else None
        self.sim = UrbanSimulator(sink, n_drivers=n_drivers, seed=seed or 42,
                                  tick_s=tick_s, emit_interval_s=emit_interval_s)
        self.tick_s = tick_s

    def run(self):
        log.info("Urban sim ingest started (%d drivers, seed=%s)", len(self.sim.drivers), self.sim.rng.seed)
        # run in bounded steps at real-time-ish cadence until stopped
        while not self.stop.is_set():
            self.sim.run(10.0, tick_s=self.tick_s)   # advance 10 simulated seconds
            self.stop.wait(0.5)                      # pace the stream (no hard time coupling)


def _locked_tty_identities(proc_locks_text: str | None = None):
    """(st_dev, st_ino) of /dev nodes another process holds with a WRITE lock.

    Reads /proc/locks only — deliberately ZERO-invasive: never *open* a
    candidate port to probe it, because opening toggles DTR/RTS and trips the
    auto-reset circuit of attached boards (ESP32 drops to bootloader, nRF52
    reboots). /proc/locks lines look like:
        12: FLOCK  ADVISORY  WRITE 2188 00:1d:123456 0 EOF
    where the hex maj:min is the device NODE's filesystem (devtmpfs) and the
    third number is the node's inode — the char device's own major:minor is
    deliberately NOT shown (2026-11-12 empirical finding), so match keys are
    (st_dev, st_ino) of the /dev path itself.
    """
    try:
        if proc_locks_text is None:
            with open("/proc/locks", encoding="ascii") as fh:
                proc_locks_text = fh.read()
    except OSError:
        return set()
    held: set[tuple[int, int]] = set()
    for line in proc_locks_text.splitlines():
        parts = line.split()
        # idx: TYPE ADVISORY READ|WRITE PID FS-MAJ:FS-MIN:INODE start end
        if len(parts) < 6 or parts[3] != "WRITE":
            continue
        if parts[1] not in ("FLOCK", "POSIX", "OFDLCK"):
            continue
        ident = parts[5].split(":")
        if len(ident) != 3:
            continue
        try:
            held.add((os.makedev(int(ident[0], 16), int(ident[1], 16)), int(ident[2])))
        except ValueError:
            continue
    return held


def _tty_identity(path: str) -> tuple[int, int] | None:
    """(st_dev, st_ino) of a /dev node — the same key /proc/locks reports —
    or None if unstatable."""
    try:
        st = os.stat(path)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _tty_usb_serial(path: str) -> str | None:
    """Best-effort USB serial-number string behind a tty (walks up sysfs
    parents looking for `serial`). Boards without a serial-string descriptor
    return None."""
    try:
        node = os.path.realpath(path)
    except OSError:
        return None
    d = os.path.join("/sys/class/tty", os.path.basename(node), "device")
    for _ in range(4):
        try:
            with open(os.path.join(d, "serial"), encoding="ascii") as fh:
                s = fh.read().strip()
            return s or None
        except OSError:
            pass
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return None


def resolve_serial_port(port: str, *, exclude_held: bool = True,
                        usb_serial: str | None = None) -> str:
    """Return the serial device that actually has a radio attached.

    The CONFIGURED port always wins while its device node exists — configured
    identity beats auto-detect even against lock/serial hints (warn on a
    definite serial mismatch, keep the configured port regardless).

    When the configured node is absent (boot before USB enumeration, replug
    that moved the minor), auto-detect among common serial device nodes
    (ttyACM* first, then ttyUSB*, then ttyS*) with two hijack guards born of
    the 2026-11-11 double-hijack (both ward servers latched onto one board's
    tty for hours while their own ears went unheard):

    * never pick a port another process currently holds a write lock on
      (two ward servers on one box must not fight over one radio);
    * with `usb_serial` set (WARD_INGEST_USB_SERIAL), only pick the port whose
      USB descriptor carries that serial-number string.

    Falls back to the configured value so an unplugged radio still surfaces a
    clear error on reconnect, rather than the process silently pointing at a
    stale path.
    """
    if port and os.path.exists(port):
        if usb_serial:
            actual = _tty_usb_serial(port)
            if actual and actual.lower() != usb_serial.lower():
                log.warning("Serial ingest: configured port %s has USB serial %r, not %r "
                            "(using configured port anyway)", port, actual, usb_serial)
        return port
    held = _locked_tty_identities() if exclude_held else set()
    import glob
    for pattern in ("/dev/ttyACM*", "/dev/ttyUSB*", "/dev/ttyS*"):
        for cand in sorted(glob.glob(pattern)):
            if _tty_identity(cand) in held:
                log.info("Serial ingest: skipping %s (write-locked by another process)", cand)
                continue
            if usb_serial:
                actual = _tty_usb_serial(cand)
                if (actual or "").lower() != usb_serial.lower():
                    log.info("Serial ingest: skipping %s (USB serial %r != %r)",
                             cand, actual, usb_serial)
                    continue
            log.info("Serial ingest: %r absent; auto-detected attached radio on %s", port, cand)
            return cand
    return port


def _provision_kwargs(env: dict | None = None) -> dict:
    """Pull auto-provision settings from env. `WARD_AUTO_PROVISION=1` enables;
    optional overrides for PSK/name/precision (defaults mirror the client)."""
    env = env or {}
    return {
        "auto_provision": env.get("WARD_AUTO_PROVISION", "0").strip() in ("1", "true", "on", "yes"),
        "ward_psk_hex": env.get("WARD_PSK_HEX") or "c073baf3665ffabeba9c5765b912bbbe",
        "ward_channel_name": env.get("WARD_CHANNEL_NAME") or "Wardriving",
        "ward_precision": int(env.get("WARD_PRECISION", "32")),
    }


def parse_tcp_target(port: str) -> tuple[str, int]:
    """Parse 'host' or 'host:port' → (host, port). Default TCP port 4403
    (standard Meshtastic TCP port, per MeshMonitor direct-TCP guidance)."""
    port = (port or "").strip()
    if not port:
        return "localhost", 4403
    if ":" in port:
        host, _, p = port.rpartition(":")
        return (host, int(p)) if p.isdigit() else (port, 4403)
    return port, 4403


def _apply_provision(ingest, prov: dict):
    """Stash auto-provision settings on the ingest instance (read by
    MeshIngest._provision_wardriving). Generic setattr keeps constructors clean."""
    for k, v in prov.items():
        setattr(ingest, k, v)
    return ingest


def build_ingest(mode: str, sink: ObservationSink, port: str, stop_event: threading.Event,
                 on_connect=None, env: dict | None = None):
    env = env or {}
    prov = _provision_kwargs(env)
    if mode == "tcp" or (mode == "serial" and port and port.startswith(("tcp:", "tcp://"))):
        tgt = port.split("://", 1)[-1].removeprefix("tcp:").split(",", 1)[0]
        host, tcp_port = parse_tcp_target(tgt)
        log.info("TCP ingest: mode=%s host=%s port=%s", mode, host, tcp_port)
        return _apply_provision(TCPIngest(sink, stop_event, host=host, tcp_port=tcp_port, on_connect=on_connect), prov)
    if mode == "ble":
        addr, _, hint = (port or "").partition("|")
        log.info("BLE ingest: mode=%s addr=%r hint=%r", mode, addr or None, hint or None)
        return _apply_provision(BLEIngest(sink, stop_event, address=addr or None, hint=hint or None, on_connect=on_connect), prov)
    if mode == "serial":
        usb_serial = (env.get("WARD_INGEST_USB_SERIAL") or "").strip() or None
        resolved = resolve_serial_port(port, usb_serial=usb_serial)
        log.info("Serial ingest: mode=%s port=%s (%s)", mode, resolved, "resolved" if resolved != port else "as-configured")
        return _apply_provision(SerialIngest(sink, stop_event, port=resolved, configured_port=port,
                                             usb_serial=usb_serial, on_connect=on_connect), prov)
    if mode == "sim-urban":
        return UrbanSimIngest(sink, stop_event)
    return SimIngest(sink, stop_event)
