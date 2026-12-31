# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Server-side Meshtastic traceroute (DESIGN: node presence).

A traceroute is a *directed* message the local node originates (allowed in
CLIENT_MUTE — that role only forbids relaying other nodes' packets). It sends a
`TRACEROUTE_APP` RouteDiscovery request to a target node; intermediate nodes
append their id, and the target answers with the route + per-hop SNRs. The reply
arrives on the same `meshtastic.receive` pubsub topic we already ingest.

Rate limiting follows the firmware faithfully (`TraceRouteModule.h/cpp`):
  - `cooldownMs` default 30000 ms between traceroutes (configurable via env
    WARD_TRACEROUTE_COOLDOWN_MS).
  - single in-flight at a time (no parallel traces).
  - invalid node (0 / BROADCAST) and "cannot trace self" are rejected up front.
  - hop-limit + known-node-count scale the response timeout (meshtastic-python
    `sendTraceRoute` semantics).
"""

from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger("wardriving.traceroute")

# Meshtastic firmware defaults
DEFAULT_COOLDOWN_MS = 30000
DEFAULT_HOP_LIMIT = 7
UNK_SNR = -128  # RouteDiscovery SNR sentinel for "unknown" (per meshtastic-python)


class Tracerouter:
    """Runs a Meshtastic traceroute to a node and returns the parsed route.

    `iface_provider` is a callable returning the live meshtastic interface
    (owned by the serial ingest thread), or None in sim mode.
    """

    def __init__(self, iface_provider=None, cooldown_ms: int = DEFAULT_COOLDOWN_MS,
                 hop_limit: int = DEFAULT_HOP_LIMIT, response_timeout_s: float = 20.0):
        self.iface_provider = iface_provider
        self.cooldown_ms = int(cooldown_ms)
        self.hop_limit = int(hop_limit)
        self.response_timeout_s = response_timeout_s
        self._last_ok_ms = 0          # monotonic-ish wall clock ms (like millis())
        self._lock = threading.Lock()
        self._pending_dest = None
        self._response = None
        self._seen_response = threading.Event()
        # Single reusable transmit worker + at-most-one in-flight item. A trace
        # can block inside the meshtastic library's send path (a serial write we
        # cannot interrupt), so a thread PER trace leaked one thread per attempt
        # whenever the send wedged (observed live: 713 traces → 636 live
        # threads). One long-lived worker handler bounds that at one thread.
        self._worker: threading.Thread | None = None
        self._item: tuple | None = None
        self._tx_cv = threading.Condition()

    # ── live capture of the RouteDiscovery reply (via pubsub) ─────────
    def _handle(self, packet=None, interface=None, **kwargs) -> None:
        if not packet or self._pending_dest is None:
            return
        decoded = packet.get("decoded") or {}
        if decoded.get("portnum") != "TRACEROUTE_APP":
            return
        # Ignore anything that neither addresses us nor comes from the trace target.
        if packet.get("to") != self._pending_dest and packet.get("from") != self._pending_dest:
            return
        self._response = self._parse_route_discovery(packet)
        self._seen_response.set()

    def _parse_route_discovery(self, packet: dict) -> dict:
        """Parse the TRACEROUTE_APP payload into route + SNR lists (signed/4)."""
        decoded = packet.get("decoded") or {}
        payload = decoded.get("payload")
        result = {
            "trace_target": packet.get("from"),
            "origin": packet.get("to"),
            "rx_snr": float(packet.get("rxSnr") or 0),
            "hops": int(packet.get("hopStart") or 0),
            "route": [],
            "route_snr": [],
            "error": None,
        }
        if isinstance(payload, str):
            payload = bytes.fromhex(payload) if not payload.endswith("==") else payload
        try:
            from meshtastic.protobuf import mesh_pb2

            rd = mesh_pb2.RouteDiscovery()
            rd.ParseFromString(payload)
            result["route"] = list(rd.route)
            result["route_snr"] = [s / 4.0 for s in rd.snr_towards] if rd.snr_towards else []
        except Exception:
            log.exception("could not parse RouteDiscovery payload")
            result["error"] = "route_parse_failed"
        return result

    # ── public API ────────────────────────────────────────────────────
    def trace(self, node_num: int) -> dict:
        """Run a traceroute to node_num. Returns a dict with ok + result/error."""
        now_ms = int(time.time() * 1000)

        # invalid node
        if node_num is None or node_num in (0, 0xFFFFFFFF, 0x0):
            return {"ok": False, "error": "invalid_node", "message": "Invalid node number"}
        if node_num < 0:
            return {"ok": False, "error": "invalid_node", "message": "Invalid node number"}

        iface = self.iface_provider() if self.iface_provider else None

        with self._lock:
            # cooldown: firmware gates a new trace against lastTraceRouteTime
            if self._last_ok_ms and (now_ms - self._last_ok_ms) < self.cooldown_ms:
                wait_s = (self.cooldown_ms - (now_ms - self._last_ok_ms)) // 1000
                return {
                    "ok": False, "error": "cooldown",
                    "wait_s": int(max(1, wait_s)),
                    "message": f"Please wait {max(1, wait_s)} s between traceroutes (Meshtastic cooldown)",
                }
            # single in-flight: if a trace is still pending (waiting for reply)
            if self._pending_dest is not None:
                return {"ok": False, "error": "in_progress",
                        "message": "A traceroute is already in progress"}

            # cannot trace self
            my_num = None
            if iface is not None:
                try:
                    my_num = iface.myInfo.my_node_num if iface.myInfo else None
                except Exception:
                    my_num = None
            if my_num is not None and node_num == my_num:
                return {"ok": False, "error": "self", "message": "Cannot trace route to self"}

            # must have a live interface to send
            if not iface:
                return {"ok": False, "error": "no_radio",
                        "message": "No radio connected (serial ingest not active)"}

            # start a new trace
            self._last_ok_ms = now_ms
            self._pending_dest = int(node_num)
            self._response = None
            self._seen_response.clear()

        # subscribe for the reply (idempotent) and fire it
        self._subscribe()
        log.info("TraceRoute: starting trace to 0x%08x (hop_limit=%d)", node_num, self.hop_limit)
        try:
            _ok, result = self._run_trace(node_num)
        finally:
            # ALWAYS release the in-flight flag so a hung send/reply can never
            # permanently wedge traceroutes (single-in-flight rule).
            with self._lock:
                self._pending_dest = None
                self._response = None
        return result

    # ── single reusable transmit worker ───────────────────────────────
    # Why: `sendTraceRoute` can block inside the meshtastic library's serial
    # write and cannot be interrupted. Spawning one daemon thread PER trace
    # therefore stranded a thread per attempt whenever the send wedged — seen
    # live as ~1 leaked thread per traceroute (713 traces issued → 636 threads
    # alive, sweep reporting ok:0 for all 114 targets). One long-lived worker
    # consumes the single in-flight item instead, so a wedged send can strand at
    # most ONE thread however many traces are requested.

    def _ensure_worker(self) -> None:
        """Start the shared transmit worker if it is missing or has died."""
        w = self._worker
        if w is None or not w.is_alive():
            self._worker = threading.Thread(
                target=self._worker_loop, name="traceroute-tx", daemon=True)
            self._worker.start()

    def _worker_loop(self) -> None:
        while True:
            with self._tx_cv:
                while self._item is None:
                    self._tx_cv.wait()
                dest, holder, done = self._item
            try:
                self._trace_item(dest, holder)
            except Exception:
                log.exception("traceroute worker error")
                holder["resp"] = {"ok": False, "error": "internal",
                                  "message": "traceroute worker error"}
            finally:
                with self._tx_cv:
                    self._item = None
                done.set()

    def _trace_item(self, dest, holder: dict) -> None:
        """Send one traceroute and wait for its reply (runs on the worker)."""
        self._seen_response.clear()
        try:
            iface = self.iface_provider() if self.iface_provider else None
            if iface is None:
                holder["resp"] = {"ok": False, "error": "no_radio",
                                  "message": "No radio connected"}
                return
            iface.sendTraceRoute(dest, hopLimit=self.hop_limit)
        except Exception:
            log.exception("sendTraceRoute failed")
            holder["resp"] = {"ok": False, "error": "send_failed",
                              "message": "Failed to send traceroute"}
            return
        got = self._seen_response.wait(self.response_timeout_s)
        with self._lock:
            r = self._response
        if got and r:
            r["ok"] = True
            holder["resp"] = r
        else:
            holder["resp"] = {"ok": False, "error": "timeout",
                              "message": f"No traceroute reply within {int(self.response_timeout_s)} s"}

    def live_workers(self) -> int:
        """1 while the shared transmit worker is alive, else 0 (diagnostics)."""
        w = self._worker
        return 1 if (w is not None and w.is_alive()) else 0

    def _run_trace(self, dest):
        """Queue one trace on the shared worker and wait, bounded by a deadline.

        Returns ``(True, result)`` when the worker finished in time, else
        ``(False, error)``. The caller keeps the single-in-flight flag.
        """
        deadline_s = self.response_timeout_s + 3.0
        holder = {"resp": None}
        done = threading.Event()
        with self._tx_cv:
            self._ensure_worker()
            if self._item is not None:
                # A previous send is still occupying the worker — most likely a
                # wedged radio write. Refuse rather than spawn another thread.
                return False, {"ok": False, "error": "busy",
                               "message": "A traceroute send is still in flight "
                                          "(radio send wedged?)"}
            self._item = (dest, holder, done)
            self._tx_cv.notify()
        if not done.wait(deadline_s):
            log.warning(
                "traceroute to 0x%08x still running after %.0fs — the radio send "
                "appears wedged; the shared worker stays occupied (no new threads)",
                dest, deadline_s)
            return False, {"ok": False, "error": "timeout",
                           "message": f"No traceroute reply within {int(deadline_s)} s"}
        return True, holder["resp"] or {"ok": False, "error": "no_reply",
                                        "message": "no reply captured"}

    def _subscribe(self):
        if getattr(self, "_subscribed", False):
            return
        from pubsub import pub
        try:
            pub.subscribe(self._handle, "meshtastic.receive")
            self._subscribed = True
        except ValueError:  # already subscribed
            self._subscribed = True
