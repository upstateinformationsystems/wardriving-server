# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Rate limiter tests: burst + per-minute cap + header."""


from wardriving.ratelimit import RateLimiter


def test_burst_cap():
    rl = RateLimiter(per_minute=1000, burst=3)
    assert rl.allow("a") and rl.allow("a") and rl.allow("a")
    assert not rl.allow("a")  # burst exhausted


def test_per_minute_cap():
    rl = RateLimiter(per_minute=5, burst=5)
    for _ in range(5):
        assert rl.allow("k") is True
    assert rl.allow("k") is False  # minute window full
    # different key unaffected
    assert rl.allow("other") is True


def test_keys_are_independent():
    rl = RateLimiter(per_minute=1000, burst=1)
    assert rl.allow("a") is True
    assert rl.allow("a") is False
    assert rl.allow("b") is True


def test_retry_after_positive_when_limited():
    rl = RateLimiter(per_minute=1000, burst=1)
    rl.allow("x")
    assert not rl.allow("x")
    assert rl.retry_after("x") >= 1


def test_retry_after_zero_when_room():
    rl = RateLimiter(per_minute=1000, burst=5)
    assert rl.retry_after("y") == 0
