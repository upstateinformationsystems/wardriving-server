# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Tiny in-memory token-bucket rate limiter for write/auth endpoints.

Not for multi-process scale (fine here: one waitress process). Keyed by the
request's X-API-Key (client id) or client IP when no key; a per-second burst
and a per-minute cap are both enforced. `WARD_RATE_LIMIT_PER_MIN` sets the
cap (default 120), `WARD_RATE_BURST` sets the burst (default 10).
"""
import threading
import time


class RateLimiter:
    def __init__(self, per_minute: int = 120, burst: int = 10):
        self.per_minute = max(1, int(per_minute))
        self.burst = max(1, int(burst))
        self._lock = threading.Lock()
        self._buckets: dict[str, tuple[float, float]] = {}  # key -> (tokens, last_ts)
        self._minute: dict[str, list[float]] = {}           # key -> [timestamps]

    def _key(self, api_key: str = "", ip: str = ""):
        return api_key or ip or "anon"

    def allow(self, api_key: str = "", ip: str = "") -> bool:
        """Consume one token for the key; True if allowed, False if rate-limited."""
        key = self._key(api_key, ip)
        now = time.monotonic()
        with self._lock:
            # burst bucket (refill over a 1s horizon)
            tokens, last = self._buckets.get(key, (self.burst, now))
            tokens = min(self.burst, tokens + (now - last))
            if tokens < 1:
                self._buckets[key] = (0.0, now)
                return False
            self._buckets[key] = (tokens - 1, now)

            # per-minute sliding window
            ts = self._minute.setdefault(key, [])
            ts[:] = [t for t in ts if now - t < 60.0]
            if len(ts) >= self.per_minute:
                return False
            ts.append(now)
        return True

    def retry_after(self, api_key: str = "", ip: str = "") -> int:
        """Approx seconds until the next token, for the Retry-After header."""
        key = self._key(api_key, ip)
        now = time.monotonic()
        with self._lock:
            tokens, last = self._buckets.get(key, (self.burst, now))
            if tokens >= 1:
                return 0
            return max(1, int(1 - (now - last)))
