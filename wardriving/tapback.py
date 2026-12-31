# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Server-side "tapback" emoji reactions on confirmed wardriving position reports.

When the server RF ear hears a *wardriving position report that updates the map*
(a green / RX coverage status), the server node sends an emoji reaction (a
Meshtastic "tapback") back to the reporting node:

  * ✅  (U+2705)   FIRST report that turns a map cell green
  * 👍 (U+1F44D)  any other valid position report (cell already green)

Wire shape (from the authoritative meshtastic/web proto): ``MeshPacket.decoded``
with ``emoji`` set to a truthy FLAG meaning "the payload is a reaction glyph",
``payload`` = the UTF-8 glyph, and ``reply_id`` = the reacted-to packet id::

    decoded.emoji    = 1                       # flag: payload is a reaction
    decoded.payload  = "\u2705".encode()       # the glyph itself
    decoded.reply_id = <original MeshPacket.id>
    decoded.portnum  = TEXT_MESSAGE_APP

SERVER-SIDE TOGGLE (disable later WITHOUT a code change)::

    WARD_TAPBACK = on   # default (on/1/true/yes -> enabled)
    WARD_TAPBACK = off  # off/0/false/no/disabled -> disabled (no TX at all)

The toggle is read from the environment on every call, so flipping it needs only
an env/config change (or a systemd drop-in) + restart — never a source edit.
"""
from __future__ import annotations

import collections
import logging
import os
import random
import threading
import time

log = logging.getLogger("wardriving.tapback")

# Reaction glyphs. Kept as a single pair so they are trivial to change.
# Drawn from the vendor "renders on device screens" set (MeshMonitor's
# OLED-compatible picker): both ✅ and 👍 are in it, so any client shows them.
EMOJI_FIRST = "\u2705"       # ✅ — first report that greens a cell
EMOJI_NEXT = "\U0001F44D"    # 👍 — subsequent valid report

_OFF_VALUES = {"0", "off", "false", "no", "disabled", "disable", "none"}


def enabled() -> bool:
    """Whether the server should send tapbacks. Env ``WARD_TAPBACK`` (default on)."""
    val = (os.environ.get("WARD_TAPBACK", "on") or "on").strip().lower()
    return val not in _OFF_VALUES


def any_text_enabled() -> bool:
    """Diagnostic mode: react to ANY text on the Wardriving channel.

    Enabled by ``WARD_TAPBACK_ANY`` (on/1/true/yes), and only while the main
    toggle is on. Used to test the reaction display path with a parent the
    receiving app certainly holds — a message the user sent from their own app.
    """
    v = (os.environ.get("WARD_TAPBACK_ANY") or "").strip().lower()
    return enabled() and v != "" and v not in _OFF_VALUES


def choose_emoji(is_first_in_cell: bool) -> str:
    """✅ for the first report that greens a cell, 👍 for any other valid report."""
    return EMOJI_FIRST if is_first_in_cell else EMOJI_NEXT


# ── outbound queue (mesh rate limiter) ────────────────────────────────
# A Meshtastic radio will not put two packets on the air back-to-back: the
# firmware defers or drops a transmission that follows too closely, and the
# channel is usually still busy rebroadcasting the packet we are reacting to.
# Live proof this matters: a reaction and a text sent together lost the text —
# the 👍 arrived, the message that followed it never did.
#
# So every outbound tapback goes through a single-worker FIFO that leaves at
# least TX_GAP between transmissions. Tunable with WARD_TX_GAP_MS.
_TX_GAP_DEFAULT_S = 3.0

# meshing-around (SpudGunMan) also waits before ANSWERING at all — responseDelay
# = 2.2 s, "delay in seconds for response to avoid message collision/throttling".
# Firing a reply the instant a packet lands collides with the mesh still
# rebroadcasting that packet, so hold every packet-triggered send back instead.
_RESPONSE_DELAY_DEFAULT_S = 2.2


def response_delay_s() -> float:
    """Seconds between hearing a packet and replying to it (WARD_RESPONSE_DELAY_MS)."""
    raw = (os.environ.get("WARD_RESPONSE_DELAY_MS") or "").strip()
    if not raw:
        return _RESPONSE_DELAY_DEFAULT_S
    try:
        return max(0.0, float(raw) / 1000.0)
    except (TypeError, ValueError):
        return _RESPONSE_DELAY_DEFAULT_S


def tx_gap_s() -> float:
    """Minimum seconds between two outbound tapbacks (env ``WARD_TX_GAP_MS``)."""
    raw = (os.environ.get("WARD_TX_GAP_MS") or "").strip()
    if not raw:
        return _TX_GAP_DEFAULT_S
    try:
        return max(0.0, float(raw) / 1000.0)
    except (TypeError, ValueError):
        return _TX_GAP_DEFAULT_S


class _TxQueue:
    """Single-worker FIFO that spaces outbound sends (rate-limit friendly)."""

    def __init__(self) -> None:
        self._q: collections.deque = collections.deque()
        self._cv = threading.Condition()
        self._thread: threading.Thread | None = None
        self._last_tx = 0.0
        self._outstanding = 0

    def submit(self, fn, desc: str = "", not_before: float = 0.0) -> None:
        with self._cv:
            self._q.append((fn, desc, not_before))
            self._outstanding += 1
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="tapback-tx", daemon=True)
                self._thread.start()
            self._cv.notify()

    def pending(self) -> int:
        with self._cv:
            return self._outstanding

    def record_send(self) -> None:
        """Note that the radio transmitted now (external sends + queue alike)."""
        self._last_tx = time.monotonic()

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """Block until every submitted send has run (tests / shutdown)."""
        end = time.monotonic() + timeout
        with self._cv:
            while self._outstanding > 0:
                remaining = end - time.monotonic()
                if remaining <= 0:
                    return False
                self._cv.wait(remaining)
            return True

    def _run(self) -> None:
        while True:
            with self._cv:
                while not self._q:
                    self._cv.wait()
                fn, desc, not_before = self._q.popleft()
            target = max(self._last_tx + tx_gap_s(), not_before or 0.0)
            wait = target - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                fn()
                log.info("tapback tx: %s (held %.1fs)", desc or "send", max(0.0, wait))
            except Exception:  # pragma: no cover - logged, never fatal to ingest
                log.exception("tapback tx failed (%s)", desc)
            finally:
                self._last_tx = time.monotonic()
                with self._cv:
                    self._outstanding -= 1
                    self._cv.notify_all()


_txq = _TxQueue()

# Count of RF sends suppressed by the channel-utilization throttle (spec R11).
_held = [0]


def held_count() -> int:
    """How many RF sends the chUtil throttle has suppressed this process."""
    return _held[0]


def reset_held() -> None:
    _held[0] = 0


def submit_send(fn, desc: str = "", respond: bool = False) -> None:
    """Queue an outbound send, spaced from the previous transmission.

    Returns immediately: the ingest thread must not block on the mesh rate
    limiter. ``fn`` is invoked by the single tx worker. Pass ``respond=True`` for
    anything triggered by a packet we just heard — it is then also held back by
    the response delay, so we never transmit into the packet's own rebroadcast.

    Channel-utilization throttle (spec R11): while the channel is congested the
    send is SUPPRESSED (not queued) so position/coverage traffic gets the airtime.
    The gate fails OPEN when the metric is unknown/stale, so this is a no-op until
    the ear reports utilisation.
    """
    try:
        from . import metrics as _metrics
        if _metrics.tx_blocked():
            _held[0] += 1
            log.info("tapback HELD (chUtil throttle): %s", desc or "send")
            return
    except Exception:
        log.debug("tapback throttle probe failed", exc_info=True)
    nb = time.monotonic() + response_delay_s() if respond else 0.0
    _txq.submit(fn, desc, nb)


def pending_sends() -> int:
    """Sends still queued or in flight (diagnostics/tests)."""
    return _txq.pending()


def wait_idle(timeout: float = 5.0) -> bool:
    """Block until the outbound queue is empty (tests / clean shutdown)."""
    return _txq.wait_idle(timeout)


def record_external_send() -> None:
    """Mark 'the radio just transmitted' for anything sent OUTSIDE the queue.

    Mirrors MeshMonitor's ``MessageQueueService.recordSend()``: a send that
    bypasses the queue (a one-shot diagnostic, an admin call) still has to hold
    back the next queued transmission, or the queue would happily fire a packet
    straight into the airtime the radio is still using.
    """
    _txq.record_send()


def queue_reaction(iface, *, glyph: str, dest_num: int, reply_id: int,
                   channel_index: int, desc: str = "", respond: bool = True) -> bool:
    """Enqueue a reaction (spaced by the tx gap) instead of sending inline.

    Returns True once queued (truthy so callers/tests can assert enqueue).
    """
    submit_send(
        lambda: maybe_react(iface, glyph=glyph, dest_num=dest_num,
                            reply_id=reply_id, channel_index=channel_index),
        desc or f"reaction {glyph} reply={reply_id}",
        respond=respond,
    )
    return True


def queue_text(iface, *, channel_index: int, text: str, desc: str = "",
               respond: bool = True) -> None:
    """Enqueue a plain broadcast text (spaced by the tx gap)."""
    submit_send(
        lambda: send_broadcast_text(iface, channel_index=channel_index, text=text),
        desc or f"text {text[:24]!r}",
        respond=respond,
    )


def is_wardriving_position(
    *,
    portnum: str,
    has_position: bool,
    text_contract: bool,
    arrived_channel: int | None,
    ward_channel_index: int | None,
) -> bool:
    """Whether this packet is a *wardriving* position report (vs. unrelated mesh traffic).

    Two accepted signatures:
      * ``text_contract`` — a TEXT_MESSAGE_APP body matching the ``0|lat|lon``
        wardriving survey contract (unambiguous, channel-independent), or
      * a POSITION_APP that arrived on the server's own "Wardriving" channel.
    The server ear hears lots of unrelated nodes on the primary channel; without
    this filter every position report on the mesh would get a reaction.
    """
    if not has_position:
        return False
    if text_contract:
        return True
    if ward_channel_index is None:
        return False
    return portnum == "POSITION_APP" and arrived_channel == ward_channel_index


def build_reaction_packet(
    channel_index: int,
    dest_num: int,
    reply_id: int | None,
    glyph: str,
    packet_id: int | None = None,
):
    """Build the MeshPacket that carries a tapback reaction (does NOT send it)."""
    from meshtastic.protobuf import mesh_pb2, portnums_pb2

    mp = mesh_pb2.MeshPacket()
    mp.channel = int(channel_index or 0)
    mp.id = int(packet_id if packet_id is not None else random.randint(1, 0x7FFFFFFF)) & 0xFFFFFFFF
    mp.decoded.payload = glyph.encode("utf-8")
    mp.decoded.portnum = portnums_pb2.PortNum.TEXT_MESSAGE_APP
    mp.decoded.emoji = 1  # flag: the payload is a reaction glyph, not message text
    if reply_id:
        mp.decoded.reply_id = int(reply_id) & 0xFFFFFFFF
    return mp


# Broadcast address — a tapback rides the channel as a broadcast, not a unicast.
BROADCAST_NUM = 0xFFFFFFFF


def send_reaction(iface, *, channel_index: int, dest_num: int, reply_id: int | None, glyph: str):
    """Transmit a tapback reaction on ``channel_index`` via ``iface``.

    The reaction goes to the BROADCAST address on the channel — matching the
    official client (`SendTextUseCase` defaults ``destination`` to "broadcast").
    A tapback is a channel message, not a unicast: sending it to one node num
    relies on a route the server does not have, so it never leaves the radio.
    ``dest_num`` is the author being reacted to (kept for logging only).

    Uses ``iface._sendPacket`` (the documented lower-level send) because
    ``sendData`` offers no way to set the ``emoji`` flag.
    """
    pid = None
    gen = getattr(iface, "_generatePacketId", None)
    if callable(gen):
        try:
            pid = gen()
        except Exception:
            pid = None
    mp = build_reaction_packet(channel_index, dest_num, reply_id, glyph, packet_id=pid)
    iface._sendPacket(mp, BROADCAST_NUM, wantAck=False)
    record_external_send()
    return mp


def send_broadcast_text(iface, *, channel_index: int, text: str, packet_id: int | None = None):
    """Send a PLAIN text broadcast on ``channel_index`` (emoji flag NOT set).

    Used by the ``WARD_SAY_ONCE`` one-shot diagnostic to prove the server node can
    TRANSMIT on a given channel (e.g. the Wardriving channel). Returns the packet.
    """
    from meshtastic.protobuf import mesh_pb2, portnums_pb2

    mp = mesh_pb2.MeshPacket()
    mp.channel = int(channel_index or 0)
    pid = packet_id
    if pid is None:
        gen = getattr(iface, "_generatePacketId", None)
        if callable(gen):
            try:
                pid = gen()
            except Exception:
                pid = None
    if pid is None:
        pid = random.randint(1, 0x7FFFFFFF)
    mp.id = int(pid) & 0xFFFFFFFF
    mp.decoded.payload = text.encode("utf-8")
    mp.decoded.portnum = portnums_pb2.PortNum.TEXT_MESSAGE_APP
    iface._sendPacket(mp, BROADCAST_NUM, wantAck=False)
    record_external_send()
    log.info("broadcast text sent ch=%s id=0x%08x %r", channel_index, mp.id, text[:60])


def send_dm_text(iface, *, dest_num: int, channel_index: int, text: str):
    """Send a PLAIN text DIRECT MESSAGE to ``dest_num`` on ``channel_index``.

    Used by the PRIMARY-LEAK gate (2026-10-19) to tell a misprovisioned node's
    owner WHY the map ignores their location: the notice must ride the channel
    the node can actually hear (its primary), and it goes to THAT node only —
    never a public broadcast, so the mesh is not spammed. Best-effort: if the
    router has no route to the client the packet simply dies silently.
    """
    from meshtastic.protobuf import mesh_pb2, portnums_pb2

    mp = mesh_pb2.MeshPacket()
    mp.channel = int(channel_index or 0)
    pid = None
    gen = getattr(iface, "_generatePacketId", None)
    if callable(gen):
        try:
            pid = gen()
        except Exception:
            pid = None
    if pid is None:
        pid = random.randint(1, 0x7FFFFFFF)
    mp.id = int(pid) & 0xFFFFFFFF
    mp.decoded.payload = text.encode("utf-8")
    mp.decoded.portnum = portnums_pb2.PortNum.TEXT_MESSAGE_APP
    iface._sendPacket(mp, int(dest_num) & 0xFFFFFFFF, wantAck=False)
    record_external_send()
    log.info("DM text sent ->!0x%08x ch=%s id=0x%08x %r",
             int(dest_num) & 0xFFFFFFFF, channel_index, mp.id, text[:60])
    return mp


def maybe_react(
    iface,
    *,
    glyph: str,
    dest_num: int,
    reply_id: int | None,
    channel_index: int,
) -> object | None:
    """Send ``glyph`` back to ``dest_num`` if the toggle is on and iface is live.

    Never raises: a tapback failure must never break ingestion of the report.
    Returns the sent MeshPacket, or None when disabled / unavailable / failed.
    """
    if not enabled():
        return None
    if iface is None or dest_num is None:
        return None
    try:
        mp = send_reaction(iface, channel_index=channel_index, dest_num=int(dest_num),
                           reply_id=reply_id, glyph=glyph)
        log.info("tapback: sent %s to node %s (reply_id=%s ch=%s id=0x%08x)",
                 glyph, dest_num, reply_id, channel_index, mp.id)
        return mp
    except Exception:
        log.exception("tapback: send failed (continuing)")
        return None
