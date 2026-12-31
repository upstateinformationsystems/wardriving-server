# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Device-metric parsing + channel-utilization gate (smart ping / tapback throttle).

Two responsibilities, both pure enough to unit-test without a radio:

  1. ``parse_device_metrics(decoded)`` — pull Meshtastic ``DeviceMetrics`` out of a
     decoded telemetry packet (handles camelCase or snake_case, deviceMetrics or
     device_metrics) into a normalized dict.

  2. ``UtilizationGate`` — a hysteresis gate over channel-utilization readings so
     callers pause/skip transmission only while the channel is genuinely busy and
     do not flap at the threshold. Defaults: PAUSE at >=25%, RESUME at <=18%
     (official Meshtastic congestion guidance + MeshMonitor's 25% default). The
     gate fails OPEN: an unknown/stale reading never blocks traffic.

Thresholds are env-overridable (WARD_CHUTIL_PAUSE / WARD_CHUTIL_RESUME /
WARD_AIRUTIL_CEILING / WARD_CHUTIL_STALE_S) and clamped to sane ranges.
"""
from __future__ import annotations

import os
import threading
import time

# ── thresholds ────────────────────────────────────────────────────────────────

def _num(name: str, default: float, lo: float, hi: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    try:
        v = float(raw) if raw else default
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


def pause_threshold() -> float:
    """ChUtil %% at/above which transmission pauses (default 25)."""
    return _num("WARD_CHUTIL_PAUSE", 25.0, 1.0, 100.0)


def resume_threshold() -> float:
    """ChUtil %% at/below which a paused gate resumes (default 18, < pause)."""
    r = _num("WARD_CHUTIL_RESUME", 18.0, 0.0, 100.0)
    p = pause_threshold()
    # Hysteresis must be non-inverted: resume <= pause. Clamp if the user inverts.
    return min(r, p)


def airutil_ceiling() -> float:
    """Own-TX airtime %% ceiling (default 8) — secondary 'am I the hog' signal."""
    return _num("WARD_AIRUTIL_CEILING", 8.0, 1.0, 100.0)


def stale_after_s() -> float:
    """A chUtil reading older than this is treated as unknown (default 300 s)."""
    return _num("WARD_CHUTIL_STALE_S", 300.0, 5.0, 86400.0)


# ── parsing ───────────────────────────────────────────────────────────────────

def _get(d: dict, *keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k) is not None:
            return d[k]
    return None


def parse_device_metrics(decoded: dict) -> dict | None:
    """Normalize ``DeviceMetrics`` from a decoded telemetry packet dict.

    Accepts meshtastic-python shapes: ``decoded["telemetry"]["deviceMetrics"]`` or
    ``device_metrics``; field names camelCase or snake_case. Returns a dict with
    any of ``channel_util`` / ``air_util_tx`` / ``battery_level`` / ``voltage``,
    or ``None`` when there is no usable metric.
    """
    if not isinstance(decoded, dict):
        return None
    tel = decoded.get("telemetry") or {}
    dm = _get(tel, "deviceMetrics", "device_metrics") or {}
    if not isinstance(dm, dict) or not dm:
        return None
    out: dict = {}
    ch = _get(dm, "channelUtilization", "channel_utilization")
    air = _get(dm, "airUtilTx", "air_util_tx")
    bat = _get(dm, "batteryLevel", "battery_level")
    volt = _get(dm, "voltage")
    for key, val, cast in (
        ("channel_util", ch, float), ("air_util_tx", air, float),
        ("battery_level", bat, int), ("voltage", volt, float),
    ):
        if val is None:
            continue
        try:
            out[key] = cast(val)
        except (TypeError, ValueError):
            continue
    return out or None


# ── hysteresis gate ───────────────────────────────────────────────────────────

class UtilizationGate:
    """Hysteresis gate over channel-utilization readings.

    ``update(pct, now)`` feeds a reading and returns the (possibly new) paused
    state. Pausing happens at >= pause_threshold; resuming only at <=
    resume_threshold, so a reading oscillating around the pause line does not
    flap. A ``None`` reading (unknown/stale) never changes a decision on its own
    and never blocks (fail-open): ``paused`` is left as-is for reporting, but
    ``blocks()`` returns False when the last reading is unknown/stale.

    Fail-open choice: an unknown metric must not permanently silence the client —
    availability of coverage beats caution when we simply cannot see the channel.
    """

    def __init__(self, pause: float | None = None, resume: float | None = None,
                 stale_after: float | None = None):
        self._pause = pause
        self._resume = resume
        self._stale = stale_after
        self._lock = threading.Lock()
        self.paused = False
        self.last_pct: float | None = None
        self.last_ts: float | None = None

    # resolved thresholds (call-time so env changes / tests are honoured)
    @property
    def pause(self) -> float:
        return self._pause if self._pause is not None else pause_threshold()

    @property
    def resume(self) -> float:
        return self._resume if self._resume is not None else min(resume_threshold(), self.pause)

    @property
    def stale(self) -> float:
        return self._stale if self._stale is not None else stale_after_s()

    def update(self, pct: float | None, now: float | None = None) -> bool:
        """Feed a reading; return the paused state after hysteresis."""
        now = time.time() if now is None else now
        with self._lock:
            if pct is None:
                return self.paused
            try:
                pct = float(pct)
            except (TypeError, ValueError):
                return self.paused
            self.last_pct = pct
            self.last_ts = now
            if not self.paused and pct >= self.pause:
                self.paused = True
            elif self.paused and pct <= self.resume:
                self.paused = False
            return self.paused

    def is_unknown(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        with self._lock:
            return self.last_ts is None or (now - self.last_ts) > self.stale

    def blocks(self, now: float | None = None) -> bool:
        """True only when we should actually hold traffic: paused AND not stale."""
        now = time.time() if now is None else now
        with self._lock:
            if self.last_ts is None or (now - self.last_ts) > self.stale:
                return False        # fail-open on unknown/stale
            return self.paused


# ── process-global gate + provider (wired by the running server) ──────────────

_GATE = UtilizationGate()
_PROVIDER = None  # optional callable() -> pct|None, pulled when no push arrives


def gate() -> UtilizationGate:
    return _GATE


def set_utilization_provider(fn) -> None:
    """Register a pull-source for the ear's own chUtil (e.g. meshtastic-python)."""
    global _PROVIDER
    _PROVIDER = fn


def note_utilization(pct: float | None, now: float | None = None) -> bool:
    """Push a fresh chUtil reading into the gate. Returns paused state."""
    return _GATE.update(pct, now)


def current_utilization(now: float | None = None) -> float | None:
    """Latest known chUtil: the last push, else the provider if set."""
    if _GATE.last_ts is not None:
        return _GATE.last_pct
    if _PROVIDER is not None:
        try:
            pct = _PROVIDER()
        except Exception:
            return None
        if pct is not None:
            _GATE.update(pct, now)
        return pct
    return None


def tx_blocked(now: float | None = None) -> bool:
    """Whether outbound RF (tapbacks) should be held right now."""
    current_utilization(now)   # refresh from provider if we have no push
    return _GATE.blocks(now)


def reset_gate_for_tests() -> None:
    """Test helper: clear gate state + provider."""
    global _GATE, _PROVIDER
    _GATE = UtilizationGate()
    _PROVIDER = None
