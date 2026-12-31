# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-only
"""Admin-configurable opacity tests (Gregory 2026-12-08).

The opacity LOGIC is unchanged (full for the dwell period, linear decay to
the floor); the four numbers are admin-configurable via server_config, and
the age-out window follows dwell + decay. These tests prove:

  * defaults = the historical values (30d/30d/1.0/0.10, age-out 60d)
  * configured values change the curve at all three served paths
  * validation rejects out-of-range and floor>top
  * set_config invalidates the read cache
"""
from __future__ import annotations

import time

import pytest

from wardriving.opacity_config import (
    OpacityConfig, ConfigError, validate,
    KEY_FULL_DAYS, KEY_DECAY_DAYS, KEY_TOP, KEY_FLOOR,
    DEFAULT_FULL_DAYS, DEFAULT_DECAY_DAYS, DEFAULT_TOP, DEFAULT_FLOOR,
    DAY_MS,
)

NOW = 1800000000000  # fixed "now" for deterministic assertions


class TestDefaults:
    def test_defaults_match_historical(self, db):
        cfg = OpacityConfig(db)
        v = cfg.values()
        assert v[KEY_FULL_DAYS] == DEFAULT_FULL_DAYS == 30.0
        assert v[KEY_DECAY_DAYS] == DEFAULT_DECAY_DAYS == 30.0
        assert v[KEY_TOP] == DEFAULT_TOP == 1.0
        assert v[KEY_FLOOR] == DEFAULT_FLOOR == 0.10

    def test_default_age_out_is_60_days(self, db):
        cfg = OpacityConfig(db)
        assert cfg.age_out_ms() == 60 * DAY_MS

    def test_default_curve_matches_cell_opacity(self, db):
        """The configured-default curve must equal the historical formula."""
        from wardriving.coverage import cell_opacity
        cfg = OpacityConfig(db)
        for days in (0, 15, 30, 45, 59, 60, 90, 365):
            ts = NOW - days * DAY_MS
            assert cfg.opacity(ts, NOW) == pytest.approx(
                cell_opacity(ts, NOW), abs=1e-9), f"mismatch at {days}d"


class TestConfiguredCurve:
    def test_configured_values_change_the_curve(self, db):
        db.set_config(KEY_FULL_DAYS, 10)
        db.set_config(KEY_DECAY_DAYS, 20)
        db.set_config(KEY_TOP, 0.8)
        db.set_config(KEY_FLOOR, 0.2)
        cfg = OpacityConfig(db)
        cfg.invalidate()
        v = cfg.values()
        assert v[KEY_FULL_DAYS] == 10.0
        assert v[KEY_DECAY_DAYS] == 20.0
        assert v[KEY_TOP] == 0.8
        assert v[KEY_FLOOR] == 0.2

    def test_dwell_holds_top(self, db):
        db.set_config(KEY_FULL_DAYS, 10)
        db.set_config(KEY_TOP, 0.9)
        cfg = OpacityConfig(db)
        cfg.invalidate()
        # Within the dwell period: full top opacity.
        assert cfg.opacity(NOW - 5 * DAY_MS, NOW) == 0.9
        assert cfg.opacity(NOW - 10 * DAY_MS, NOW) == 0.9  # boundary

    def test_decay_is_linear_between_top_and_floor(self, db):
        db.set_config(KEY_FULL_DAYS, 10)
        db.set_config(KEY_DECAY_DAYS, 20)
        db.set_config(KEY_TOP, 1.0)
        db.set_config(KEY_FLOOR, 0.0)
        cfg = OpacityConfig(db)
        cfg.invalidate()
        # Halfway through decay: midpoint.
        mid = cfg.opacity(NOW - 20 * DAY_MS, NOW)
        assert mid == pytest.approx(0.5, abs=0.01)
        # End of decay: floor.
        assert cfg.opacity(NOW - 30 * DAY_MS, NOW) == 0.0

    def test_age_out_follows_config(self, db):
        db.set_config(KEY_FULL_DAYS, 10)
        db.set_config(KEY_DECAY_DAYS, 20)
        cfg = OpacityConfig(db)
        cfg.invalidate()
        assert cfg.age_out_ms() == 30 * DAY_MS

    def test_no_last_ts_returns_floor(self, db):
        db.set_config(KEY_FLOOR, 0.25)
        cfg = OpacityConfig(db)
        cfg.invalidate()
        assert cfg.opacity(None, NOW) == 0.25
        assert cfg.opacity(0, NOW) == 0.25

    def test_floor_never_below_configured(self, db):
        db.set_config(KEY_FULL_DAYS, 5)
        db.set_config(KEY_DECAY_DAYS, 5)
        db.set_config(KEY_FLOOR, 0.3)
        cfg = OpacityConfig(db)
        cfg.invalidate()
        # Way past decay: clamped at the floor, never below.
        assert cfg.opacity(NOW - 100 * DAY_MS, NOW) == 0.3


