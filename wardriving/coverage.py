# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""300m grid-cell aggregation and coverage classification (DESIGN.md §7, §8).

Simple equirectangular metre-offset projection is sufficient at the local
scale of a wardriving area; 300m cells.
"""
from __future__ import annotations

import logging
import math
import os
import threading
import time

log = logging.getLogger(__name__)

#: Returned by :meth:`CoverageEngine.add_observation` when the observation is a
#: re-delivery of an RF event already stored for the same
#: (actor_node, pkt_id, listener_node). Callers must treat ``None`` as "nothing
#: new happened" — do not publish a live event and do not touch a cell.
DUPLICATE_OBS = None

from . import ladder as _ladder
from .db import (COV_BIDIR, COV_CO_TRAVEL, COV_DEAD, COV_DISC, COV_DROP,
                 COV_OBS_TEAL, COV_OBS_YELLOW,
                 COV_RX, COV_STD, COV_TX, DB)

DEFAULT_CELL_SIZE_M = 300.0

# Admin toggle for standard-position paint (server_config, default OFF).
# Mirrors hot_cache.STD_KEY — the same key gates the hot-cache path.
STD_KEY = "standard_positions_paint"

# Observer-mode: distinct mover endpoints per (db, cell, pkt) -> tier. Kept here
# (module-level) so the feature leaves CoverageEngine.__init__ untouched (G25).
_OBS_MOVERS: dict = {}

# Approx metres per degree lat/lon at a reference latitude
EARTH_R = 6371000.0

# Fixed reference latitude for the equirectangular grid projection. Using a
# single reference (the Buffalo region ~43°) for BOTH keying (latlon_to_cell)
# and inverse (cell_to_latlon) keeps server keying and client rendering
# consistent — a per-point cos(lat) (previous behavior) made the same cell
# x/y render at a different longitude server-side vs client-side (a ~4km drift).
GRID_REF_LAT = 43.0

# Coverage status codes -> human name + render colour. Kept in lockstep with the
# MapLibre `grid` source in wardriving/static/client/app.js (addGridOverlay).
STATUS_NAME = {0: "DROP", 1: "BIDIR", 2: "TX", 3: "DEAD", 5: "RX", 6: "DISC", 7: "TRACE",
               8: "OBS_TEAL", 9: "OBS_YELLOW", 10: "CO-TRAVEL", 11: "STD"}
STATUS_COLOR = {
    0: "#bd2130", 1: "#1e7e34", 2: "#fd7e14", 3: "#6c757d",
    5: "#17a2b8", 6: "#6f42c1", 7: "#20c997",
    8: "#0d9488",   # observer-confirmed TEAL (ships for real: sits between cyan RX and green)
    9: "#fadb14",   # observer yellow (both parties moving)
    10: "#ff69b4",  # co-travel — pink, same as skip_other (behaves like skipped)
    # 11 STD — standard-position-only paint (t_5186af76). #9db4c0: a pale,
    # desaturated steel-blue — deliberately low-chroma and LIGHTER than every
    # saturated dot tier (RX cyan #17a2b8, TEAL #0d9488, DISC #6f42c1, BIDIR
    # #1e7e34), so it reads as a faint underlay rather than a peer colour.
    # "Imperceptibly different" is the spec: the tint is distinguishable on
    # close inspection (cool blue-grey vs the warm/saturated dot palette) but
    # does not compete with dot-derived cells. Colour choice is DEV-proposed;
    # Gregory sign-off is required before PROD promotion (default OFF).
    11: "#9db4c0",
}

# Ladder restart (user 2026-10-11): a cell whose last report is older than the
# FULL opacity window (30 d dwell + 30 d decay = 60 d, opacity floor reached)
# has "aged out": a new report does NOT promote from the old rung — the fresh
# status replaces it. "red can replace an aged green/teal; ladder restarts."
# ADMIN-CONFIGURABLE (2026-12-08): the window now follows the configured
# dwell+decay (CoverageEngine.age_out_ms); these constants are the documented
# DEFAULTS only.
AGE_RESTART_MS = 60 * 24 * 3600 * 1000

# Sentinel for the per-replay position memo (CoverageEngine._party_positions_memo):
# distinguishes "node never queried" from a legitimately empty row list.
_MEMO_MISS = object()

# Time-based opacity (user 2026-10-11): full opacity (1.0) for 30 days after
# the cell's last proven/report, then linear decay over 30 days to a FLOOR of
# 10% — never 0, never dropped from the map. Pure function of time so the
# map and the pinger agree by construction.
# ADMIN-CONFIGURABLE (2026-12-08): all four numbers live in server_config
# (wardriving/opacity_config.py); these are the documented DEFAULTS. The
# module-level cell_opacity() below keeps its signature for tests/back-compat
# but delegates to the configured curve; the served paths (CoverageEngine,
# dot_cells, hot_cache) read OpacityConfig directly.
OPACITY_FULL_MS = 30 * 24 * 3600 * 1000
OPACITY_DECAY_MS = 30 * 24 * 3600 * 1000
OPACITY_FLOOR = 0.10
OPACITY_TOP = 1.0


def cell_opacity(last_ts: int | None, now_ms: int, cfg=None) -> float:
    """Map a cell's last-report time to a fill opacity (top → floor).

    ``cfg`` is an optional OpacityConfig (admin-configurable values); when
    absent the historical defaults apply (30 d dwell at 1.0, 30 d decay to
    0.10). The served paths always pass the configured object.
    """
    if cfg is not None:
        return cfg.opacity(last_ts, now_ms)
    if not last_ts:
        return OPACITY_FLOOR
    age = now_ms - last_ts
    if age <= OPACITY_FULL_MS:
        return OPACITY_TOP
    t = (age - OPACITY_FULL_MS) / OPACITY_DECAY_MS
    return max(OPACITY_FLOOR, round(
        OPACITY_TOP - (OPACITY_TOP - OPACITY_FLOOR) * t, 3))
FALLBACK_COLOR = "#6c757d"


def _deg_to_metres(lat: float, lon: float) -> tuple[float, float]:
    m_per_deg_lat = math.pi * EARTH_R / 180.0
    m_per_deg_lon = math.pi * EARTH_R / 180.0 * math.cos(math.radians(lat))
    return m_per_deg_lat, m_per_deg_lon


def _cell_to_latlon(cx: int, cy: int, cell_size: float, ref_lat: float = GRID_REF_LAT) -> tuple[float, float]:
    """Inverse of latlon_to_cell: SW-corner (lat, lon) of a grid cell.

    Uses the SAME fixed reference latitude as latlon_to_cell so the stored
    cell coordinates render at the true location (no server/client drift).
    """
    m_per_deg_lat = math.pi * EARTH_R / 180.0
    m_per_deg_lon = math.pi * EARTH_R / 180.0 * math.cos(math.radians(ref_lat))
    return (cy * cell_size) / m_per_deg_lat, (cx * cell_size) / m_per_deg_lon


def latlon_to_cell(lat: float, lon: float, cell_size: float = DEFAULT_CELL_SIZE_M) -> tuple[int, int]:
    """Return integer grid-cell coordinates (x, y) in metres from an origin.

    Uses a FIXED reference latitude (GRID_REF_LAT) for the longitude metres/
    degree so the resulting cell keys render back to the true position with the
    inverse (cell_to_latlon) — a per-point cos(lat) made server keying and
    client rendering disagree (a ~4km longitudinal drift). The equator/prime-
    meridian origin only matters for internal consistency.
    """
    m_lat = math.pi * EARTH_R / 180.0
    m_lon = math.pi * EARTH_R / 180.0 * math.cos(math.radians(GRID_REF_LAT))
    x = math.floor(lon * m_lon / cell_size)
    y = math.floor(lat * m_lat / cell_size)
    return x, y


def cell_polygon(cx: int, cy: int, cell_size: float = DEFAULT_CELL_SIZE_M,
                 ref_lat: float = GRID_REF_LAT) -> list[list[float]]:
    """Closed GeoJSON ring ``[[lon, lat], ...]`` for one grid cell.

    Ring order is SW, SE, NE, NW, SW (first == last, per GeoJSON). Reuses the
    authoritative inverse projection :func:`_cell_to_latlon` so the polygon
    renders at exactly the same place as the server's cell key (no drift).
    """
    sw_lat, sw_lon = _cell_to_latlon(cx, cy, cell_size, ref_lat)
    m_per_deg_lat = math.pi * EARTH_R / 180.0
    m_per_deg_lon = math.pi * EARTH_R / 180.0 * math.cos(math.radians(ref_lat))
    dlat = cell_size / m_per_deg_lat
    dlon = cell_size / m_per_deg_lon
    sw = [round(sw_lon, 7), round(sw_lat, 7)]
    se = [round(sw_lon + dlon, 7), round(sw_lat, 7)]
    ne = [round(sw_lon + dlon, 7), round(sw_lat + dlat, 7)]
    nw = [round(sw_lon, 7), round(sw_lat + dlat, 7)]
    return [sw, se, ne, nw, sw]  # closed ring: first == last


def _usable_rssi(rssi) -> bool:
    """A REAL signal measure: rssi=0 (buffered replay — no RSSI re-measurable)
    and rssi <= -128 (int8-min no-signal sentinel) are telemetry, never a
    usable signal. Only -128 < rssi < 0 is a genuine RF reading."""
    return rssi is not None and rssi > -128 and rssi < 0


def classify(rssi: float | None, heard_by_count: int, has_rf: bool = False,
             acked: bool = False, heard: bool = False) -> int:
    """Map an observation (or replayed cell) to a coverage status.

    Ladder (low -> high): DROP < DISC < TX < DEAD < RX < YELLOW < TEAL < BIDIR.
    Cell color must equal the HIGHEST-ranked dot recorded in the cell (user
    model 2026-10-11: dots are truth, cells are their quantized summary).

    Confirmation ladder, in rank order (refined 2026-10-27 — dot & cell must
    agree; the ack is a SEPARATE dot, not a per-cell requirement):
      BIDIR — green. The server's RF ear heard the CLIENT's packet HERE
              (the same event that greens the client's dot over the wire).
              This is the "server confirmed" rung: one real RF hearing with
              a usable signal is enough. No same-cell ack is required (the
              ack may legitimately land in a neighboring cell while driving).
              A usable signal means -128 < rssi < 0 (excludes the -128
              no-signal sentinel and 0 replay artifacts) — rf rows carrying
              only those are NOT proof and stay at RX, never green.
      RX    — cyan. One leg WITHOUT a server RF hearing in this cell: the
              client app received an ack here (acked), or the ear heard RF
              here but recorded no usable measure (rssi 0 / -128). This is
              exactly the "late ack in another cell" case — a separate dot.
      DISC  — purple. The client node heard incidental mesh traffic here.
      DROP  — red. No signal: poll sent, nothing came back (the client
              records the timeout so the cell shows red where red dots are).
    TX/DEAD are legacy tiers not produced by these paths.
    """
    if has_rf:
        if rssi is None:
            return COV_DROP   # synthetic "heard nothing" record = a miss
        if not _usable_rssi(rssi):
            return COV_RX     # heard but no usable measure (sentinel/replay) -> not green
        return COV_BIDIR      # server RF ear heard the client here = the green dot
    if acked:
        return COV_RX
    if heard:
        return COV_DISC
    return COV_TX if rssi is not None else COV_DROP


class CoverageEngine:
    """Aggregates observations into grid cells and classifies coverage.

    Lifecycle (DESIGN.md §7/§8, task):
      - A cell that has been *proven* (RX/BIDIR seen) does not flip straight to
        DROP on a single failing observation: it accumulates a **miss_streak**
        and only degrades to DROP after ``hysteresis`` consecutive misses.
      - Cells are retained (kept on the map) for ``retention_hours`` since last
        update; a proven cell is kept longer than an unproven one before it is
        pruned as stale.
    """

    def __init__(self, db: DB, cell_size: float = DEFAULT_CELL_SIZE_M,
                 hysteresis: int = 3, retention_hours: float = 24.0,
                 proven_retention_hours: float | None = None):
        self.db = db
        self.cell_size = cell_size
        self.hysteresis = max(1, int(hysteresis))
        # proven cells persist longer than merely-heard ones
        self.retention_hours = float(retention_hours)
        self.proven_retention_hours = (
            float(proven_retention_hours) if proven_retention_hours else float(retention_hours) * 7.0
        )
        # Admin-configurable opacity curve + age-out window (2026-12-08):
        # reads server_config with fallback to the historical defaults.
        from .opacity_config import OpacityConfig
        self.opacity_cfg = OpacityConfig(db)
        self._region_id = None  # lazily resolved 'Auto' region
        # ── grid_replay wedge guard (see GATES.grid-wedge-fix.md) ─────────
        # grid_replay is O(N) over all observations (full scan + row-by-row
        # Python). Several 10s client polls of the same view used to spawn
        # unbounded parallel scans that saturated waitress's 4-thread pool and
        # starved /api/health. Guard: (a) a short TTL cache keyed by the replay
        # params so repeated identical polls are served from memory; (b) a
        # semaphore so at most one O(N) recompute runs at a time (the rest hit
        # the cache). The fast grid_snapshot path is untouched.
        self._replay_cache: dict[tuple, tuple[float, list[dict]]] = {}
        self._replay_lock = threading.Lock()
        self._replay_gate = threading.Semaphore(1)
        self._replay_cache_ttl_s = float(os.environ.get("WARD_REPLAY_CACHE_TTL_S", "2.0"))
        # Observability for the re-delivery guard (radio buffer replays).
        self.duplicates_skipped = 0

    def _is_redelivery(self, c, rec: dict) -> bool:
        """True if this exact server-ear RF event is already stored.

        Key = (actor_node, pkt_id, listener_node): the sender's packet id heard
        by one specific ear. That triple identifies ONE reception; a radio
        replaying its buffer on reconnect or a relay copy produces the same
        triple again.

        Scope is server-ear receptions (``src == "rf"``) only. Client/observer
        reports (``app``/``obs``) are NOT suppressed here: that layer has its
        own keep-first/dedupe semantics where a repeated report legitimately
        corroborates stationarity (see tests/test_observer.py G12), and the
        phone can never forge an RF hearing.

        Rows with no real packet id (``pkt_id`` 0/NULL — synthetic misses,
        poll timeouts) are never suppressed: repeats of those are meaningful
        and each must be stored.
        """
        if rec.get("src") != "rf":
            return False
        pkt = rec.get("pkt_id")
        if not pkt:
            return False
        listener = rec.get("listener_node")
        if listener is None:
            return False   # no ear identity -> cannot call it the same event
        return c.execute(
            "SELECT 1 FROM observations WHERE pkt_id=? AND actor_node IS ? "
            "AND listener_node=? LIMIT 1",
            (pkt, rec.get("actor_node"), listener),
        ).fetchone() is not None

    def _invalidate_replay_cache(self) -> None:
        """Drop all cached grid_replay results (called when new data arrives)."""
        with self._replay_lock:
            self._replay_cache.clear()

    def cell_exists(self, lat: float, lon: float) -> bool:
        """True if the grid cell containing (lat, lon) already has observations.

        Used by the observer path to decide ✅ (first report greening a cell)
        vs 👍 (a subsequent valid report) — the tapback glyph authority.

        OPTION-B (2026-12-04): grid_cells is retired; the served grid is derived
        from observations. A cell "exists" when any observation lands in it.
        """
        cx, cy = latlon_to_cell(lat, lon, self.cell_size)
        m_lat = math.pi * EARTH_R / 180.0
        m_lon = m_lat * math.cos(math.radians(GRID_REF_LAT))
        # Cell bounds in degrees (inverse of latlon_to_cell at the fixed ref lat).
        lon_min = cx * self.cell_size / m_lon
        lon_max = (cx + 1) * self.cell_size / m_lon
        lat_min = cy * self.cell_size / m_lat
        lat_max = (cy + 1) * self.cell_size / m_lat
        with self.db.conn() as c:
            return c.execute(
                """SELECT 1 FROM observations
                   WHERE lat IS NOT NULL AND lon IS NOT NULL
                     AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?
                   LIMIT 1""",
                (lat_min, lat_max, lon_min, lon_max)).fetchone() is not None

    def _cell_has_dot(self, cx: int, cy: int, cell_size: float) -> bool:
        """True if any CLIENT DOT (ward_dots) lands in cell (cx, cy).

        DOT-ONLY MODEL (Gregory's rule, 2026-12-07): a cell exists only because
        a dot landed in it. The cell-click popup (cell_detail) is gated on this
        so it mirrors the dot-sourced map — no dot, no popup.
        """
        m_lat = math.pi * EARTH_R / 180.0
        m_lon = m_lat * math.cos(math.radians(GRID_REF_LAT))
        lon_min = cx * cell_size / m_lon
        lon_max = (cx + 1) * cell_size / m_lon
        lat_min = cy * cell_size / m_lat
        lat_max = (cy + 1) * cell_size / m_lat
        with self.db.conn() as c:
            return c.execute(
                """SELECT 1 FROM ward_dots
                   WHERE lat IS NOT NULL AND lon IS NOT NULL
                     AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?
                   LIMIT 1""",
                (lat_min, lat_max, lon_min, lon_max)).fetchone() is not None

    def party_positions(self, node, role: str, limit: int = 60,
                        ts_min: int | None = None) -> list[dict]:
        """Recent fixes for one party of an observation.

        role='observer' -> the observer's OWN positions (obs_lat/obs_lon where
        it was the listener); role='observed' -> the node's REPORTED positions
        (lat/lon where it was the actor). Oldest→newest.

        ``ts_min`` (unix ms, SECURITY 2026-11-13 co-travel follow-up): when set,
        only fixes with ``ts >= ts_min`` are fetched, so the ``LIMIT`` can never
        be consumed by out-of-window lifetime history — the truncation window
        is enforced in the query, not left as an accident of DESC ordering.
        The ``{where} AND ts>=?`` prefix keeps the covering-index shape from
        the perf pass (idx_obs_actor_pos / idx_obs_listener_pos:
        ``(node_col, ts DESC, lat, lon)``) so it stays an index range walk.
        With ``ts_min=None`` the query is byte-identical to the pre-fix SQL.
        """
        if node is None:
            return []
        try:
            node = int(node)
        except (TypeError, ValueError):
            return []
        col_lat, col_lon = ("obs_lat", "obs_lon") if role == "observer" else ("lat", "lon")
        where = "listener_node=?" if role == "observer" else "actor_node=?"
        if ts_min is not None:
            q = (f"SELECT {col_lat} AS la, {col_lon} AS lo, ts FROM observations "
                 f"WHERE {where} AND ts>=? AND {col_lat} IS NOT NULL AND {col_lon} IS NOT NULL "
                 f"ORDER BY ts DESC LIMIT ?")
            params = (node, int(ts_min), int(limit))
        else:
            q = (f"SELECT {col_lat} AS la, {col_lon} AS lo, ts FROM observations "
                 f"WHERE {where} AND {col_lat} IS NOT NULL AND {col_lon} IS NOT NULL "
                 f"ORDER BY ts DESC LIMIT ?")
            params = (node, int(limit))
        with self.db.conn() as c:
            rows = c.execute(q, params).fetchall()
        return [{"lat": r["la"], "lon": r["lo"], "ts": r["ts"]} for r in rows][::-1]

    def is_node_stationary(self, node, role: str, now_ms: int | None = None) -> bool:
        """Whether a party held one spot over the window (unknown => False)."""
        from . import observer as _observer
        return _observer.is_stationary(self.party_positions(node, role), now_ms=now_ms)

    def is_recon_node(self, node, now_ms: int | None = None) -> bool:
        """Whether a node participates in observer mode (has posted obs rows)."""
        from . import observer as _observer
        if node is None:
            return False
        with self.db.conn() as c:
            return _observer.is_recon_node(c, node, now_ms=now_ms)

    # ── co-travel detection (option A: spatial + temporal correlation) ──
    CO_TRAVEL_WINDOW_MS = 2 * 3600 * 1000   # how far back to look for the pair
    CO_TRAVEL_RADIUS_M = 600.0              # ~2x a 300m cell — "traveling together"
    CO_TRAVEL_TOL_MS = 2 * 60 * 1000        # time-align tolerance between the pair
    CO_TRAVEL_MIN_SAMPLES = 4               # too little overlap can't prove co-travel
    CO_TRAVEL_MIN_FRAC = 0.7                # >=70% of aligned samples near each other

    def _co_travel_positions(self, node, now_ms, memo=None):
        """Both parties' OWN GPS fixes (role='observed': where the node REPORTED
        itself as actor). Same source as stationary inference, so a node that
        never reports its own spot can't be adjudicated (conservative: no).

        SECURITY 2026-11-13 follow-up: bound the fetch to the window start
        (now_ms - CO_TRAVEL_WINDOW_MS) so the LIMIT 200 can never be eaten by
        lifetime history outside the window; the query returns only in-window
        candidates. Bit-exact vs. the old unbounded fetch for every actor with
        <=200 in-window fixes (those sorts to the top of ts DESC regardless)
        and can only ever ADD in-window evidence otherwise."""
        ts_min = now_ms - self.CO_TRAVEL_WINDOW_MS
        return self._party_positions_memo("observed", node, 200, memo, ts_min=ts_min)

    def _party_positions_memo(self, role, node, limit, memo, ts_min=None):
        """party_positions with an optional per-replay memo.

        ``memo`` is a plain dict owned by one ``_grid_replay_compute`` run; the
        replay re-checks the same node pairs hundreds of times per rebuild, so
        caching (role, node, limit, ts_min) -> rows collapses thousands of
        SQLite round-trips into one query per node. Outside a replay (memo=None)
        every call hits the DB fresh, exactly like party_positions always did.
        """
        if memo is None:
            return self.party_positions(node, role, limit, ts_min=ts_min)
        key = (role, node, limit, ts_min)
        got = memo.get(key, _MEMO_MISS)
        if got is _MEMO_MISS:
            got = self.party_positions(node, role, limit, ts_min=ts_min)
            memo[key] = got
        return got

    def is_co_travel(self, node_a, node_b, now_ms: int | None = None,
                     memo: dict | None = None) -> bool:
        """True when two nodes have been moving TOGETHER (option A).

        Compare the pair's OWN reported positions over the recent window,
        time-aligned within ``CO_TRAVEL_TOL_MS``. They count as traveling
        together when >= ``CO_TRAVEL_MIN_FRAC`` of the overlapping fix pairs
        sit within ``CO_TRAVEL_RADIUS_M`` of each other — i.e. they usually
        share (near) the same place at the same time, and they're both moving
        enough samples exist to say so. Fail-closed: fewer than
        ``CO_TRAVEL_MIN_SAMPLES`` overlapping pairs, or either node unknown
        position history, returns False (not enough evidence to call it).
        """
        if node_a is None or node_b is None:
            return False
        # degenerate: a node co-traveling with itself is meaningless
        try:
            if int(node_a) == int(node_b):
                return False
        except (TypeError, ValueError):
            return False
        now = now_ms if now_ms is not None else int(time.time() * 1000)
        pa = self._co_travel_positions(node_a, now, memo)
        pb = self._co_travel_positions(node_b, now, memo)
        # keep only fixes inside the look-back window so stale past trips aren't
        # counted as "still traveling together" now
        pa = [p for p in pa if now - p["ts"] <= self.CO_TRAVEL_WINDOW_MS]
        pb = [p for p in pb if now - p["ts"] <= self.CO_TRAVEL_WINDOW_MS]
        if len(pa) < 2 or len(pb) < 2:
            return False
        from . import observer as _observer
        near = aligned = 0
        for a in pa:
            # best time-aligned partner in B within the tolerance
            best = None
            for b in pb:
                dt = abs(a["ts"] - b["ts"])
                if dt > self.CO_TRAVEL_TOL_MS:
                    continue
                if best is None or dt < best[0]:
                    best = (dt, b)
            if best is None:
                continue
            aligned += 1
            d = _observer._dist_m(a["lat"], a["lon"], best[1]["lat"], best[1]["lon"])
            if d <= self.CO_TRAVEL_RADIUS_M:
                near += 1
        if aligned < self.CO_TRAVEL_MIN_SAMPLES:
            return False
        return (near / aligned) >= self.CO_TRAVEL_MIN_FRAC

    def add_observer_observation(self, obs: dict) -> int:
        """Classify a recon/observer relay's tier. Returns the TEAL/YELLOW rung.

        One source of truth (user 2026-10-24, model): the relay observation is
        already persisted (the caller calls ``sink.on_observation(record_only=True)``
        BEFORE this), and the served cell is *recomputed* from observations by
        ``grid_replay`` — so this method is PURE classification, writing nothing
        (no ``grid_cells``, no ``client_dots``). It only computes the tier for
        the live WS push + the ``/api/report`` status response.

        Each wardriver is ALSO an observer: one observation has TWO parties —
        the observer (listener) and the observed (actor). Either party proven
        fixed -> TEAL; both moving/unknown -> YELLOW (transient pair, caution).
        Hop logic (user model 2026-10-28): the ping reached the recon node via
        a relay (relay_node) — that node is a THIRD observer -> TEAL unless it
        is itself a MOVING recon node -> YELLOW (see observer.classify_tier).
        """
        from . import observer as _observer
        if obs.get("lat") is None or obs.get("lon") is None:
            return _observer.classify_tier(server_heard=False)
        ts = int(obs.get("ts") or time.time() * 1000)
        observer_stationary = self.is_node_stationary(obs.get("listener_node"), "observer",
                                                      now_ms=ts)
        observed_stationary = self.is_node_stationary(obs.get("actor_node"), "observed",
                                                      now_ms=ts)
        relay = obs.get("relay_node")
        relay_is_recon = self.is_recon_node(relay, now_ms=ts) if relay else False
        relay_stationary = (self.is_node_stationary(relay, "observer", now_ms=ts)
                            if relay else False)
        return _observer.classify_tier(
            server_heard=False,
            observer_stationary=observer_stationary,
            observed_stationary=observed_stationary,
            relay_node=relay,
            relay_is_recon=relay_is_recon,
            relay_stationary=relay_stationary,
        )

    def add_observation(self, obs: dict, record_only: bool = False) -> int | None:
        """Insert an observation and update its grid cell. Returns observed cov status.

        Returns ``None`` (:data:`DUPLICATE_OBS`) when the row is a re-delivery of
        an event already stored — the caller must then do nothing further.

        When record_only=True, the observation is stored for correlation
        but does NOT create or update a grid cell (used for RF telemetry that
        should not independently generate coverage cells)."""
        # New data makes any cached replay view stale → drop it so a subsequent
        # replay read reflects the fresh observation (the next read recomputes).
        self._invalidate_replay_cache()
        # Supply defaults for any optional columns so partial observations work.
        defaults = {
            "ts": int(time.time() * 1000), "app_id": None, "actor_node": None,
            "listener_node": None, "alt": None, "rssi": None, "snr": None,
            "hops": None, "relay_node": None, "portnum": None, "ride_id": None,
            "observer_role": None,
            "client_heard": None, "client_acked": None,
            "pkt_id": None, "obs_lat": None, "obs_lon": None,
            "manual_position": None, "precision_bits": None, "antenna": None,
            "heard_from": None,
            "client_id": None,   # authenticated device attribution (2026-11-06)
            "survey_contract": None, "survey_paired": None,
            # guid-join grading (2026-12-08): the v2 guid a hearing carried,
            # persisted so dots can be graded against retained hearings.
            "survey_guid": None,
            # anonymous session token (t_861750f8): optional 4th field of the
            # v0/v1 survey body; None when the body carried no token.
            "anon_token": None,
        }
        rec = {**defaults, **obs}
        with self.db.conn() as c:
            # Re-delivery guard (user 2026-10-23). A Meshtastic radio REPLAYS
            # its buffered packets when an API client reconnects (measured: an
            # ear that was disconnected for hours dumped 19 packets in a 2 s
            # burst on reconnect, 11 of them duplicates of packets already
            # ingested) and relays deliver a second copy of the same
            # transmission. Both are ONE RF event heard once by ONE ear, so
            # storing them again silently inflates sample_count/quality. The
            # prod DB carried 76 such duplicate rows before this guard.
            if self._is_redelivery(c, rec):
                self.duplicates_skipped += 1
                log.info(
                    "observation ignored (re-delivery): actor=%s pkt_id=%s listener=%s src=%s",
                    rec.get("actor_node"), rec.get("pkt_id"), rec.get("listener_node"),
                    rec.get("src"),
                )
                return DUPLICATE_OBS
            c.execute(
                """
                INSERT INTO observations
                  (ts, src, app_id, actor_node, listener_node, lat, lon, alt,
                   rssi, snr, hops, portnum, ride_id, observer_role,
                   client_heard, client_acked, pkt_id, obs_lat, obs_lon,
                   manual_position, precision_bits, antenna, heard_from,
                   client_id,
                   relay_node,
                   survey_contract, survey_paired, survey_guid, anon_token)
                VALUES (:ts,:src,:app_id,:actor_node,:listener_node,:lat,:lon,:alt,
                        :rssi,:snr,:hops,:portnum,:ride_id,:observer_role,
                        :client_heard,:client_acked,:pkt_id,:obs_lat,:obs_lon,
                        :manual_position,:precision_bits,:antenna,:heard_from,
                        :client_id,
                        :relay_node,
                        :survey_contract, :survey_paired, :survey_guid, :anon_token)
                """,
                rec,
            )

            if record_only:
                return COV_DROP

            lat, lon = rec.get("lat"), rec.get("lon")
            status = COV_DROP
            if lat is not None and lon is not None:
                cx, cy = latlon_to_cell(lat, lon, self.cell_size)
                now = rec.get("ts", int(time.time() * 1000))

                # Correlation (user model 2026-10-11: cell = top recorded dot).
                # A signal at one location must NOT paint cells at other
                # locations: correlate ONLY events that landed in THIS cell
                # within the window (the actor may have been driving).
                # - BIDIR: RF heard here (+ack here) — bidirectional path proven.
                # - RX:    client got an ack here, OR server RF ear heard here.
                # - DISC:  client node heard incidental traffic here.
                # - DROP:  poll sent, nothing came back (no correlated event
                #          in this cell).
                window_ms = 30_000
                actor = rec.get("actor_node")
                n_listeners = 0
                best_rssi = None
                has_rf = False
                acked_f = bool(rec.get("client_acked"))
                heard_f = bool(rec.get("client_heard"))

                if actor is not None:
                    # Spatial + temporal scope: same actor, within ±window,
                    # and inside THIS cell's bounds. Events at other locations
                    # are unrelated to this cell's coverage.
                    rows = c.execute(
                        """SELECT listener_node, rssi, src, lat, lon
                          FROM observations
                          WHERE actor_node=? AND ts BETWEEN ? AND ?
                            AND listener_node IS NOT NULL""",
                        (actor, now - window_ms, now + window_ms),
                    ).fetchall()
                    listeners = set()
                    for r in rows:
                        lat_v, lon_v = r["lat"], r["lon"]
                        if lat_v is None or lon_v is None:
                            continue
                        if latlon_to_cell(lat_v, lon_v, self.cell_size) != (cx, cy):
                            continue
                        listeners.add(r["listener_node"])
                        if r["src"] == "rf":
                            has_rf = True
                        rv = r["rssi"]
                        if rv is not None and (best_rssi is None or rv > best_rssi):
                            best_rssi = rv
                    # This observation IS an RF hearing in this cell (server is
                    # the listener) — confirm directly; the own row was already
                    # counted by the query above when it lands in this cell.
                    if rec.get("src") == "rf" and rec.get("listener_node") is not None:
                        has_rf = True
                        if rec.get("listener_node") is not None:
                            listeners.add(rec["listener_node"])
                        rv = rec.get("rssi")
                        if rv is not None and (best_rssi is None or rv > best_rssi):
                            best_rssi = rv
                else:
                    n_listeners = 1 if rec.get("src") == "rf" else 0
                    best_rssi = rec.get("rssi")
                    has_rf = rec.get("src") == "rf"

                status = classify(best_rssi, n_listeners, has_rf, acked_f, heard_f)
                # OPTION-B (2026-12-04): grid_cells is retired — the served grid
                # is derived from observations by the hot cache. The correlation
                # ladder above still runs (its `status` return value drives the
                # live WS push + tapback), but nothing is materialized anymore.
                # The region bbox still grows (regions are user-facing metadata).
                self._auto_region(lat, lon)
            return status

    def cell_has_proven(self, lat: float, lon: float) -> bool:
        """True if the grid cell containing (lat, lon) already has a PROVEN
        (green: RX/BIDIR) observation.

        Used by the server tapback to tell the FIRST report that greens a cell
        (→ 🟢) from a subsequent valid report in an already-green cell (→ 🟡).

        OPTION-B (2026-12-04): grid_cells is retired; derived from observations.
        A cell is proven when any observation inside it classifies as RX or
        BIDIR — a client ack, or a server-ear hearing with a usable measure.
        """
        cx, cy = latlon_to_cell(lat, lon, self.cell_size)
        m_lat = math.pi * EARTH_R / 180.0
        m_lon = m_lat * math.cos(math.radians(GRID_REF_LAT))
        lon_min = cx * self.cell_size / m_lon
        lon_max = (cx + 1) * self.cell_size / m_lon
        lat_min = cy * self.cell_size / m_lat
        lat_max = (cy + 1) * self.cell_size / m_lat
        with self.db.conn() as c:
            rows = c.execute(
                """SELECT src, rssi, client_acked FROM observations
                   WHERE lat IS NOT NULL AND lon IS NOT NULL
                     AND lat BETWEEN ? AND ? AND lon BETWEEN ? AND ?""",
                (lat_min, lat_max, lon_min, lon_max)).fetchall()
        for r in rows:
            # Mirror of the served ladder's proven rungs: server RF with a
            # usable measure (BIDIR) or a client ack (RX).
            if r["src"] == "rf" and r["rssi"] is not None and -128 < r["rssi"] < 0:
                return True
            if r["client_acked"]:
                return True
        return False

    def _auto_region(self, lat: float, lon: float) -> int:
        """Get-or-create the auto region and grow its bbox to include a point.

        The MVP auto-derives a single 'Auto' region from live data; a region
        editor (C8 admin) can add named regions later.
        """
        if self._region_id is None:
            self._region_id = self.db.default_region()
        self.db.expand_region_bbox(self._region_id, lat, lon)
        return self._region_id

    def _upsert_cell(self, c, cx: int, cy: int, status: int, ts: int, region_id: int | None = None,
                     rssi: float | None = None, snr: float | None = None) -> None:
        """Insert or update a grid cell — MONOTONE within the aging window.

        The cell shows the HIGHEST-ranked status ever recorded in it (cell =
        top recorded dot, user model 2026-10-11): a poll-timeout (DROP) can
        never knock a purple (DISC) cell back to red, and no status is
        demoted. A cell fully aged out (60 d, opacity floor) restarts the
        ladder: the fresh report replaces the old rung outright.
        ``miss_streak`` still counts consecutive fails (telemetry) but no
        longer drives demotion. ``rssi``/``snr`` track the strongest signal.
        """
        row = c.execute(
            "SELECT id, status, sample_count, miss_streak, last_ts FROM grid_cells "
            "WHERE cell_x=? AND cell_y=? AND cell_size=?",
            (cx, cy, self.cell_size),
        ).fetchone()
        if row is None:
            c.execute(
                """INSERT INTO grid_cells (cell_x, cell_y, cell_size, status, first_ts,
                       last_ts, sample_count, miss_streak, last_proven_ts, region_id,
                       max_rssi, max_snr)
                  VALUES (?,?,?,?,?,?,1,?,?,?,?,?)""",
                (cx, cy, self.cell_size, status, ts, ts,
                 0 if status in (COV_RX, COV_BIDIR) else None,
                 ts if status in (COV_RX, COV_BIDIR) else None,
                 region_id, rssi, snr),
            )
            return

        prev_status = row["status"]
        prev_misses = row["miss_streak"] or 0
        prev_ts = row["last_ts"]
        # Compare the INCOMING observation time to the stored time (not wall
        # clock): replayed/historical ts must age against the data, not now.
        # ADMIN-CONFIGURABLE (2026-12-08): the age-out window follows the
        # configured dwell+decay (defaults 30+30=60 d, unchanged).
        aged_out = (ts - (prev_ts or 0)) >= self.opacity_cfg.age_out_ms()
        good = status in (COV_RX, COV_BIDIR)

        if aged_out:
            # Ladder restart (user 2026-10-11): the cell fully aged out (opacity
            # floor reached) — the fresh report REPLACES the old rung outright.
            # "red can replace an aged green/teal"; ladder climbs from scratch.
            new_status = status
            misses = 0
            preserve_proven = ts if good else None
        else:
            # MONOTONE CLIMB (user model 2026-10-11, the consistency fix): the
            # cell shows the TOP recorded dot in the window, NEVER demoted.
            # A poll-timeout (DROP) cannot wipe a purple (DISC) cell; purple
            # cannot wipe cyan (RX); the only way back down is full age-out.
            # (The old hysteresis demotion is what split the map: the client
            # paints the served status, replay aggregates the truth, and the
            # old table kept getting knocked purple->red by new timeouts.)
            new_status = _ladder.best(prev_status, status)
            misses = 0 if good else prev_misses + 1
            preserve_proven = ts if good else None

        c.execute(
            """UPDATE grid_cells SET status=?, last_ts=?, sample_count=sample_count+1,
                  miss_streak=?, last_proven_ts=COALESCE(?, last_proven_ts),
                  region_id=COALESCE(?, region_id),
                  max_rssi=MAX(COALESCE(max_rssi, ?), COALESCE(?, max_rssi)),
                  max_snr=MAX(COALESCE(max_snr, ?), COALESCE(?, max_snr))
              WHERE cell_x=? AND cell_y=? AND cell_size=?""",
            (new_status, ts, misses, preserve_proven, region_id,
             rssi, rssi, snr, snr, cx, cy, self.cell_size),
        )

    def prune_stale(self, now: int | None = None) -> int:
        """NEVER drop cells from the map (user 2026-10-11).

        Cells now fade via time-opacity (1.0 → 0.10 floor) and stay on the map
        forever; a fully-aged cell is replaced by new reports (ladder restart),
        not deleted. This is kept as a no-op so existing callers/loop and tests
        keep working; nothing is pruned anymore.
        """
        return 0

    def grid_snapshot(self, region_id: int | None = None) -> list[dict]:
        """OPTION-B (2026-12-04): derived from observations via grid_replay.

        grid_cells is retired; the served grid is a pure function of the
        observation table. This keeps the old snapshot contract (status /
        sample_count / first_ts / last_ts / opacity / quality / sw corner) for
        tests and any caller that predates the replay path, but the numbers now
        come from the same single source of truth the API serves.
        """
        now = int(time.time() * 1000)
        cells = self.grid_replay(region_id=region_id)
        out = []
        for d in cells:
            d = dict(d)
            d.setdefault("quality", self._cell_quality(d, now))
            # ADMIN-CONFIGURABLE (2026-12-08): opacity curve from server_config.
            d.setdefault("opacity", cell_opacity(d.get("last_ts"), now,
                                                 cfg=self.opacity_cfg))
            if "sw_lat" not in d:
                slat, slon = _cell_to_latlon(d["cell_x"], d["cell_y"],
                                             d.get("cell_size", self.cell_size))
                d["sw_lat"], d["sw_lon"] = slat, slon
            out.append(d)
        return out

    def grid_replay(self, at_ms: int | None = None, cell_size: float | None = None,
                    actor: int | None = None, since_ms: int | None = None,
                    region_id: int | None = None,
                    consumed_hops: int | None = None) -> list[dict]:
        """Recompute coverage from raw observations (history/playback + alt grids).

        Generalizes ``grid_snapshot_at``: any cell size (e.g. 100 m detailed vs
        300 m simplified), optional as-of timestamp, actor filter, lower time
        bound, optional region (bbox) scope, and an optional ``consumed_hops``
        ceiling. No DB writes; snapshot semantics (no hysteresis).

        ``consumed_hops`` (t_fe41818e, MeshMonitor parity): a ceiling over the
        relays actually CONSUMED carrying the evidence to its listener.
        0 = direct only. Rows with a KNOWN hops value greater than the ceiling
        are excluded from the aggregation; rows with NULL hops (unknown — older
        firmware, no hop report) always pass and are surfaced as 'Unknown' on
        the popup. An unfiltered grid is unchanged (NULL passthrough, all rows
        kept). Named for what the column holds — consumed hops, NOT the packet's
        initial hop budget (hopStart) — so the filter can never be misread as
        a budget query.

        WEDGE GUARD: the raw computation is O(N) over all observations (full
        scan + row-by-row Python). We serve repeated identical requests from a
        short-TTL cache and cap concurrent recomputes with a semaphore so a few
        10s client polls can never saturate the worker pool again.
        """
        key = (cell_size, actor, since_ms, at_ms, region_id, consumed_hops)
        now = time.monotonic()
        with self._replay_lock:
            hit = self._replay_cache.get(key)
            if hit and now - hit[0] < self._replay_cache_ttl_s:
                return [dict(c) for c in hit[1]]   # fresh copy, never shared
        with self._replay_gate:   # at most one O(N) recompute in flight
            # Double-check under the gate (a concurrent thread may have filled it).
            with self._replay_lock:
                hit = self._replay_cache.get(key)
                if hit and time.monotonic() - hit[0] < self._replay_cache_ttl_s:
                    return [dict(c) for c in hit[1]]
            out = self._grid_replay_compute(at_ms, cell_size, actor, since_ms,
                                            region_id, consumed_hops)
            # Store a private copy so callers editing their result can never
            # corrupt the shared cache entry.
            with self._replay_lock:
                self._replay_cache[key] = (time.monotonic(), [dict(c) for c in out])
            return [dict(c) for c in out]

    def _std_paint_enabled(self) -> bool:
        """Admin toggle `standard_positions_paint` (server_config). Default
        OFF; any read failure means OFF — the paint path must never turn
        itself on by accident (mirrors hot_cache._std_paint_enabled)."""
        get = getattr(self.db, "get_config", None)
        if get is None:
            return False
        try:
            return bool(get(STD_KEY, 0))
        except Exception:
            return False

    def _stdpos_cells(self, at_ms, since_ms, dot_keys, size: float) -> list[dict]:
        """Standard-position-only cells (status COV_STD), merged UNDER dots.

        Exact mirror of hot_cache._stdpos_cells, reading the live
        `standard_positions` table instead of the hot-cache mirror: only
        rows with paint_ok=1 paint; cells already in `dot_keys` are skipped
        (dot-derived colour always takes precedence — standard positions
        are the faint layer underneath, never a rung). No dot is created.
        """
        try:
            with self.db.conn() as c:
                _ht = c.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='standard_positions'").fetchall()
                if not _ht:
                    return []  # pre-ingest DB: no table yet
                rows = [dict(r) for r in c.execute(
                    "SELECT ts, lat, lon, src FROM standard_positions "
                    "WHERE paint_ok=1").fetchall()]
        except Exception:
            return []
        agg = {}
        for r in rows:
            if r["lat"] is None or r["lon"] is None:
                continue
            if at_ms is not None and r["ts"] > at_ms:
                continue
            key = latlon_to_cell(r["lat"], r["lon"], size)
            a = agg.setdefault(key, {"n": 0, "first": r["ts"], "last": r["ts"],
                                     "srcs": set(), "recent": False})
            a["n"] += 1
            a["first"] = min(a["first"], r["ts"])
            a["last"] = max(a["last"], r["ts"])
            a["srcs"].add(r["src"])
            if since_ms is not None and r["ts"] >= since_ms:
                a["recent"] = True
        now_ms = int(time.time() * 1000)
        out = []
        for (cx, cy), a in agg.items():
            if since_ms is not None and not a["recent"]:
                continue  # unchanged since the cursor: not a delta cell
            if (cx, cy) in dot_keys:
                continue  # dot-derived colour wins
            slat, slon = _cell_to_latlon(cx, cy, size)
            cell = {
                "cell_x": cx, "cell_y": cy, "cell_size": size,
                "status": COV_STD, "sample_count": a["n"],
                "first_ts": a["first"], "last_ts": a["last"],
                "acked": False, "heard": False,
                "max_rssi": None, "max_snr": None,
                "sw_lat": slat, "sw_lon": slon,
                "opacity": cell_opacity(a["last"], now_ms, cfg=self.opacity_cfg),
                "last_proven_ts": None,  # std paint proves nothing
                "quality": 1,            # faint underlay rung
                "co_travel": False, "co_travel_dots": 0, "co_travel_pkts": [],
                "obs_teal_pkts": [], "obs_yellow_pkts": [],
                "obs_promotions": [],
                "stdpos": True, "stdpos_srcs": sorted(a["srcs"]),
                "stdpos_count": a["n"],
            }
            if at_ms is not None:
                cell["at"] = at_ms
            out.append(cell)
        return out

    def _grid_replay_compute(self, at_ms, cell_size, actor, since_ms, region_id=None,
                             consumed_hops: int | None = None):
        """DOT-SOURCED CELLS (Gregory's rule, 2026-12-07).

        "Cells represent summarized dots. If it isn't a dot, it doesn't belong
        in a cell." The served grid is summarized from ``ward_dots`` (the
        client dot archive) — NOT from raw observations. A cell exists only
        because a dot landed in it; its status is the best dot kind in it.

        Server observations are retained in full (node pills, co-travel
        history, WS-sync-delay reconciliation via the guid join) but have NO
        paint path of their own. The recon/co-travel promotion machinery that
        used to read observation rows here is retired from the served grid:
        those rungs now ride the client's own dots (a co-travel dot syncs as
        pink; an observer-confirmed dot syncs as teal/yellow).

        ``actor`` / ``consumed_hops`` are observation-only concepts; the dot
        archive carries neither, so a query that filters on them returns no
        cells rather than silently ignoring the filter (the hot-cache path
        falls back here for region/size; those are handled below).
        """
        from . import dot_cells as _dc

        if actor is not None or consumed_hops is not None:
            # Not dot-sourcable — the dot archive has no actor/hops columns.
            # Return empty rather than fabricate a filtered view.
            return []

        size = float(cell_size or self.cell_size)
        out = _dc.compute_dot_cells(self.db, cell_size=size,
                                    at_ms=at_ms, since_ms=since_ms)

        # Standard-position paint (t_b9a0f108): the observer/SQL path must
        # serve status-11 cells too — the paint previously lived only in the
        # hot-cache path, which observer mode (dev AND prod) never uses.
        # Merged UNDER the dot rows: a cell with dots keeps its dot status.
        # Runs before region scoping so std cells get the same bbox filter.
        # dot_keys come from a since-UNFILTERED dot pass: with since_ms set,
        # `out` holds only CHANGED dot cells, and a std row in an unchanged
        # dot cell must still lose to the dot.
        if self._std_paint_enabled():
            dot_keys = {(d["cell_x"], d["cell_y"]) for d in
                        _dc.compute_dot_cells(self.db, cell_size=size,
                                              at_ms=at_ms, since_ms=None)}
            out.extend(self._stdpos_cells(at_ms, since_ms, dot_keys, size))

        if region_id is not None:
            bb = self.db.region_bbox(region_id)
            if bb is None:
                out = []   # no such region / no bbox -> scope to nothing
            else:
                lo_lat, hi_lat, lo_lon, hi_lon = bb
                # cell rectangle (SW..NE) intersection, not SW-corner containment:
                # a region bbox is derived from observation POINTS, so a cell that
                # contains a region point may have its SW corner outside the bbox.
                m_per_deg_lat = math.pi * EARTH_R / 180.0
                m_per_deg_lon = (math.pi * EARTH_R / 180.0
                                 * math.cos(math.radians(GRID_REF_LAT)))
                lat_span = size / m_per_deg_lat
                lon_span = size / m_per_deg_lon
                kept = []
                for d in out:
                    ne_lat = d["sw_lat"] + lat_span
                    ne_lon = d["sw_lon"] + lon_span
                    if (d["sw_lat"] <= hi_lat and ne_lat >= lo_lat
                            and d["sw_lon"] <= hi_lon and ne_lon >= lo_lon):
                        kept.append(d)
                out = kept
        return out

    def _recon_ladder_best(self, status: int, cell: dict, size: float) -> int:
        """Raise a cell's status up to the recon-confirmed TEAL/YELLOW rung.

        A recon/observer confirmation (a DIFFERENT node heard this cell's
        report prove it exists) promotes the cell only toward TEAL (either the
        observed or the observer held a fixed spot) or YELLOW (both moving /
        unknown). It never demotes, and never reaches BIDIR (that needs the
        server's own RF ack). If no observer identity is retained, treat as
        YELLOW (caution — nothing proven fixed).

        HOP EVIDENCE (user model 2026-10-28): when the ping reached the recon
        node via a relay (recon_relay), that relaying node is a THIRD observer
        — the confirmation is stronger -> TEAL, UNLESS the relaying node is
        itself a MOVING recon node (a transient observer) -> YELLOW. The hop
        tier COMBINES with the pair-mobility tier (highest rung wins; a hop
        only raises, never lowers). A relay that is not a known recon node is
        an anonymous third party: still TEAL, but its mobility is unknown so it
        can never be the 'moving recon -> YELLOW' case.

        CO-TRAVEL SUPPRESSION: if the observed and observer are themselves a
        co-travel pair, the confirmation is a SELF-FULFILLING prophecy (two
        radios in a backpack always hear each other) — do NOT promote. Return
        the un-promoted status so the cell keeps its honest coverage colour.
        Also: a relay node that co-travels with the observed OR the observer
        pair is not independent — suppress the HOP contribution (pair tier
        still applies), and flag the cell co-travel (user 2026-10-28).
        """
        from . import observer as _observer
        observed = next((n for n in cell.get("recon_actor", set()) if n is not None), None)
        observe_rs = [n for n in cell.get("recon_obs", set()) if n is not None]
        now = int(cell.get("last_ts") or time.time() * 1000)
        # Co-travel suppression: the confirming pair are traveling together.
        if observed is not None and observe_rs and any(
                self.is_co_travel(observed, o, now_ms=now)
                for o in observe_rs):
            self._mark_co_travel(cell)
            return status
        observed_stationary = self.is_node_stationary(observed, "observed", now_ms=now)
        observer_stationary = any(
            self.is_node_stationary(o, "observer", now_ms=now) for o in observe_rs
        )
        tier = _observer.classify_tier(server_heard=False,
                                       observer_stationary=observer_stationary,
                                       observed_stationary=observed_stationary)
        # Hop evidence: each relay is an independent third observer. Combine by
        # taking the highest rung (hop only raises); a relay that co-travels
        # with the pair is not independent and contributes nothing.
        for relay in cell.get("recon_relay", set()):
            if observed is not None and self.is_co_travel(relay, observed, now_ms=now):
                self._mark_co_travel(cell)
                continue
            if any(self.is_co_travel(relay, o, now_ms=now) for o in observe_rs):
                self._mark_co_travel(cell)
                continue
            relay_stationary = self.is_node_stationary(relay, "observer", now_ms=now)
            hop_tier = _observer.classify_tier(
                server_heard=False,
                observer_stationary=observer_stationary,
                observed_stationary=observed_stationary,
                relay_node=relay,
                relay_is_recon=self.is_recon_node(relay, now_ms=now),
                relay_stationary=relay_stationary,
            )
            tier = _ladder.best(tier, hop_tier) or tier
        return _ladder.best(status, tier) or status

    def _mark_co_travel(self, cell: dict) -> None:
        """Flag a cell as containing a co-travel dot (skip-like, not coverage)."""
        cell["co_travel"] = True

    def cell_detail(self, cx: int, cy: int, cell_size: float | None = None,
                    consumed_hops: int | None = None) -> dict | None:
        """Return the winning observation for one grid cell (cell-click popup).

        DOT-ONLY MODEL (Gregory's rule, 2026-12-07): the served grid is
        summarized from ward_dots, so the popup must mirror the map — a cell
        with NO dot has no detail and returns None. For a cell that DOES have a
        dot, the retained observations supply the popup's evidence (the winning
        dot's actor/relay/hops/dist detail), since those facts live on the
        observation record, not the dot archive.

        Mirrors the served cell's status, then picks the *winning* observation
        = the top dot in the cell (user rule: dots are truth, cells are the top
        recorded dot), i.e. the latest observation whose tier equals the cell
        status (the observation that set / holds the cell's current colour).

        Returns ``None`` if the cell has no dot (or no observations).
        """
        size = float(cell_size or self.cell_size)
        # DOT GATE: the popup mirrors the dot-sourced map. A cell with no dot
        # in it is not a coverage cell — no detail, never a phantom popup.
        if not self._cell_has_dot(cx, cy, size):
            return None
        with self.db.conn() as c:
            raw = c.execute(
                "SELECT * FROM observations WHERE lat IS NOT NULL AND lon IS NOT NULL"
            ).fetchall()
            # Foreign RF gate mirror (see _grid_replay_compute): only actors
            # that run the wardriving app (have posted src='app') count as RF
            # sources. Server-ear-heard foreign nodes are node-pill telemetry.
            client_actors = {r[0] for r in c.execute(
                "SELECT DISTINCT actor_node FROM observations "
                "WHERE src='app' AND actor_node IS NOT NULL")}
        rows = [
            dict(o) for o in raw
            if latlon_to_cell(o["lat"], o["lon"], size) == (cx, cy)
        ]
        # Recon rows land in a cell TWO ways, exactly like _grid_replay_compute:
        # (1) the recon row's OWN position is in this cell, or (2) its observer's
        # OWN position (obs_lat/obs_lon) is in this cell — the observer's own
        # dot is tied to the same confirmation. Collect both so the popup's
        # status mirrors the map when recon promotion applies.
        recon_rows = []
        for o in raw:
            src = o["src"]
            try:
                role = o["observer_role"]
            except (KeyError, IndexError):
                role = None
            if src != "obs" and role not in ("recon", "observer"):
                continue
            # KNOWN-WARDRIVER gate mirror (see _grid_replay_compute): a
            # POSITION_APP hear of a node that never reported itself as a
            # wardriver is ambient telemetry — never popup/promotion evidence.
            try:
                _pnm = o["portnum"]
            except (KeyError, IndexError):
                _pnm = None
            if _pnm == "POSITION_APP" and o["actor_node"] not in client_actors:
                continue
            own = latlon_to_cell(o["lat"], o["lon"], size) == (cx, cy)
            ob = (o["obs_lat"] is not None and o["obs_lon"] is not None
                  and latlon_to_cell(o["obs_lat"], o["obs_lon"], size) == (cx, cy))
            if own or ob:
                recon_rows.append(dict(o))
        if not rows and not recon_rows:
            return None
        cell = {
            "status": None, "sample_count": 0, "last_ts": 0, "first_ts": 0,
            "best_rssi": None, "best_snr": None, "listeners": set(),
            "heard": False, "acked": False, "has_rf": False,
            "recon": bool(recon_rows), "recon_obs": set(), "recon_actor": set(),
            "recon_relay": set(), "recon_pkts": set(),
            # Co-travel dots are EXCLUDED from the cell best-dot calc (mirror
            # _grid_replay_compute): a dot whose evidence traces to a
            # co-traveling partner never wins the cell colour. They are still
            # reported so the popup can say WHY the top dot is what it is.
            "co_travel": False, "co_travel_dots": 0, "co_travel_pkts": set(),
        }
        for o in recon_rows:
            if o["listener_node"] is not None:
                cell["recon_obs"].add(o["listener_node"])
            if o["actor_node"] is not None:
                cell["recon_actor"].add(o["actor_node"])
            if o.get("relay_node") is not None and int(o["relay_node"]) > 0:
                cell["recon_relay"].add(int(o["relay_node"]))
            if o.get("pkt_id") is not None:
                _rpid = int(o["pkt_id"]) & 0xFFFFFFFF
                cell["recon_pkts"].add(_rpid)
                cell.setdefault("recon_promo", {})[_rpid] = {
                    "actor_node": o.get("actor_node"),
                    "listener_node": o.get("listener_node"),
                    "relay_node": (int(o["relay_node"])
                                   if o.get("relay_node") is not None and int(o["relay_node"]) > 0
                                   else None),
                    "hops": o.get("hops"),
                }
            if not cell["last_ts"] or o["ts"] > cell["last_ts"]:
                cell["last_ts"] = o["ts"]
        _co_memo: dict = {}
        def _co(a, b):
            if a is None or b is None:
                return False
            key = (a, b) if a < b else (b, a)
            if key not in _co_memo:
                _co_memo[key] = self.is_co_travel(a, b, now_ms=int(time.time() * 1000))
            return _co_memo[key]
        for o in rows:
            # Foreign RF gate mirror: server-ear-heard foreign nodes never
            # count in the winning-dot calc (node-pill telemetry, not a dot).
            if o.get("src") == "rf" and o.get("actor_node") not in client_actors:
                continue
            # CONSUMED-HOPS ceiling mirror (t_fe41818e): evidence whose known
            # consumed-relay count exceeds the ceiling is excluded exactly
            # like the map.
            if consumed_hops is not None:
                try:
                    _h = o["hops"]
                except (KeyError, IndexError):
                    _h = None
                if _h is not None and int(_h) > consumed_hops:
                    continue
            # Recon rows are confirmations, not dots — they promote (handled
            # above via cell["recon"]) and never add a sample/winner (mirror
            # of _grid_replay_compute's recon branch).
            try:
                _role = o.get("observer_role")
            except (KeyError, IndexError):
                _role = None
            if o.get("src") == "obs" or _role in ("recon", "observer"):
                continue
            heard_from = o.get("heard_from")
            if bool(o.get("client_heard")) and heard_from is not None and (
                    _co(o.get("actor_node"), heard_from)):
                cell["co_travel"] = True
                cell["co_travel_dots"] += 1
                pid = o.get("pkt_id")
                if pid is not None:
                    cell["co_travel_pkts"].add(int(pid) & 0xFFFFFFFF)
                if not cell["last_ts"] or o["ts"] > cell["last_ts"]:
                    cell["last_ts"] = o["ts"]
                continue   # skip-like: contributes nothing to coverage
            cell["sample_count"] += 1
            if not cell["last_ts"] or o["ts"] > cell["last_ts"]:
                cell["last_ts"] = o["ts"]
            if not cell["first_ts"] or o["ts"] < cell["first_ts"]:
                cell["first_ts"] = o["ts"]
            if _usable_rssi(o["rssi"]) and (cell["best_rssi"] is None or o["rssi"] > cell["best_rssi"]):
                cell["best_rssi"] = o["rssi"]
            if o["snr"] is not None and (cell["best_snr"] is None or o["snr"] > cell["best_snr"]):
                cell["best_snr"] = o["snr"]
            if o["listener_node"] is not None:
                cell["listeners"].add(o["listener_node"])
                if o["src"] == "rf":
                    cell["has_rf"] = True
            if o["client_heard"]:
                cell["heard"] = True
            if o["client_acked"]:
                cell["acked"] = True
        if not cell["sample_count"]:
            # Gregory's ruling 2026-11-28: co-travel is DOT evidence only.
            # A cell with no real sample (only co-travel dots, or nothing) has
            # no coverage detail at all — same as _grid_replay_compute, which
            # now excludes pure co-travel cells from the ladder entirely.
            return None
        status = classify(cell["best_rssi"], len(cell["listeners"]),
                          cell["has_rf"], cell["acked"], cell["heard"])
        # Recon confirmation PROMOTES a cell up to TEAL/YELLOW exactly as
        # the map does (mirror rule 2026-10-15 + 2026-10-27): never demote;
        # green (BIDIR) is the top rung and recon can never exceed it.
        if cell.get("recon"):
            status = self._recon_ladder_best(status, cell, size)

        # Winning obs: the highest-tier dot in the cell; tie-break by latest ts.
        # Tier mirrors classify() post-2026-10-27: a client RF hearing with a
        # USABLE signal (-128 < rssi < 0) is BIDIR/green (the "server
        # confirmed" dot); no same-cell ack is required. RX/cyan = acked-app
        # dot, or rf with an unusable measure (0/-128). Tier per
        # _status_ladder/_grid_replay: BIDIR > RX > DISC > (TX/DEAD) > DROP.
        def _usable(o: dict) -> bool:
            return _usable_rssi(o.get("rssi"))

        def _tier(o: dict) -> int:
            if o["src"] == "rf" and _usable(o):
                return 5                                  # BIDIR (green)
            if o["src"] == "rf":
                return 4                                  # RX (unusable measure)
            if o.get("client_acked"):
                return 4                                  # RX: ack dot
            if o.get("client_heard"):
                return 3                                  # DISC
            if o.get("rssi") is not None:
                return 2                                  # TX
            return 1                                      # DROP / DEAD

        # A co-travel dot is skip-like and must NEVER be the cell's top dot:
        # it does not exist for coverage purposes (user 2026-10-25). The winner
        # is chosen from the NON-co-travel rows only; a cell that has ONLY
        # co-travel dots still shows (status CO_TRAVEL) but has no "winning"
        # observation.
        def _is_co(o: dict) -> bool:
            hf = o.get("heard_from")
            return bool(o.get("client_heard")) and hf is not None and _co(o.get("actor_node"), hf)

        real = [o for o in rows if not _is_co(o)]
        if real:
            winner = real[0]
            for o in real[1:]:
                t_o, t_w = _tier(o), _tier(winner)
                if t_o > t_w or (t_o == t_w and o["ts"] >= winner["ts"]):
                    winner = o
        else:
            winner = None

        with self.db.conn() as c:
            _nrow = c.execute(
                "SELECT long_name, short_name FROM nodes WHERE node_num=?",
                (winner["actor_node"],),
            ).fetchone() if winner is not None else None
        return {
            "cell_x": cx, "cell_y": cy, "cell_size": size,
            "status": status,
            "status_name": STATUS_NAME.get(status, "?"),
            "sample_count": cell["sample_count"],
            "co_travel": bool(cell["co_travel"]),
            "co_travel_dots": cell["co_travel_dots"],
            "co_travel_pkts": sorted(cell["co_travel_pkts"]),
            "obs_teal_pkts": sorted(
                k for k, v in (cell.get("recon_promo") or {}).items()
                if status == COV_OBS_TEAL),
            "obs_yellow_pkts": sorted(
                k for k, v in (cell.get("recon_promo") or {}).items()
                if status == COV_OBS_YELLOW),
            "obs_promotions": [
                {"pkt_id": k, **{kk: vv for kk, vv in v.items() if kk != "pkt_id"}}
                for k, v in (cell.get("recon_promo") or {}).items()
            ],
            "first_ts": cell["first_ts"], "last_ts": cell["last_ts"],
            "winning": None if winner is None else {
                "ts": winner["ts"], "src": winner["src"],
                "actor_node": winner["actor_node"],
                "listener_node": winner["listener_node"],
                "long_name": _nrow["long_name"] if _nrow is not None else None,
                "short_name": _nrow["short_name"] if _nrow is not None else None,
                "rssi": winner["rssi"], "snr": winner["snr"],
                "portnum": winner["portnum"],
                "manual_position": winner["manual_position"],
                # Hops detail (t_fe41818e): how many relays were consumed getting
                # this evidence to its listener (0 = direct, NULL = unknown),
                # the relaying node ID when a hop existed, and the straight-line
                # distance from the dot to the listener's own position (null for
                # a plain app report — no listener fix).
                "hops": winner.get("hops"),
                "relay_node": winner.get("relay_node"),
                "dist_m": self._listener_dist_m(winner),
            },
        }

    def _listener_dist_m(self, o: dict) -> float | None:
        """Distance (m) from the observation point to the listener's own fix.

        Zero-or-falsey listener positions (no obs_lat/obs_lon) mean the
        listener could not place itself — return None (unknown), never 0.
        """
        from . import observer as _observer
        try:
            lat, lon = o.get("lat"), o.get("lon")
            ola, olo = o.get("obs_lat"), o.get("obs_lon")
        except (KeyError, IndexError):
            return None
        if not all(isinstance(x, (int, float)) for x in (lat, lon, ola, olo)):
            return None
        try:
            return round(_observer._dist_m(float(lat), float(lon), float(ola), float(olo)), 1)
        except (TypeError, ValueError):
            return None

    def grid_snapshot_at(self, at_ms: int) -> list[dict]:
        """Back-compat wrapper: replay as-of a past timestamp at default size."""
        return self.grid_replay(at_ms=at_ms)

    def _cell_quality(self, cell: dict, now: int) -> int:
        """Effective quality 0..3 for a cell.

        Base grade from coverage status:
          BIDIR (confirmed both ways)  -> 3
          RX (heard) / DISC (discovered)-> 2
          TX (sent) / DEAD             -> 1
          DROP (no coverage)           -> 0
        Confidence modifiers: more samples +1 (cap 3); a stale cell (oldest
        sample older than retention) is penalized -1; a currently below-grade
        status with recent proven history holds 2 rather than dropping hard.
        """
        status = cell.get("status")
        base = {COV_BIDIR: 3, COV_RX: 2, COV_DISC: 2, COV_TX: 1, COV_DEAD: 1, COV_DROP: 0}.get(status, 1)

        # recency: penalize a stale cell that hasn't been updated in a while
        last = cell.get("last_ts") or 0
        fresh_ms = int(self.retention_hours * 3600 * 1000)
        if last and (now - last) > fresh_ms:
            base -= 1

        # sample confidence: modest boost from repeated sightings
        samples = cell.get("sample_count") or 0
        if samples >= 5:
            base += 1
        elif samples >= 2:
            base += 1 if status == COV_RX else 0

        return max(0, min(3, base))
