# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Write-invalidated, short-TTL cache for the server's heavy JSON endpoints.

Why: building ``/api/grid``, ``/grid.geojson``, ``/map/<name>.geojson`` and
``/api/nodes`` is CPU-bound (SQLite read + polygon math + ``json.dumps``).
Measured single-core throughput was ~12-17 req/s, so N clients polling every
10 s spent that same core rebuilding byte-identical responses. Sharing one copy
per data change turns N builds into 1.

Correctness comes from the DB write generation (``DB.generation()`` ->
``sqlite3.Connection.total_changes``), NOT the clock: an entry is reused only
while no row has changed since it was built, so a response can never be stale
with respect to ingested data. The TTL is a second, independent bound — it caps
how long a response that embeds wall-clock-derived fields (e.g. a node's
online flag) may be reused, and bounds memory when nothing is writing.

Single-process by design: the REST server, the WebSocket hub and the ingest
worker share one app instance and one DB connection (see ``app.run``), so an
in-process dict is coherent. A multi-process REST tier would need a shared
store — see docs/SCALING.md.
"""
from __future__ import annotations

import os
import threading
import time

DEFAULT_TTL_S = 2.0


def _env_ttl() -> float:
    """TTL from the environment, read per instance so WARD_CACHE_TTL_S=0 (the
    ops/tests escape hatch) takes effect without a reimport."""
    try:
        return float(os.environ.get("WARD_CACHE_TTL_S", str(DEFAULT_TTL_S)))
    except ValueError:
        return DEFAULT_TTL_S


class JsonCache:
    """Thread-safe cache of serialised response bodies keyed by (key, gen).

    ``key`` identifies the endpoint + full query string (so filtered variants
    never collide); ``gen`` is the DB write generation at build time.
    """

    def __init__(self, ttl_s: float | None = None, max_entries: int = 512):
        self.ttl_s = _env_ttl() if ttl_s is None else ttl_s
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._entries: dict = {}
        self.hits = 0
        self.misses = 0

    def get(self, key, gen: int, ttl_s: float | None = None):
        """Return the cached ``(body, mimetype)`` for ``key``, or None on miss.

        A ``ttl_s`` <= 0 disables reuse entirely (the test/ops escape hatch,
        ``WARD_CACHE_TTL_S=0``).
        """
        ttl = self.ttl_s if ttl_s is None else ttl_s
        with self._lock:
            ent = self._entries.get(key)
            if ent is None or ttl <= 0 or ent[1] != gen or (time.time() - ent[0]) > ttl:
                self.misses += 1
                return None
            self.hits += 1
            return ent[2]

    def get_stale(self, key, max_age_s: float):
        """Last KNOWN body for ``key`` regardless of generation — or None if
        absent or older than ``max_age_s``.

        Backs stale-while-revalidate: when a fresh entry is gone (a DB write
        bumped the generation, or the TTL lapsed) but the rebuild is slow
        (``/api/grid`` replay is 10-17 s at current history volume), serving
        the previous server-truth body immediately beats making the client
        block through the rebuild. 2026-11-09 (t_54c99f51): those blocking
        rebuilds exceeded the iOS client's 15 s timeout and drove the visible
        cell-layer drop cycle (native b905885 stopped the client-side wipe;
        this removes the trigger). ``max_age_s <= 0`` disables reuse entirely.
        """
        if max_age_s <= 0:
            return None
        with self._lock:
            ent = self._entries.get(key)
            if ent is None or (time.time() - ent[0]) > max_age_s:
                return None
            return ent[2]

    def put(self, key, gen: int, value) -> None:
        with self._lock:
            if len(self._entries) >= self.max_entries and key not in self._entries:
                oldest = min(self._entries, key=lambda k: self._entries[k][0])
                self._entries.pop(oldest, None)
            self._entries[key] = (time.time(), gen, value)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def stats(self) -> dict:
        with self._lock:
            return {"entries": len(self._entries), "hits": self.hits,
                    "misses": self.misses, "ttl_s": self.ttl_s}


class StaleRebuilder:
    """Runs cache rebuilds off the request path — one in flight per key, and
    a key may not start a new rebuild more than once per ``min_interval_s``.

    The rebuild callable must be REQUEST-CONTEXT-FREE (it runs on a daemon
    thread; Flask's request proxy is unbound there). It owns putting the
    fresh body into the cache itself. A failed rebuild is silent: the stale
    entry stays and the next poll re-triggers within the interval.
    """

    def __init__(self, min_interval_s: float = 5.0):
        self.min_interval_s = min_interval_s
        self._lock = threading.Lock()
        self._busy: set = set()
        self._last_start: dict = {}
        self.started = 0

    def try_start(self, key, rebuild) -> bool:
        now = time.monotonic()
        with self._lock:
            if key in self._busy:
                return False
            if now - self._last_start.get(key, float("-inf")) < self.min_interval_s:
                return False
            self._busy.add(key)
            self._last_start[key] = now
            self.started += 1
        threading.Thread(target=self._guarded, args=(key, rebuild),
                         daemon=True, name=f"cache-rebuild-{key}").start()
        return True

    def _guarded(self, key, rebuild) -> None:
        try:
            rebuild()
        except Exception:
            pass  # stale body remains valid; the next poll triggers a retry
        finally:
            with self._lock:
                self._busy.discard(key)
