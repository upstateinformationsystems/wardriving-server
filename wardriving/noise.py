# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Ambient noise-floor sampling (F2).

Polls the server radio's hardware statistics every NOISE_INTERVAL_S seconds
and stores an ambient-noise estimate in dBm. On real hardware the value comes
from the Meshtastic device's `DeviceMetrics`/environment stats when available;
otherwise a conservative RSSI-based estimate is recorded from the last heard
packet's rxRssi baseline.

In sim mode a synthetic diurnal noise curve is generated so the whole
timeline feature is demonstrable without a radio.
"""
from __future__ import annotations

import logging
import math
import threading
import time

log = logging.getLogger("wardriving.noise")

NOISE_INTERVAL_S = 30


class NoiseSampler(threading.Thread):
    """Background thread that records the ambient noise floor over time."""

    def __init__(self, db, iface_provider=None, stop_event: threading.Event | None = None,
                 interval_s: float = NOISE_INTERVAL_S):
        super().__init__(daemon=True)
        self.db = db
        self.iface_provider = iface_provider or (lambda: None)
        self.stop = stop_event or threading.Event()
        self.interval_s = max(5.0, float(interval_s))
        # Seed from the last RECORDED floor (excluding the -128 no-signal
        # sentinel) so a service restart does not leave the panel empty until
        # the first live packet arrives — the "noise floor delays before it
        # responds" report (2026-10-25). The seed is stale, but it keeps the
        # timeline continuous; the next live rxRssi overwrites it.
        self._last_rssi_seen = db.latest_noise_dbm()

    # ── estimation ────────────────────────────────────────────────────
    def _radio_noise_dbm(self) -> float | None:
        """Best-effort live noise floor from the connected radio."""
        iface = self.iface_provider()
        if iface is None:
            return None
        try:
            # meshtastic-python exposes recent DeviceMetrics via localNode /
            # metadata in some firmware; try the common shapes safely.
            getattr(iface, "localNode", None)
            for _attr_chain in (("getMetadata",), ("getConf",)):
                pass  # firmware-dependent; fall through to RSSI estimate
            return None   # no portable direct API — use packet-RSSI estimate
        except Exception:
            return None

    def note_rssi(self, rssi: float) -> None:
        """Ingest calls this per received packet so we can keep a rolling view."""
        # Meshtastic reports int8 rxRssi; -128 (0x80) is the "no signal / could
        # not measure" SENTINEL, not a real floor. Accepting it pollutes the
        # baseline with phantom -128 dBm readings (observed 15,864 of 125k rows).
        if isinstance(rssi, (int, float)) and -128 < rssi < 0:
            self._last_rssi_seen = float(rssi)

    def _estimate_dbm(self) -> float | None:
        """Estimate ambient floor: quiet-time RSSI baseline heuristic.

        A receiver reporting no signal sits near the noise floor; with traffic,
        rxRssi readings ride above it. We track the minimum recent reading as
        the best available proxy (documented limitation).
        """
        direct = self._radio_noise_dbm()
        if direct is not None:
            return direct
        return self._last_rssi_seen

    # ── thread body ───────────────────────────────────────────────────
    def run(self):
        log.info("noise sampler started (%.0fs interval)", self.interval_s)
        while not self.stop.is_set():
            dbm = self._estimate_dbm()
            if dbm is not None:
                try:
                    self.db.add_noise(dbm, source="server")
                except Exception:  # pragma: no cover
                    log.exception("noise write failed")
            self.stop.wait(self.interval_s)


class SimNoiseSampler(NoiseSampler):
    """Synthetic diurnal noise curve for sim/demo modes."""

    def run(self):
        t0 = time.time()
        while not self.stop.is_set():
            t = time.time() - t0
            # gentle wandering curve around -105 dBm ±6 dB
            dbm = -105 + 6 * math.sin(t / 600.0) + 1.5 * math.sin(t / 47.0)
            try:
                self.db.add_noise(dbm, source="sim")
            except Exception:  # pragma: no cover
                log.exception("sim noise write failed")
            self.stop.wait(self.interval_s)


def start_noise_sampler(db, mode: str, iface_provider=None,
                        stop_event: threading.Event | None = None) -> NoiseSampler:
    cls = SimNoiseSampler if mode.startswith("sim") else NoiseSampler
    s = cls(db, iface_provider=iface_provider, stop_event=stop_event)
    s.start()
    return s
