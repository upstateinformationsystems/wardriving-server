# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""In-memory hot cache: the single served path for /api/grid (Option B).

DOT-SOURCED CELLS (Gregory's rule, 2026-12-07): "Cells represent summarized
dots. If it isn't a dot, it doesn't belong in a cell." The mirror loads the
client dot archive (``ward_dots``, synced via /api/dots) — NOT the raw
observations table. A cell exists only because a dot landed in it; its status
is the best dot kind in the cell. Server observations are retained in full
(node pills, co-travel history, WS-sync-delay reconciliation) but have NO
paint path of their own — see wardriving/dot_cells.py for the rule and the
kind->status ladder.

History (2026-12-04 Option B): the observations table used to BE the dot here
("every tx/rx/ack/hear event is one row"). That model let raw radio events
paint cells directly; the 2026-12-07 rule replaces it with the client's own
session dots as the only paintable artifact.

This module replaces the materialized grid_cells table + the O(N) Python
grid_replay() scan for the SERVED path. It loads ward_dots into SQLite
:memory: with covering indexes, then answers /api/grid queries in
single-digit milliseconds with NO cache-invalidation state to keep in sync
(the rebuild IS the invalidation).

Cell keying mirrors wardriving.coverage.latlon_to_cell EXACTLY (same EARTH_R,
same GRID_REF_LAT, same floor) so cells render back to true positions.
"""
from __future__ import annotations

import logging
import math
import sqlite3
import threading
import time

# Mirror of coverage.py constants (kept here so this module stays a leaf:
# coverage imports db, app imports both — no circular imports).
EARTH_R = 6371000.0
GRID_REF_LAT = 43.0
M_LAT = math.pi * EARTH_R / 180.0
M_LON = math.pi * EARTH_R / 180.0 * math.cos(math.radians(GRID_REF_LAT))

# Coverage ladder (db.py COV_* values). NOTE: the enum values are NOT
# ladder-ordered (COV_RX=5 > COV_DISC=6 numerically, but RX outranks DISC).
# All comparisons go through an explicit RANK; status is mapped back at the end.
COV_DROP = 0
COV_BIDIR = 1
COV_RX = 5
COV_DISC = 6
COV_OBS_YELLOW = 9
COV_OBS_TEAL = 8
COV_STD = 11          # standard-position-only paint (t_5186af76) — faint underlay
STD_KEY = "standard_positions_paint"  # server_config toggle, default OFF

# Ladder rank: higher wins. Monotone climb semantics (cell = top rung of its
# dots, user model 2026-10-11): MAX over per-dot ranks. The dot-grading model
# (2026-12-07) adds the observer rungs: a recon hearing grades the dot
# teal/yellow, so the cell ladder must carry them too (green stays on top).
_RANK_BY_STATUS = {COV_DROP: 0, COV_DISC: 1, COV_RX: 2,
                   COV_OBS_YELLOW: 3, COV_OBS_TEAL: 4, COV_BIDIR: 5}
_STATUS_BY_RANK = {0: COV_DROP, 1: COV_DISC, 2: COV_RX,
                   3: COV_OBS_YELLOW, 4: COV_OBS_TEAL, 5: COV_BIDIR}


def dot_rung(kind: str) -> int:
    """Per-dot LADDER RANK (0=lowest) from the wire dot kind (color hex).

    Mirrors wardriving.dot_cells.DOT_KIND_BY_COLOR / _KIND_RANK — the served
    cell's status is the best dot kind in it (Gregory's rule 2026-12-07: cells
    summarize dots, and nothing that isn't a dot belongs in a cell).

    5 BIDIR — GREEN: the server's RF ear confirmed THIS dot (server_ack).
    4 TEAL  — a recon hearing resolved the fixed-spot / hop tier.
    3 YELLOW — a recon hearing resolved the moving-pair tier.
    2 RX   — CYAN: the mesh acked this dot.
    1 DISC — PURPLE: a third party heard this dot here.
    0 DROP — GRAY/RED/PINK/BLACK/WHITE: pending, timeout, or skip-like.
    -1 NON-PAINT — registry markers (e.g. 'guid'): stored for the guid join
    but NEVER painted (Gregory 2026-12-08: red cell after wipe was a guid row).
    """
    if not kind:
        return 0
    k = str(kind).strip().lower()
    if k == "guid":      # REGISTRY MARKER — never paints
        return -1
    if k == "#1e7e34":   # GREEN  — server-confirmed
        return 5
    if k == "#0d9488":   # TEAL   — observer-confirmed (fixed/hop)
        return 4
    if k == "#fadb14":   # YELLOW — observer-confirmed (moving pair)
        return 3
    if k == "#17a2b8":   # CYAN   — acked
        return 2
    if k == "#b388ff":   # PURPLE — heard
        return 1
    return 0             # everything else (gray/red/pink/black/white/unknown)


def _cell_x(lon: float, size: float = 300.0) -> int:
    """Mirror of coverage.latlon_to_cell x (fixed GRID_REF_LAT, floor)."""
    return math.floor(lon * M_LON / size)


def _cell_y(lat: float, size: float = 300.0) -> int:
    """Mirror of coverage.latlon_to_cell y (fixed GRID_REF_LAT, floor)."""
    return math.floor(lat * M_LAT / size)


class _DefaultOpacityConfig:
    """Defaults-only opacity stand-in (no DB handle: tests / fakes).

    Serves the historical curve — full 1.0 for 30 days, linear decay to a
    0.10 floor over 30 days — so the hot cache keeps working when it was
    built without a DB handle. Real deployments always have the DB handle
    and use the admin-configurable OpacityConfig instead.
    """
    _FULL_MS = 30 * 24 * 3600 * 1000
    _DECAY_MS = 30 * 24 * 3600 * 1000
    _TOP = 1.0
    _FLOOR = 0.10

    def floor(self) -> float:
        return self._FLOOR

    def top(self) -> float:
        return self._TOP

    def opacity(self, last_ts, now_ms) -> float:
        if not last_ts:
            return self._FLOOR
        age = now_ms - last_ts
        if age <= self._FULL_MS:
            return self._TOP
        t = (age - self._FULL_MS) / self._DECAY_MS
        return max(self._FLOOR, round(
            self._TOP - (self._TOP - self._FLOOR) * t, 3))


class HotCache:
    """Thread-safe in-memory SQLite cache of recent observations."""

    def __init__(self, db_path: str, days: int = 7,
                 refresh_interval_s: float = 60.0, db=None,
                 min_refresh_interval_s: float = 5.0):
        self.db_path = db_path
        self.days = days
        self.refresh_interval = refresh_interval_s
        # HANG FIX (2026-12-06): MINIMUM seconds between rebuilds, regardless
        # of generation. The generation-based check below fires on EVERY write
        # (ingest bumps it many times/sec when the ear is churning), so without
        # a floor a burst of client polls each triggered a fresh multi-second
        # full-table rebuild — the server saturated its accept queue and looked
        # hung. A coverage map a few seconds stale is fine; a hung server is
        # not. Env-overridable via WARD_HOT_CACHE_MIN_REFRESH_S (0 disables the
        # floor, restoring always-fresh behavior for tests).
        self.min_refresh_interval = float(min_refresh_interval_s)
        # Optional DB handle for generation-based invalidation: when set,
        # needs_refresh() also returns True whenever the DB's write
        # generation advanced since the last rebuild. Catches EVERY write
        # (ingest, /api/report, direct seeds, admin reset) without per-write
        # hooks. None keeps the age-only behavior (tests/fakes).
        self._db = db
        self._gen_at_refresh = None
        # Admin-configurable opacity curve (2026-12-08): built lazily from the
        # DB handle; None-db (tests/fakes) falls back to the historical
        # defaults via _opacity_cfg().
        self._opacity_cfg_obj = None
        self._mem = sqlite3.connect(":memory:", check_same_thread=False)
        self._mem.row_factory = sqlite3.Row
        self._mem.create_function("dot_rung", 1, dot_rung, deterministic=True)
        self._lock = threading.RLock()
        self.last_refresh = 0.0
        self.last_count = 0
        # HANG FIX (2026-12-06): count of writes (invalidate() calls) since the
        # last rebuild. needs_refresh() uses it to let the first read after a
        # write through (write-then-read correctness) while the floor collapses
        # a burst of polls-with-no-new-writes. reset to 0 by refresh().
        self._writes_since_refresh = 0
        # HANG FIX 2 (2026-12-06 03:00): the throttle above still let EVERY
        # write-triggered poll run a FULL ~30k-row rebuild (3.7s+ uncontended,
        # 13-17s under GIL contention — 218 rebuilds/30min in the prod journal,
        # /api/health at 5-24s). Observations are append-only (the only UPDATEs
        # touch observer_role/survey_paired, which the served path never reads;
        # the only DELETE is the admin wipe), so refresh() now takes an
        # INCREMENTAL path: insert rows newer than the high-water mark _hw in
        # milliseconds, keeping write-then-read synchronous and correct. A FULL
        # rebuild runs only when the mirror is cold or the disk table was
        # reset/wiped underneath us (MAX(id) regression check).
        self._hw = 0                 # high-water mark: max observations.id mirrored
        self._shw = 0                # high-water mark: max standard_positions.id mirrored
        # GRADE WATERMARK (2026-12-07 dot-grading model): max ward_dots.graded_ts
        # mirrored. Grading raises a dot's kind IN PLACE (an UPDATE), which the
        # append-only id > _hw delta would never see — so the incremental path
        # ALSO re-fetches rows graded since this mark (their kind changed under
        # an existing id). 0 = nothing graded yet.
        self._ghw = 0
        # Staged grade watermark for the incremental pass (committed with _hw
        # after the mirror insert lands, so a failed insert never skips grades).
        self._pending_ghw = 0
        self._built = False          # has the mirror ever been built?
        # Single-flight gate: at most ONE rebuild runs at a time. A request
        # that arrives while a rebuild is in flight serves the current mirror
        # (stale by at most one rebuild cycle) instead of queueing on it —
        # thread-pileup on the cache lock was the accept-queue hang.
        self._flight = threading.Lock()
        # Cell count of the most recent UNSFILTERED query_cells() — /api/health
        # and friends read this for free instead of paying a ~300ms full grid
        # query per poll just to render a count.
        self._last_cell_count = None

    # ── lifecycle ──────────────────────────────────────────────────────

    def refresh(self) -> int:
        """Bring the mirror up to date. Incremental (append-only fast path,
        milliseconds) when the mirror is already built and the disk table has
        not been reset underneath us; a FULL rebuild otherwise (cold start, or
        MAX(id) regression — e.g. the admin wipe re-starting rowids).

        HANG FIX 2 (2026-12-06): this is what keeps request threads from
        starving. The write-triggered poll burst that caused the hang now costs
        one indexed MAX(id) probe plus a handful of INSERTs instead of a
        3.7-17s full-table rebuild per poll.
        """
        if self._built:
            n = self._refresh_incremental()
            if n is not None:
                return n
        return self._refresh_full()

    def _refresh_incremental(self) -> int | None:
        """Insert rows newer than the high-water mark. Returns None when the
        incremental path does not apply (caller falls back to a full rebuild):
        disk table wiped/reset (MAX(id) regressed or vanished while the mirror
        holds data), or any read error.

        observations are append-only with monotone rowids (INTEGER PRIMARY
        KEY: next id = max+1, assigned under the write lock), and the served
        columns are never UPDATEd — so "everything with id > _hw" is exactly
        the delta. Non-positioned rows are fetched-and-skipped (they never
        paint) but still advance the watermark, so a later positioned row can
        never hide below it.
        """
        try:
            disk = sqlite3.connect(self.db_path)
            disk.row_factory = sqlite3.Row
            try:
                # ward_dots may not exist yet (cold test DB, pre-DotArchive
                # init) — treat as empty, same as the full-rebuild path.
                has_table = disk.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='ward_dots'").fetchone() is not None
                if not has_table:
                    mx = None
                    if self.last_count > 0 or self._hw > 0:
                        return None
                    rows: list = []
                else:
                    mx = disk.execute(
                        "SELECT MAX(id) FROM ward_dots").fetchone()[0]
                    if mx is None:
                        # Empty table: a reset only matters if we mirrored data.
                        if self.last_count > 0 or self._hw > 0:
                            return None
                        rows = []
                    elif mx < self._hw:
                        # Wiped and/or re-seeded with lower rowids → full rebuild.
                        return None
                    else:
                        # PERF (2026-12-16): the single OR predicate defeated
                        # both available indexes (rowid range on id,
                        # idx_ward_dots_graded on graded_ts) and forced a
                        # full-table SCAN of ward_dots on EVERY incremental
                        # pass — O(total dot history) on the poll path, growing
                        # with the unbounded archive (SEC-22: no retention on
                        # ward_dots). Split into two index-backed fetches,
                        # merged in Python: id > hw (rowid SEARCH, ~0.02 ms)
                        # and graded_ts > ghw (idx_ward_dots_graded SEARCH,
                        # ~0.02-0.14 ms). The branches can overlap (a NEW row
                        # inserted already-graded matches both), so dedupe by
                        # id — same row set as the OR, fetched once each.
                        # NOTE: do NOT recombine as
                        # `graded_ts > ? AND id <= ?` in one statement — the
                        # extra rowid predicate derails the planner into a
                        # rowid<? full scan (measured 11.8 ms vs 0.02 ms on
                        # the prod copy, 2026-12-16).
                        # Merge resolution 2026-12-26: graded_ts rides along in
                        # BOTH fetches — main's mirror carries it so the
                        # ?since= delta can re-serve cells whose dot was graded
                        # in place (graded_ts >= since).
                        rows_a = disk.execute(
                            """SELECT id, ts, lat, lon, kind, client_id, count, graded_ts
                               FROM ward_dots
                               WHERE id > ?""", (self._hw,)).fetchall()
                        rows_b = disk.execute(
                            """SELECT id, ts, lat, lon, kind, client_id, count, graded_ts
                               FROM ward_dots
                               WHERE graded_ts > ?""", (self._ghw,)).fetchall()
                        if rows_b:
                            seen = {r["id"] for r in rows_a}
                            rows = list(rows_a) + [r for r in rows_b
                                                   if r["id"] not in seen]
                            rows.sort(key=lambda r: r["id"])
                        else:
                            rows = rows_a
                        # Advance the grade watermark to the max graded_ts on
                        # disk, so the next incremental pass only re-fetches
                        # rows graded AFTER this point. (The dedupe above keeps
                        # the mirror consistent for overlap rows; OR REPLACE
                        # still guards the concurrent-full-rebuild race.)
                        graded_max = disk.execute(
                            "SELECT MAX(graded_ts) FROM ward_dots").fetchone()[0]
                        self._pending_ghw = (int(graded_max)
                                             if graded_max is not None else self._ghw)
                # Standard positions (t_5186af76): mirror new rows by id
                # high-water mark, same append-only logic as dots. Guarded:
                # a pre-ingest DB has no table yet -> nothing to mirror.
                if disk.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' "
                        "AND name='standard_positions'").fetchone():
                    self._std_rows = disk.execute(
                        "SELECT id, ts, lat, lon, src, paint_ok"
                        " FROM standard_positions WHERE id > ?",
                        (self._shw,)).fetchall()
                else:
                    self._std_rows = []
            finally:
                disk.close()
        except Exception:
            logging.getLogger(__name__).exception(
                "hot cache incremental refresh failed — falling back to full")
            return None

        hw = self._hw
        for r in rows:
            if r["id"] > hw:
                hw = r["id"]
        positioned = [r for r in rows
                      if r["lat"] is not None and r["lon"] is not None]
        with self._lock:
            # Explicit transaction: sqlite3's implicit-BEGIN on INSERT would
            # otherwise leave the connection mid-transaction, and the next
            # full rebuild's BEGIN would die with "cannot start a transaction
            # within a transaction" (silently swallowed by the SWR rebuilder —
            # seen as ghost cells surviving an admin wipe, 2026-12-06).
            self._mem.execute("BEGIN")
            try:
                # OR REPLACE: idempotent if a concurrent full rebuild already
                # landed the same rows (single-flight normally prevents this).
                self._mem.executemany(
                    "INSERT OR REPLACE INTO dots VALUES "
                    "(?,?,?,?,?,?,?,?,?,?,?,?)",
                    [(r["id"], r["ts"], r["lat"], r["lon"], r["kind"],
                      r["client_id"], max(1, int(r["count"] or 1)),
                      _cell_x(r["lon"]), _cell_y(r["lat"]), r["ts"],
                      # rung materialized at insert (pure fn of kind) so
                      # graded re-fetches carry the updated rung too.
                      dot_rung(r["kind"]),
                      # Merge resolution 2026-12-26: graded_ts rides on the
                      # mirror too — the ?since= delta re-serves cells whose
                      # dot was graded in place (graded_ts >= since).
                      r["graded_ts"] if "graded_ts" in r.keys() else None)
                     for r in positioned])
                self._mem.execute("COMMIT")
            except Exception:
                try:
                    self._mem.execute("ROLLBACK")
                except Exception:
                    pass
                logging.getLogger(__name__).exception(
                    "hot cache incremental insert failed — falling back to full")
                return None
            self.last_refresh = time.time()
            self.last_count += len(positioned)
            self._hw = hw
            # Mirror new standard_positions rows (paint_ok is the ingest
            # precision-floor verdict; paint gating happens at query time).
            # Explicit transaction: the dots insert already committed, so
            # this needs its own BEGIN/COMMIT to avoid a dangling transaction.
            self._mem.execute("BEGIN")
            try:
                for r in getattr(self, "_std_rows", []) or []:
                    if r["lat"] is not None and r["lon"] is not None:
                        self._mem.execute(
                            "INSERT OR REPLACE INTO stdpos VALUES (?,?,?,?,?,?,?,?)",
                            (r["id"], r["ts"], r["lat"], r["lon"], r["src"],
                             int(r["paint_ok"] or 0),
                             _cell_x(r["lon"]), _cell_y(r["lat"])))
                    if r["id"] > self._shw:
                        self._shw = r["id"]
                self._mem.execute("COMMIT")
            except Exception:
                try:
                    self._mem.execute("ROLLBACK")
                except Exception:
                    pass
                logging.getLogger(__name__).exception(
                    "hot cache stdpos insert failed")
            self._ghw = self._pending_ghw
            self._writes_since_refresh = 0
            if self._db is not None:
                try:
                    self._gen_at_refresh = self._db.generation()
                except Exception:
                    self._gen_at_refresh = None
        if positioned:
            logging.getLogger(__name__).debug(
                "hot cache incremental: +%d dots (%d total)",
                len(positioned), self.last_count)
        return len(positioned)

    def _refresh_full(self) -> int:
        """Rebuild the in-memory copy from disk. The rebuild IS the
        invalidation: no generation counters, no write-through hooks — the
        next query after a rebuild simply sees fresh rows.

        Loads ALL positioned observations (no age cutoff): the cache is a
        complete mirror of grid_replay's input, so an unfiltered /api/grid
        returns the same cells as the full replay. At PROD scale (~29k rows)
        this is ~30 MB; it runs at cold start and after a detected wipe, not
        on the poll path (HANG FIX 2)."""
        t0 = time.monotonic()

        disk = sqlite3.connect(self.db_path)
        disk.row_factory = sqlite3.Row
        try:
            # The dot archive (ward_dots) is created by DotArchive at app
            # startup. Before it exists (cold test DBs, pre-init) treat the
            # mirror as empty rather than crashing the served path.
            has_table = disk.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name='ward_dots'").fetchone() is not None
            if not has_table:
                rows, mx, graded_max = [], None, None
            else:
                rows = disk.execute(
                    """SELECT id, ts, lat, lon, kind, client_id, count, graded_ts
                       FROM ward_dots
                       WHERE lat IS NOT NULL AND lon IS NOT NULL""").fetchall()
                # Watermark covers ALL rows (positioned or not) so the
                # incremental path never re-scans or skips anything above
                # this point.
                mx = disk.execute(
                    "SELECT MAX(id) FROM ward_dots").fetchone()[0]
                # Grade watermark captured while the connection is open (the
                # full rebuild mirrors graded kinds, so the incremental path
                # only re-fetches rows graded AFTER this point).
                graded_max = disk.execute(
                    "SELECT MAX(graded_ts) FROM ward_dots").fetchone()[0]
        finally:
            disk.close()
        # Standard positions mirror (t_5186af76): loaded regardless of
        # the ward_dots branch above; guarded for pre-ingest DBs.
        try:
            _disk2 = sqlite3.connect(self.db_path)
            _disk2.row_factory = sqlite3.Row
            if _disk2.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' "
                    "AND name='standard_positions'").fetchone():
                _std_all = _disk2.execute(
                    "SELECT id, ts, lat, lon, src, paint_ok"
                    " FROM standard_positions"
                    " WHERE lat IS NOT NULL AND lon IS NOT NULL").fetchall()
                _std_max = _disk2.execute(
                    "SELECT MAX(id) FROM standard_positions").fetchone()[0]
            else:
                _std_all, _std_max = [], None
            _disk2.close()
        except Exception:
            _std_all, _std_max = [], None

        with self._lock:
            # Defense in depth: never inherit a leaked transaction from any
            # path (the implicit-BEGIN bug this guards against is fixed in
            # _refresh_incremental, but a half-failed rebuild must not wedge
            # the mirror's connection).
            if self._mem.in_transaction:
                try:
                    self._mem.execute("ROLLBACK")
                except Exception:
                    pass
            self._mem.execute("BEGIN")
            self._mem.execute("DROP TABLE IF EXISTS dots")
            self._mem.execute("""
                CREATE TABLE dots (
                    dot_id INTEGER PRIMARY KEY,
                    ts INTEGER NOT NULL,
                    lat REAL, lon REAL,
                    kind TEXT,
                    client_id TEXT,
                    count INTEGER,
                    cell_x INTEGER, cell_y INTEGER,
                    eff_ts INTEGER,
                    rung INTEGER,
                    graded_ts INTEGER
                )""")
            self._mem.execute(
                "CREATE INDEX idx_dots_cell_ts ON dots(cell_x, cell_y, ts)")
            self._mem.execute(
                "CREATE INDEX idx_dots_ts ON dots(ts)")
            self._mem.execute(
                "CREATE INDEX idx_dots_client ON dots(client_id)")

            self._mem.executemany(
                "INSERT INTO dots VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                [(r["id"], r["ts"], r["lat"], r["lon"], r["kind"],
                  r["client_id"], max(1, int(r["count"] or 1)),
                  _cell_x(r["lon"]), _cell_y(r["lat"]), r["ts"],
                  # PERF (2026-12-16): rung is a pure function of kind —
                  # materialize it at mirror-load time so query_cells never
                  # pays a Python UDF call per row per served query (~55-60 ms
                  # at 20k dots; SQL-only 115 ms -> 60 ms, output identical).
                  dot_rung(r["kind"]),
                  # Merge resolution 2026-12-26: graded_ts rides on the mirror
                  # too — the ?since= delta re-serves cells graded in place.
                  r["graded_ts"] if "graded_ts" in r.keys() else None)
                 for r in rows])
            self._mem.execute("DROP TABLE IF EXISTS stdpos")
            self._mem.execute("""
                CREATE TABLE stdpos (
                    id INTEGER PRIMARY KEY, ts INTEGER NOT NULL,
                    lat REAL, lon REAL, src TEXT, paint_ok INTEGER,
                    cell_x INTEGER, cell_y INTEGER
                )""")
            self._mem.execute(
                "CREATE INDEX idx_stdpos_cell_ts ON stdpos(cell_x, cell_y, ts)")
            self._mem.executemany(
                "INSERT INTO stdpos VALUES (?,?,?,?,?,?,?,?)",
                [(r["id"], r["ts"], r["lat"], r["lon"], r["src"],
                  int(r["paint_ok"] or 0), _cell_x(r["lon"]), _cell_y(r["lat"]))
                 for r in _std_all])
            self._mem.execute("COMMIT")
            self.last_refresh = time.time()
            self.last_count = len(rows)
            self._hw = mx or 0
            self._shw = _std_max or 0
            # A full rebuild mirrors every row including any graded kinds, so
            # advance the grade watermark to the captured disk max (a later
            # incremental pass only re-fetches rows graded AFTER this point).
            self._ghw = int(graded_max) if graded_max is not None else 0
            self._built = True
            # HANG FIX (2026-12-06): this rebuild now reflects every write that
            # landed before it — clear the write counter so the next poll doesn't
            # rebuild again just because writes happened during the build.
            self._writes_since_refresh = 0
            # Record the DB generation this rebuild reflects, so
            # needs_refresh() can detect writes that happened after it.
            if self._db is not None:
                try:
                    self._gen_at_refresh = self._db.generation()
                except Exception:
                    self._gen_at_refresh = None

        elapsed = time.monotonic() - t0
        if elapsed > 0.5:
            # Only the slow path logs; incremental refreshes are sub-10ms.
            logging.getLogger(__name__).info(
                "HotCache rebuilt: %d dots in %.2fs", len(rows), elapsed)
        return len(rows)
    def needs_refresh(self) -> bool:
        # HANG FIX (2026-12-06): throttle REBUILDS during a write/poll burst,
        # without ever hiding a write from the next read. The hang was a
        # churning ear making every /api/grid + /api/health poll rebuild the
        # full table. The fix: any WRITE detected since the last rebuild (via
        # invalidate()'s counter OR a DB generation mismatch) ALWAYS earns one
        # rebuild through, so write-then-read stays correct (tests, a client
        # refreshing right after reporting). The floor only stops REPEATED
        # rebuilds when a poll arrives with nothing new since the last build
        # (the mirror is dirty solely via the age safety net). Net: a burst of
        # polls collapses to ~one rebuild per window once the data stops
        # changing, instead of one rebuild per poll.
        write_detected, age_only = self._staleness()
        if not write_detected and not age_only:
            return False
        if write_detected:
            # A real write landed since the last rebuild -> always serve it.
            return True
        # Age-only dirtiness (out-of-band change, no write signal): honor the
        # floor so a quiet mirror isn't rebuilt on every poll.
        if (self.min_refresh_interval > 0
                and (time.time() - self.last_refresh) < self.min_refresh_interval):
            return False
        return True

    def _staleness(self) -> tuple[bool, bool]:
        """(write_detected, age_only): is the mirror behind, and by what?

        write_detected — a write landed since the last rebuild (invalidate()
        counter > 0, or the DB generation moved). These must always rebuild.
        age_only — the mirror is only behind because refresh_interval elapsed
        (covers out-of-band DB changes with no write signal); floor-throttled.
        """
        write_detected = False
        if self._db is not None:
            if self._writes_since_refresh > 0:
                write_detected = True
            elif self._gen_at_refresh is None:
                write_detected = True
            else:
                try:
                    if self._db.generation() != self._gen_at_refresh:
                        write_detected = True
                except Exception:
                    pass
        age_only = (time.time() - self.last_refresh) > self.refresh_interval
        return write_detected, age_only

    def _opacity_cfg(self):
        """The admin-configurable opacity curve (2026-12-08).

        Built lazily from the DB handle. When no DB handle exists (tests /
        fakes) or the config module is unavailable, returns a defaults-only
        stand-in so the historical curve (1.0 dwell 30 d → 0.10 floor) still
        serves. The DB layer caches the config read (5 s TTL) and
        set_config() invalidates it, so a change reaches the served cells
        without a restart.
        """
        if self._opacity_cfg_obj is None:
            try:
                from .opacity_config import OpacityConfig
                if self._db is not None:
                    self._opacity_cfg_obj = OpacityConfig(self._db)
                else:
                    self._opacity_cfg_obj = _DefaultOpacityConfig()
            except Exception:
                self._opacity_cfg_obj = _DefaultOpacityConfig()
        return self._opacity_cfg_obj

    def invalidate(self) -> None:
        """Mark the mirror stale (write-through hook for ingest).

        HANG FIX (2026-12-06): this no longer zeroes last_refresh. The old
        behavior forced a rebuild on the very next query, and since ingest
        calls invalidate() on EVERY stored observation, a churning ear kept
        the cache permanently stale — every poll rebuilt (the accept-queue
        hang). Instead we flag the mirror dirty (generation marker cleared +
        a write counter bumped) so the NEXT read rebuilds once (write-then-read
        stays correct), while needs_refresh()'s floor collapses a burst of
        polls-with-no-new-writes into ~one rebuild per window."""
        self._gen_at_refresh = None
        self._writes_since_refresh += 1

    def ensure_fresh(self) -> None:
        """Rebuild if the mirror is stale (age or generation). Called at the top
        of every query so ANY reader — /api/grid, /api/regions, /api/health,
        /api/stats — sees fresh data without each call site remembering to
        refresh.

        HANG FIX (2026-12-06): the rebuild is NOT cheap — a full ~30k-row scan +
        in-memory SQLite rebuild is 3-5s at prod scale (the old 'sub-100ms' note
        was wrong). The hang came from rebuilding SYNCHRONOUSLY on every poll
        while a churning ear kept the mirror dirty: 8 concurrent polls each
        blocked a waitress thread for seconds and saturated the TCP accept queue.
        needs_refresh() now throttles repeated rebuilds (a write earns one
        rebuild through; a poll with nothing new rides the floor), so a write
        burst collapses instead of rebuilding per poll. Write-then-read stays
        correct: a write always earns its rebuild, so an immediate read sees it.

        HANG FIX 2 (2026-12-06): two more guarantees on this path.
        1. SINGLE-FLIGHT: at most one rebuild runs at a time. A request that
           arrives while a rebuild is in flight serves the current mirror
           (stale by at most one cycle) instead of queueing behind it — the
           thread pileup on the cache lock is what saturated the accept queue.
        2. The common case is no longer a rebuild at all: refresh() takes the
           incremental append path (milliseconds), so even a write-triggered
           poll never blocks a request thread for seconds."""
        if not self.needs_refresh():
            return
        if not self._flight.acquire(blocking=False):
            # A rebuild is in flight on another thread — serve the current
            # mirror; the in-flight rebuild lands the fresh rows momentarily.
            return
        try:
            self.refresh()
        finally:
            self._flight.release()

    def peek_cell_count(self) -> int | None:
        """Cell count of the most recent UNSFILTERED query_cells() — free to
        read (no query, no rebuild). None until a grid query has run. Used by
        /api/health & friends, which only need a number and used to pay a
        ~300ms full grid query per poll for it."""
        return self._last_cell_count

    # ── queries ────────────────────────────────────────────────────────

    def _std_paint_enabled(self) -> bool:
        """Admin toggle `standard_positions_paint` (server_config). Default
        OFF; any read failure (fake DB handles in tests) means OFF — the
        paint path must never turn itself on by accident."""
        get = getattr(self._db, "get_config", None)
        if get is None:
            return False
        try:
            return bool(get(STD_KEY, 0))
        except Exception:
            return False

    def _stdpos_cells(self, at_ms, since_ms, dot_keys) -> list[dict]:
        """Standard-position-only cells (status COV_STD), merged UNDER dots.

        Only rows with paint_ok=1 (the ingest precision-floor verdict,
        <= PRECISION_FLOOR_M) paint. Cells already in `dot_keys` are skipped:
        dot-derived colour always takes precedence — standard positions are
        the faint layer underneath, never a rung. No dot is created here.
        """
        try:
            rows = [dict(r) for r in self._mem.execute(
                "SELECT cell_x, cell_y, ts, src FROM stdpos WHERE paint_ok=1"
            ).fetchall()]
        except Exception:
            return []  # mirror predates the stdpos table (defensive)
        agg = {}
        for r in rows:
            if at_ms is not None and r["ts"] > at_ms:
                continue
            a = agg.setdefault((r["cell_x"], r["cell_y"]),
                               {"n": 0, "first": r["ts"], "last": r["ts"],
                                "srcs": set(), "recent": False})
            a["n"] += 1
            a["first"] = min(a["first"], r["ts"])
            a["last"] = max(a["last"], r["ts"])
            a["srcs"].add(r["src"])
            if since_ms is not None and r["ts"] >= since_ms:
                a["recent"] = True
        out = []
        for (cx, cy), a in agg.items():
            if since_ms is not None and not a["recent"]:
                continue  # unchanged since the cursor: not a delta cell
            if (cx, cy) in dot_keys:
                continue  # dot-derived colour wins
            out.append({
                "cell_x": cx, "cell_y": cy, "cell_size": 300.0,
                "status": COV_STD, "sample_count": a["n"],
                "first_ts": a["first"], "last_ts": a["last"],
                "acked": False, "heard": False,
                "max_rssi": None, "max_snr": None,
                "sw_lat": cy * 300.0 / M_LAT, "sw_lon": cx * 300.0 / M_LON,
                "opacity": self._opacity_cfg().opacity(a["last"],
                                                       int(time.time() * 1000)),
                "last_proven_ts": None,  # std paint proves nothing
                "quality": 1,            # faint underlay rung
                "co_travel": False, "co_travel_dots": 0, "co_travel_pkts": [],
                "obs_teal_pkts": [], "obs_yellow_pkts": [],
                "obs_promotions": [],
                "stdpos": True, "stdpos_srcs": sorted(a["srcs"]),
                "stdpos_count": a["n"],
            })
        return out

    def query_cells(self, at_ms: int | None = None, since_ms: int | None = None,
                    actor: int | None = None,
                    consumed_hops: int | None = None) -> list[dict]:
        """Cell summary with the full /api/grid filter set.

        DOT-SOURCED (Gregory's rule, 2026-12-07): "Cells represent summarized
        dots. If it isn't a dot, it doesn't belong in a cell." The mirror loads
        ward_dots (the client dot archive), NOT observations — a cell exists
        only because a dot landed in it, and its status is the best dot kind
        in it (monotone climb, user model 2026-10-11). Observations are
        retained server-side for reconciliation but never paint.

        `actor`/`consumed_hops` are observation-only concepts; a dot archive
        carries neither, so filtered queries that need them fall through to
        grid_replay() at the call site (the caller checks region/size first).
        """
        self.ensure_fresh()
        where = ["lat IS NOT NULL", "lon IS NOT NULL"]
        params: list = []
        if at_ms is not None:
            where.append("ts <= ?")
            params.append(at_ms)
        # LADDER HONOR (t_76f01cfe): do NOT add `ts >= since` here. That
        # pre-filter summarized a cell from only the window's dots, so a
        # newer low-rung dot regressed a cell already climbed to green.
        # `since` selects CHANGED cells after aggregation (below); the
        # status always aggregates ALL dots (ts <= at), monotone best-rung.
        if actor is not None or consumed_hops is not None:
            # Dot archive has no actor/hops columns — this path is not
            # dot-sourcable; signal the caller to use grid_replay().
            return []

        query = f"""
            WITH dot AS (
                SELECT cell_x, cell_y, ts, kind, count,
                       rung
                FROM dots
                WHERE {' AND '.join(where)}
                  AND rung >= 0   -- exclude registry markers (guid): they never paint
            )
            SELECT
                cell_x,
                cell_y,
                300.0 AS cell_size,
                MAX(rung) AS rank,
                SUM(count) AS sample_count,
                MIN(ts) AS first_ts,
                MAX(ts) AS last_ts,
                MAX(CASE WHEN kind = '#17a2b8' THEN 1 ELSE 0 END) AS acked,
                MAX(CASE WHEN kind = '#b388ff' THEN 1 ELSE 0 END) AS heard
            FROM dot
            GROUP BY cell_x, cell_y
        """
        with self._lock:
            cur = self._mem.execute(query, params)
            rows = [dict(r) for r in cur.fetchall()]
            if since_ms is not None:
                # Changed-since: a cell is reported when any of its dots is
                # new (ts >= since) or was graded in place (graded_ts >=
                # since) — grading bumps graded_ts, not ts, so without the
                # graded_ts leg promotions never re-enter the delta. The
                # row itself carries the full-history (ladder) status.
                cw = ["lat IS NOT NULL", "lon IS NOT NULL",
                      "(ts >= ? OR graded_ts >= ?)"]
                cparams = [since_ms, since_ms]
                if at_ms is not None:
                    cw.append("ts <= ?")
                    cparams.append(at_ms)
                changed = {(r["cell_x"], r["cell_y"]) for r in self._mem.execute(
                    "SELECT DISTINCT cell_x, cell_y FROM dots WHERE "
                    + " AND ".join(cw), cparams).fetchall()}
                rows = [r for r in rows
                        if (r["cell_x"], r["cell_y"]) in changed]
        # HANG FIX 2: remember the GLOBAL cell count (unfiltered queries only —
        # filtered ones vary per caller) so /api/health can report it for free.
        if (at_ms is None and since_ms is None and actor is None
                and consumed_hops is None):
            self._last_cell_count = len(rows)
        # Map ladder rank back to the COV_* status enum the clients expect,
        # then add the derived render fields grid_replay also emits (the client
        # reads sw_lat/sw_lon/opacity/quality/last_proven_ts).
        now_ms = int(time.time() * 1000)
        rows = [r for r in rows if r["rank"] >= 0]  # skip non-paint cells (guid-only)
        for r in rows:
            r["status"] = _STATUS_BY_RANK[r.pop("rank")]
            r["acked"] = bool(r["acked"])
            r["heard"] = bool(r["heard"])
            # RF measure is an observation fact, not a dot fact — the dot
            # archive carries no rssi/snr, so cells never claim one (Gregory's
            # rule 2026-12-07: nothing that isn't a dot belongs in a cell).
            r["max_rssi"] = None
            r["max_snr"] = None
            # SW corner (inverse of the cell keying) — client renders from this.
            r["sw_lat"] = r["cell_y"] * 300.0 / M_LAT
            r["sw_lon"] = r["cell_x"] * 300.0 / M_LON
            # Time-opacity (user 2026-10-11): full for the dwell period, then
            # linear decay to the floor. ADMIN-CONFIGURABLE (2026-12-08): the
            # four numbers read server_config (OpacityConfig); the DB layer
            # caches the read, and a config change invalidates this cache via
            # the write-through path, so the served cells follow the admin's
            # setting without a restart.
            last = r.get("last_ts")
            if not last:
                r["opacity"] = self._opacity_cfg().floor()
            else:
                r["opacity"] = self._opacity_cfg().opacity(last, now_ms)
            # Freshness for the smart-ping gate: proven rungs only (the
            # observer rungs are confirmations too — a recon hearing proved the
            # cell, so they count as proven like RX/BIDIR).
            r["last_proven_ts"] = (r["last_ts"]
                                   if r["status"] in (COV_RX, COV_BIDIR,
                                                      COV_OBS_TEAL, COV_OBS_YELLOW)
                                   else None)
            # Effective quality 0..3 (simplified _cell_quality: status base +
            # sample boost; no retention penalty — the hot window is recent).
            base = {COV_BIDIR: 3, COV_OBS_TEAL: 2, COV_OBS_YELLOW: 2,
                    COV_RX: 2, COV_DISC: 2, COV_DROP: 0}.get(r["status"], 1)
            n = r.get("sample_count") or 0
            if n >= 5:
                base += 1
            elif n >= 2 and r["status"] == COV_RX:
                base += 1
            r["quality"] = max(0, min(3, base))
            # Co-travel / recon promotion fields: the SQL path does not run the
            # recon/co-travel machinery (grid_replay does). Emit the empty
            # defaults so the client's promotion paths no-op safely.
            r["co_travel"] = False
            r["co_travel_dots"] = 0
            r["co_travel_pkts"] = []
            r["obs_teal_pkts"] = []
            r["obs_yellow_pkts"] = []
            r["obs_promotions"] = []
            # Playback echo: grid_replay stamps every cell with the ?at= ts it
            # was asked for, so history scrubbers can tell which moment they're
            # viewing. Mirror that here.
            if at_ms is not None:
                r["at"] = at_ms
        # Standard-position paint (t_5186af76): only when the admin toggle
        # is ON. Merged UNDER the dot rows — a cell with dots keeps its
        # dot-derived status; only dot-less cells get COV_STD. Runs after
        # the dot loop so precedence is structural, not a comparison.
        if self._std_paint_enabled():
            rows.extend(self._stdpos_cells(
                at_ms, since_ms, {(r["cell_x"], r["cell_y"]) for r in rows}))
        if (at_ms is None and since_ms is None and actor is None
                and consumed_hops is None):
            self._last_cell_count = len(rows)
        return rows

    def stats(self) -> dict:
        with self._lock:
            return {
                "dots": self.last_count,
                "days": self.days,
                "age_seconds": (round(time.time() - self.last_refresh, 2)
                                if self.last_refresh else None),
            }


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default="wardriving.db")
    ap.add_argument("--days", type=int, default=7)
    args = ap.parse_args()

    cache = HotCache(args.db, days=args.days)
    cache.refresh()
    print(f"Stats: {cache.stats()}")

    cells = cache.query_cells()
    print(f"\nCells: {len(cells)}")
    for c in cells[:5]:
        print(f"  ({c['cell_x']},{c['cell_y']}): status={c['status']}, "
              f"n={c['sample_count']}")

    import time as _t
    t0 = _t.time()
    for _ in range(100):
        cache.query_cells()
    el = _t.time() - t0
    print(f"\nBenchmark: 100 queries in {el:.2f}s "
          f"(avg {el/100*1000:.2f}ms)")