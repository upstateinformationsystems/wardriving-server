# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-only
"""Admin-configurable cell-opacity settings (Gregory 2026-12-08).

The opacity LOGIC is unchanged and stays as-is: a cell paints at full
opacity for the dwell period after its last report, then fades linearly to
the floor over the decay period. What changed: the four numbers that define
that curve are admin-configurable and persisted in ``server_config``:

  * ``opacity_full_days``  — full-opacity dwell period   (default 30, 1-365)
  * ``opacity_decay_days`` — linear fade period          (default 30, 1-365)
  * ``opacity_top``        — opacity at the start of decay (default 1.0, 0.1-1.0)
  * ``opacity_floor``      — opacity at the end of decay   (default 0.10, 0.0-1.0,
                             must be <= opacity_top)

The cell AGE-OUT window (a cell older than this restarts its ladder on the
next report instead of promoting) follows the config: dwell + decay, whatever
the admin set (Gregory 2026-12-08).

All three served-grid paths (coverage.cell_opacity, dot_cells._cell_opacity,
hot_cache inline) read from HERE so the map and every code path agree by
construction. Absent config keys fall back to the module defaults, so an
un-configured server behaves exactly as before.
"""
from __future__ import annotations

DAY_MS = 24 * 3600 * 1000

# Defaults = the historical hard-coded values (user 2026-10-11).
DEFAULT_FULL_DAYS = 30.0
DEFAULT_DECAY_DAYS = 30.0
DEFAULT_TOP = 1.0
DEFAULT_FLOOR = 0.10

# Validation ranges (Gregory 2026-12-08): periods 1 day - 365 days;
# top opacity 0.1 - 1.0; floor 0.0 - 1.0 and must be <= top.
MIN_DAYS, MAX_DAYS = 1.0, 365.0
MIN_TOP, MAX_TOP = 0.1, 1.0
MIN_FLOOR, MAX_FLOOR = 0.0, 1.0

# server_config keys.
KEY_FULL_DAYS = "opacity_full_days"
KEY_DECAY_DAYS = "opacity_decay_days"
KEY_TOP = "opacity_top"
KEY_FLOOR = "opacity_floor"


class ConfigError(ValueError):
    """A config value failed validation (admin endpoints surface this)."""


def validate(full_days, decay_days, top, floor) -> dict:
    """Validate + normalize the four values; raise ConfigError on bad input.

    Returns the normalized dict (floats). Cross-field rule: floor <= top.
    """
    def _num(name, v, lo, hi):
        try:
            f = float(v)
        except (TypeError, ValueError):
            raise ConfigError(f"{name} must be a number, got {v!r}")
        if not (lo <= f <= hi):
            raise ConfigError(f"{name} must be between {lo} and {hi}, got {f}")
        return f

    f_days = _num("opacity_full_days", full_days, MIN_DAYS, MAX_DAYS)
    d_days = _num("opacity_decay_days", decay_days, MIN_DAYS, MAX_DAYS)
    t = _num("opacity_top", top, MIN_TOP, MAX_TOP)
    fl = _num("opacity_floor", floor, MIN_FLOOR, MAX_FLOOR)
    if fl > t:
        raise ConfigError(
            f"opacity_floor ({fl}) must be <= opacity_top ({t})")
    return {KEY_FULL_DAYS: f_days, KEY_DECAY_DAYS: d_days,
            KEY_TOP: t, KEY_FLOOR: fl}


class OpacityConfig:
    """The four opacity numbers, read from the DB with fallback to defaults.

    ``db`` is the wardriving DB (has get_config). Reads are cached by the
    DB layer (5 s TTL) and by this object, so the hot serve path never hits
    SQLite per cell. ``invalidate()`` forces the next read to re-query (the
    admin set endpoint calls it so the writer sees its own change at once).
    """

    def __init__(self, db):
        self.db = db
        self._cache = None  # (monotonic, dict)

    def invalidate(self):
        self._cache = None

    def values(self) -> dict:
        """The current four values as floats (defaults where unconfigured)."""
        import time
        now = time.monotonic()
        if self._cache is not None and now - self._cache[0] < 5.0:
            return self._cache[1]
        # Defensive: test fakes / minimal DB stand-ins may not implement the
        # config API at all — serve the historical defaults rather than crash
        # the served path.
        get = getattr(self.db, "get_config", None)
        if get is None:
            vals = {KEY_FULL_DAYS: DEFAULT_FULL_DAYS,
                    KEY_DECAY_DAYS: DEFAULT_DECAY_DAYS,
                    KEY_TOP: DEFAULT_TOP, KEY_FLOOR: DEFAULT_FLOOR}
            self._cache = (now, vals)
            return vals
        vals = {
            KEY_FULL_DAYS: get(KEY_FULL_DAYS, DEFAULT_FULL_DAYS),
            KEY_DECAY_DAYS: get(KEY_DECAY_DAYS, DEFAULT_DECAY_DAYS),
            KEY_TOP: get(KEY_TOP, DEFAULT_TOP),
            KEY_FLOOR: get(KEY_FLOOR, DEFAULT_FLOOR),
        }
        # Defensive: a hand-edited DB row could violate the cross-field rule;
        # clamp the floor to the top rather than serving an impossible curve.
        if vals[KEY_FLOOR] > vals[KEY_TOP]:
            vals[KEY_FLOOR] = vals[KEY_TOP]
        self._cache = (now, vals)
        return vals

    def full_ms(self) -> float:
        return float(self.values()[KEY_FULL_DAYS]) * DAY_MS

    def decay_ms(self) -> float:
        return float(self.values()[KEY_DECAY_DAYS]) * DAY_MS

    def top(self) -> float:
        return float(self.values()[KEY_TOP])

    def floor(self) -> float:
        return float(self.values()[KEY_FLOOR])

    def age_out_ms(self) -> float:
        """Ladder-restart window = dwell + decay (Gregory 2026-12-08)."""
        v = self.values()
        return (float(v[KEY_FULL_DAYS]) + float(v[KEY_DECAY_DAYS])) * DAY_MS

    def opacity(self, last_ts, now_ms) -> float:
        """Map a cell's last-report time to fill opacity (top -> floor).

        Same shape as the historical cell_opacity, but the four numbers come
        from config: full ``top`` for the dwell period, then linear decay to
        ``floor`` over the decay period. Never below floor, never 0.
        """
        if not last_ts:
            return self.floor()
        full = self.full_ms()
        decay = self.decay_ms()
        top = self.top()
        floor = self.floor()
        age = now_ms - last_ts
        if age <= full:
            return top
        t = (age - full) / decay if decay > 0 else 1.0
        return max(floor, round(top - (top - floor) * t, 3))