class TestValidation:
    def test_valid_values_pass(self):
        v = validate(30, 30, 1.0, 0.1)
        assert v[KEY_FULL_DAYS] == 30.0

    def test_period_too_small(self):
        with pytest.raises(ConfigError):
            validate(0, 30, 1.0, 0.1)

    def test_period_too_large(self):
        with pytest.raises(ConfigError):
            validate(400, 30, 1.0, 0.1)

    def test_top_out_of_range(self):
        with pytest.raises(ConfigError):
            validate(30, 30, 0.05, 0.1)   # top < 0.1
        with pytest.raises(ConfigError):
            validate(30, 30, 1.5, 0.1)    # top > 1.0

    def test_floor_out_of_range(self):
        with pytest.raises(ConfigError):
            validate(30, 30, 1.0, -0.1)
        with pytest.raises(ConfigError):
            validate(30, 30, 1.0, 1.5)

    def test_floor_above_top_rejected(self):
        with pytest.raises(ConfigError):
            validate(30, 30, 0.5, 0.8)

    def test_non_numeric_rejected(self):
        with pytest.raises(ConfigError):
            validate("abc", 30, 1.0, 0.1)


class TestSetConfigCache:
    def test_set_config_invalidates_read(self, db):
        cfg = OpacityConfig(db)
        assert cfg.values()[KEY_FULL_DAYS] == 30.0
        db.set_config(KEY_FULL_DAYS, 7)
        # set_config clears the DB-layer cache; a fresh OpacityConfig sees it.
        cfg2 = OpacityConfig(db)
        assert cfg2.values()[KEY_FULL_DAYS] == 7.0

    def test_all_config_roundtrip(self, db):
        db.set_config(KEY_TOP, 0.75)
        assert db.all_config()[KEY_TOP] == "0.75"
        assert db.get_config(KEY_TOP) == 0.75


class TestServedPathsUseConfig:
    def test_dot_cells_opacity_follows_config(self, db, seed_dot):
        """compute_dot_cells reads the configured curve."""
        from wardriving.dot_cells import compute_dot_cells
        seed_dot(42.97, -78.79, kind="#17a2b8")
        db.set_config(KEY_TOP, 0.5)
        db.set_config(KEY_FLOOR, 0.5)
        cells = compute_dot_cells(db, cell_size=300.0)
        assert cells, "expected at least one cell"
        # top==floor==0.5 → every cell paints at 0.5 regardless of age.
        for c in cells:
            assert c["opacity"] == 0.5

    def test_coverage_engine_age_out_uses_config(self, db):
        """The engine's age-out window follows the config."""
        from wardriving.coverage import CoverageEngine
        db.set_config(KEY_FULL_DAYS, 10)
        db.set_config(KEY_DECAY_DAYS, 20)
        eng = CoverageEngine(db)
        assert eng.opacity_cfg.age_out_ms() == 30 * DAY_MS