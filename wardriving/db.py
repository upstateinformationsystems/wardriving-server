# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""SQLite schema and database helpers.

Data model (see DESIGN.md §8):
- observations: a single "heard a position" event, from the server node (RF
  ingest) or from an app's internet report.
- nodes: mesh node identity/position lite cache.
- rides: a wardriving session (time-bucketed group of related observations).
- grid_cells: 300m aggregation of observations into coverage status.
"""
from __future__ import annotations

import hmac
import math
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager, suppress

# Coverage status vocabulary (DESIGN.md §8)
COV_RX = 5
COV_BIDIR = 1
COV_TX = 2
COV_DEAD = 3
COV_DROP = 0
COV_DISC = 6
COV_TRACE = 7
# Client-observer tiers (BENCH-TEST ONLY; see wardriving/observer.py).
# Kept OUT of the core ladder so removal is trivial.
COV_OBS_TEAL = 8     # one MOVING observer confirmed (teal)
COV_OBS_YELLOW = 9   # >=2 INDEPENDENT moving observers confirmed (yellow)
COV_CO_TRAVEL = 10   # RETIRED 2026-11-28 (Gregory): co-travel is DOT evidence
                     # only — never a cell rung. Kept as a tombstone so old grid
                     # caches decode without a magic number; nothing emits it.
COV_STD = 11         # STANDARD-POSITION paint (t_5186af76): a cell painted
                     # ONLY by standard_positions rows (paint_ok=1, toggle ON).
                     # Faint underlay: dot-derived statuses always win over it
                     # (see hot_cache.query_cells). No dot is ever created.

# Sentinel: "clear this column to NULL" (distinct from absent/None).
CLEAR = object()

SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
    id           INTEGER PRIMARY KEY,
    node_num     INTEGER NOT NULL UNIQUE,   -- Meshtastic nodenum (4 bytes)
    long_name    TEXT,
    short_name   TEXT,
    last_lat     REAL,
    last_lon     REAL,
    last_alt     REAL,
    last_seen    INTEGER
);

CREATE TABLE IF NOT EXISTS observations (
    id            INTEGER PRIMARY KEY,
    ts            INTEGER NOT NULL,          -- unix ms
    src           TEXT NOT NULL,             -- 'rf' (server node) | 'app'
    app_id        TEXT,                      -- reporting app/client id
    actor_node    INTEGER,                   -- nodenum of who we're observing (sender)
    listener_node INTEGER,                   -- nodenum of who heard it (may be server)
    lat           REAL,
    lon            REAL,
    alt           REAL,
    rssi          REAL,
    snr           REAL,
    hops           INTEGER,                   -- hops seen (1 = direct)
    relay_node     INTEGER,                   -- node that relayed the ping INTO the recon's radio
    portnum       TEXT,
    ride_id        INTEGER,                   -- optional affiliated ride
    pkt_id         INTEGER,                   -- mesh packet id (observer dedupe)
    observer_role  TEXT,                      -- 'wardriver' | 'observer' | 'server'
    obs_lat        REAL,                      -- OBSERVER's own location at hear time
    obs_lon        REAL,                      --   (observed-from; observer mode)
    manual_position INTEGER,                  -- 1 = user-entered/manual (non-GPS) location
    precision_bits  INTEGER,                  -- reported GPS precision reduction (if any)
    antenna         TEXT,                      -- 'internal' | 'external' | NULL(unknown)
    heard_from      INTEGER                   -- client heard RF traffic FROM this foreign node
);
CREATE INDEX IF NOT EXISTS idx_obs_ts      ON observations(ts);
CREATE INDEX IF NOT EXISTS idx_obs_actor   ON observations(actor_node);
CREATE INDEX IF NOT EXISTS idx_obs_cell    ON observations(lat, lon);
-- Re-delivery guard lookup: is this exact RF event (sender packet id heard by
-- one ear) already stored? Without this index every ingest hit a full scan.
CREATE INDEX IF NOT EXISTS idx_obs_pkt_listener ON observations(pkt_id, listener_node);
-- Co-travel position lookups (coverage.party_positions, run thousands of times
-- per /api/grid replay): the covering index lets SQLite walk actor_node order
-- by ts DESC straight into the LIMIT without touching the table or sorting a
-- temp B-tree. Measured 2026-11-13: hot-node call 3.08 ms -> 0.11 ms; grid
-- rebuild 10.4 s -> 2.8 s. The observer-side twin covers the role='observer'
-- variant (obs_* columns).
CREATE INDEX IF NOT EXISTS idx_obs_actor_pos ON observations(actor_node, ts DESC, lat, lon);
CREATE INDEX IF NOT EXISTS idx_obs_listener_pos ON observations(listener_node, ts DESC, obs_lat, obs_lon);

CREATE TABLE IF NOT EXISTS rides (
    id          INTEGER PRIMARY KEY,
    start_ts    INTEGER,
    end_ts      INTEGER,
    name        TEXT,
    owner       TEXT
);

-- client_dots (2026-10-04): rendered dot positions for observer mode.
-- kind = coverage tier (8 teal / 9 yellow); layer = 'observed' (sender pos)
-- | 'observed_from' (observer pos). Observer-only; no core path reads it.
CREATE TABLE IF NOT EXISTS client_dots (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    ts            INTEGER,
    cell          TEXT,
    lat           REAL,
    lon           REAL,
    kind          INTEGER,
    color         TEXT,
    layer         TEXT,
    observer_node INTEGER
);

CREATE TABLE IF NOT EXISTS regions (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    min_lat     REAL,            -- bounding box (nullable until derived)
    max_lat     REAL,
    min_lon     REAL,
    max_lon     REAL,
    created_ts  INTEGER
);

CREATE TABLE IF NOT EXISTS app_clients (
    id         INTEGER PRIMARY KEY,
    client_id  TEXT NOT NULL UNIQUE,
    secret     TEXT NOT NULL,
    name       TEXT
);

CREATE TABLE IF NOT EXISTS invites (
    id         INTEGER PRIMARY KEY,
    code       TEXT NOT NULL UNIQUE,     -- user-entered invite token
    note       TEXT,                     -- who/what it was issued for
    created_ts INTEGER,
    max_uses   INTEGER DEFAULT 1,        -- >=1; how many clients may redeem it
    used_count INTEGER DEFAULT 0,
    active     INTEGER DEFAULT 1
);

CREATE TABLE IF NOT EXISTS noise_readings (
    id         INTEGER PRIMARY KEY,
    ts         INTEGER NOT NULL,          -- unix ms
    dbm        REAL NOT NULL,             -- ambient noise floor estimate
    source     TEXT DEFAULT 'server',     -- 'server' radio stats | 'app' report
    node_num   INTEGER                    -- reporting radio (when known)
);
CREATE INDEX IF NOT EXISTS idx_noise_ts ON noise_readings(ts);

CREATE TABLE IF NOT EXISTS node_metrics (
    id            INTEGER PRIMARY KEY,
    node_num      INTEGER NOT NULL,     -- reporting node
    ts            INTEGER NOT NULL,     -- unix ms
    channel_util  REAL,                 -- DeviceMetrics.channel_utilization (%)
    air_util_tx   REAL,                 -- DeviceMetrics.air_util_tx (%)
    battery_level INTEGER,
    voltage       REAL,
    source        TEXT DEFAULT 'rf'     -- 'rf' (heard) | 'app' | 'self'
);
CREATE INDEX IF NOT EXISTS idx_nodemetrics_node ON node_metrics(node_num, ts);

-- Client dot archive (Gregory's rule 2026-12-07: "Cells represent summarized
-- dots. If it isn't a dot, it doesn't belong in a cell."). The served grid is
-- summarized from THIS table, so it is part of the base schema — every DB has
-- it from construction. DotArchive (wardriving/dots.py) owns the write path
-- (idempotent upsert + ack frontier); this DDL is the same shape, so its
-- CREATE TABLE IF NOT EXISTS is a no-op against this one.
CREATE TABLE IF NOT EXISTS ward_dots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id   TEXT NOT NULL,
    dot_id      TEXT NOT NULL,          -- client-stable key (pkt 'p<n>' or cell+kind)
    session_id  TEXT,                   -- client session id (opaque string ok)
    ts          INTEGER NOT NULL,       -- dot time (client clock; server also stores arrival)
    lat         REAL NOT NULL,
    lon         REAL NOT NULL,
    kind        TEXT NOT NULL,          -- pending/acked/heard/drop/... (client DotKind)
    tier        INTEGER,                -- optional coverage tier at paint time
    cell_x      INTEGER,
    cell_y      INTEGER,
    count       INTEGER DEFAULT 1,      -- >1 for coalesced cell+tier spool rows (D6)
    first_ts    INTEGER,
    last_ts     INTEGER,
    arrival_ts  INTEGER NOT NULL,
    -- THE JOIN KEY (Gregory's dot-grading model, 2026-12-07): the mesh packet
    -- id the client stamped on this dot (its ackId == the survey ping's packet
    -- id). Every hearing path — the server's RF ear AND a recon client on the
    -- Wardriving channel — carries the same pkt_id, so a retained observation
    -- can be matched to THIS dot exactly and grade it (green/teal/yellow).
    -- NULL for dots that never had a packet (e.g. guid-registration rows).
    pkt_id      INTEGER,
    -- GRADE WATERMARK (2026-12-07): unix-ms timestamp of the last time this
    -- dot's kind was raised by dot grading (green/teal/yellow). The dot-only
    -- model grades dots IN PLACE (an UPDATE, not an insert), so the hot cache's
    -- append-only incremental mirror (id > watermark) would never see a kind
    -- change. This column lets the incremental path re-fetch rows graded since
    -- its last pass. NULL = never graded.
    graded_ts   INTEGER,
    -- GUID JOIN KEY (guid-join grading, 2026-12-08): the v2 survey contract's
    -- per-dot guid. A v2 ping rides `2|<guid>` on air; the mesh assigns the
    -- packet id at transmit time and the client never learns it, so v2 dots
    -- can NOT carry pkt_id. The guid IS the join key between the ear's
    -- retained hearing (observations.survey_guid) and this dot — the exact
    -- reconciliation dot_cells.py's docstring always promised. NULL for
    -- non-v2 dots.
    survey_guid TEXT,
    UNIQUE(client_id, dot_id)
);
CREATE INDEX IF NOT EXISTS idx_ward_dots_client ON ward_dots(client_id, ts);
CREATE INDEX IF NOT EXISTS idx_ward_dots_session ON ward_dots(client_id, session_id);

-- Standard positions (t_30402981, 2026-12-29): Meshtastic POSITION_APP
-- standard positions re-accepted on their own terms — a dedicated record,
-- NOT an observations row and NOT a grid/dot paint. Written at ingest by
-- exactly two RF paths: the server's RF ear (src='ear') and a recon client
-- forwarding a packet it heard on RF over the internet link (src='recon').
-- Anything arriving over MQTT never reaches this table (ingest guard).
-- paint_ok is the precision-floor verdict AT INGEST (position_is_precise):
-- the floor gates painting (sibling card), never recording — imprecise
-- positions are stored with paint_ok=0. received_at is the SERVER clock;
-- ts is the packet/report time (future-clamped on the internet path).
CREATE TABLE IF NOT EXISTS standard_positions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    node_num       INTEGER NOT NULL,      -- mesh node that broadcast the position
    listener_node  INTEGER,               -- node that heard it (ear / recon), if known
    lat            REAL NOT NULL,
    lon            REAL NOT NULL,
    lat_i          INTEGER,               -- raw 1e7-scaled coords as heard
    lon_i          INTEGER,
    alt            REAL,
    precision_bits INTEGER,               -- reported GPS precision reduction, if any
    ts             INTEGER NOT NULL,      -- unix ms (packet / report time)
    received_at    INTEGER NOT NULL,      -- unix ms, SERVER clock at ingest
    src            TEXT NOT NULL CHECK (src IN ('ear', 'recon')),
    snr            REAL,                  -- NULL when the hearing carried none
    rssi           REAL,                  -- NULL when the hearing carried none
    pkt_id         INTEGER,
    paint_ok       INTEGER NOT NULL DEFAULT 0  -- precision-floor verdict at ingest
);
CREATE INDEX IF NOT EXISTS idx_stdpos_node ON standard_positions(node_num, ts DESC);
CREATE INDEX IF NOT EXISTS idx_stdpos_ts   ON standard_positions(ts);
CREATE INDEX IF NOT EXISTS idx_stdpos_src  ON standard_positions(src, ts DESC);

-- Admin-configurable server settings (Gregory 2026-12-08): cell opacity
-- window + floor, age-out window. Key/value so new knobs need no migration.
-- Absent keys fall back to the module defaults (coverage.py), so an old DB
-- behaves exactly as before until an admin sets a value.
CREATE TABLE IF NOT EXISTS server_config (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""
# NOTE: the survey_guid index is created in _migrate (after the ALTER TABLE ADD
# COLUMN), NOT here — a pre-existing ward_dots table (old DB) lacks the column,
# and CREATE INDEX on a missing column would fail at executescript time.


class DB:
    """Trivial thread-safe wrapper around sqlite3 with a write lock."""

    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            # Production hardening: WAL for concurrent readers/writers (ingest
            # thread + WS + REST), a busy timeout so quick lock contentions wait
            # instead of raising, and a boot-time integrity probe so a corrupt
            # DB fails loudly instead of corrupting rows silently.
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=10000")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()
            probe = self._conn.execute("PRAGMA quick_check").fetchone()[0]
            if probe.strip().lower() != "ok":
                raise RuntimeError(f"SQLite integrity check failed: {probe}")

    def close(self) -> None:
        """Close the connection; checkpoint the WAL so the .db is self-consistent."""
        with self._lock:
            with suppress(sqlite3.Error):
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._conn.close()

    def _migrate(self):
        """Idempotent additive migrations for pre-existing databases.

        `CREATE TABLE IF NOT EXISTS` will not add columns to an existing
        table, so we ALTER TABLE to add the new lifecycle columns when they
        are missing (SQLite 3.35+ supports ADD COLUMN IF NOT EXISTS, but we
        stay compatible by probing pragma_table_info instead).
        """
        # OPTION-B (2026-12-04): grid_cells is retired — the served grid is
        # derived from observations by the hot cache (wardriving/hot_cache.py).
        # Drop the table + its migration probes if an old DB still carries it,
        # so a pre-Option-B database upgrades cleanly.
        self._conn.execute("DROP TABLE IF EXISTS grid_cells")

        # observations.observer_role (post-2026-08-05)
        ocols = {r["name"] for r in self._conn.execute("PRAGMA table_info(observations)").fetchall()}
        # observations.survey_contract / survey_paired (internet-pairing gate,
        # Gregory 2026-12-01): the mesh survey wire version the row rode
        # ('0' = legacy coords-on-air, '2' = guid whose coords only ever come
        # from the internet-registered store), and the one-way pairing stamp:
        # NULL = pre-feature row (replay applies the space+time window rule),
        # 0 = observed-but-never-paired (record-only forever), 1 = paired by a
        # matching internet report (paints). Only ever 0 -> 1.
        if "survey_contract" not in ocols:
            self._conn.execute("ALTER TABLE observations ADD COLUMN survey_contract TEXT")
        if "survey_paired" not in ocols:
            self._conn.execute("ALTER TABLE observations ADD COLUMN survey_paired INTEGER")
        # One partial index for the repair's hot lookup (unpaired legacy-contract
        # mesh rows only); tiny by design, keeps the walk off the 30k-row table.
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_obs_unpaired ON observations(ts)"
            " WHERE src='rf' AND survey_paired=0 AND survey_contract='0'")

        if "observer_role" not in ocols:
            self._conn.execute("ALTER TABLE observations ADD COLUMN observer_role TEXT")
        # observations.client_acked / client_heard (post-2026-09-07): client-leg
        # confirmation flags (cyan = client saw ack; purple = client heard traffic).
        if "client_acked" not in ocols:
            self._conn.execute("ALTER TABLE observations ADD COLUMN client_acked INTEGER")
        if "client_heard" not in ocols:
            self._conn.execute("ALTER TABLE observations ADD COLUMN client_heard INTEGER")
        # observations.obs_lat / obs_lon (2026-10-04): client-observer mode — the
        # observer's OWN location when it heard a foreign node (observed-from).
        if "obs_lat" not in ocols:
            self._conn.execute("ALTER TABLE observations ADD COLUMN obs_lat REAL")
        if "obs_lon" not in ocols:
            self._conn.execute("ALTER TABLE observations ADD COLUMN obs_lon REAL")
        if "pkt_id" not in ocols:
            self._conn.execute("ALTER TABLE observations ADD COLUMN pkt_id INTEGER")
        # observations.manual_position / precision_bits (2026-10-14): manual (non-GPS)
        # client reports flagged for admin review; reported GPS precision reduction.
        if "manual_position" not in ocols:
            self._conn.execute("ALTER TABLE observations ADD COLUMN manual_position INTEGER")
        if "precision_bits" not in ocols:
            self._conn.execute("ALTER TABLE observations ADD COLUMN precision_bits INTEGER")
        # observations.antenna (2026-10-17): client antenna type ('internal'|'external'|NULL unknown).
        # Additive; existing rows stay NULL (unknown) — no backfill.
        if "antenna" not in ocols:
            self._conn.execute("ALTER TABLE observations ADD COLUMN antenna TEXT")
        # observations.heard_from (2026-10-24): the foreign node whose RF traffic a
        # client HEARD (purple/DISC event). Records WHO was heard so the server can
        # detect co-travel (a purple dot caused only by a traveling partner). This
        # is also the observation's actor identity for co-travel correlation.
        # observations.relay_node (2026-10-28): the node that relayed the
        # observed ping into the RECON node's radio (MeshPacket.relay_node, proto
        # field 19). A hop is proof of another observer -> TEAL, unless the
        # relaying node is itself a moving recon -> YELLOW (user model 2026-10-28).
        if "relay_node" not in ocols:
            self._conn.execute("ALTER TABLE observations ADD COLUMN relay_node INTEGER")
        if "heard_from" not in ocols:
            self._conn.execute("ALTER TABLE observations ADD COLUMN heard_from INTEGER")
        # observations.client_id (2026-11-06): AUTHENTICATED device attribution.
        # The server binds the client_id resolved from the X-API-Key onto each
        # report (see app.py /api/report), so iOS/Android/web data credits the
        # registered device — not just a self-declared app_id. Additive; existing
        # rows stay NULL (unknown) — no backfill, no history rewrite.
        if "client_id" not in ocols:
            self._conn.execute("ALTER TABLE observations ADD COLUMN client_id TEXT")
        # Brand rename: observer_role 'observer' -> 'recon' (2026-10-17). One-time
        # data migration, idempotent — a fresh DB has no 'observer' rows to touch.
        self._conn.execute(
            "UPDATE observations SET observer_role='recon' WHERE observer_role='observer'")

        # ward_dots.pkt_id + graded_ts (Gregory's dot-grading model,
        # 2026-12-07): pkt_id is the join key between a retained hearing
        # (server RF ear OR recon on the Wardriving channel) and the dot it
        # grades; graded_ts is the watermark that lets the hot cache's
        # append-only incremental mirror see IN-PLACE kind changes (grading is
        # an UPDATE, not an insert). Additive for pre-existing dot archives;
        # existing rows stay NULL (unknowable after the fact) — no backfill.
        dcols = {r["name"] for r in self._conn.execute("PRAGMA table_info(ward_dots)").fetchall()}
        if dcols:
            if "pkt_id" not in dcols:
                self._conn.execute("ALTER TABLE ward_dots ADD COLUMN pkt_id INTEGER")
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ward_dots_pkt ON ward_dots(pkt_id)")
            if "graded_ts" not in dcols:
                self._conn.execute("ALTER TABLE ward_dots ADD COLUMN graded_ts INTEGER")
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ward_dots_graded ON ward_dots(graded_ts)")
            # ward_dots.survey_guid (guid-join grading, 2026-12-08): the v2
            # per-dot guid — THE join key for v2 survey pings, which ride
            # `2|<guid>` on air and can never carry a pkt_id (the mesh assigns
            # the packet id at transmit; the client never learns it). Additive;
            # existing rows stay NULL.
            if "survey_guid" not in dcols:
                self._conn.execute("ALTER TABLE ward_dots ADD COLUMN survey_guid TEXT")
                self._conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_ward_dots_guid ON ward_dots(survey_guid)")
            # ward_dots.dot_id index (2026-12-16 perf review): grade_dot_by_guid
            # joins `survey_guid=? OR dot_id=?`. Without a standalone dot_id
            # index the OR defeats idx_ward_dots_guid and forces a full-table
            # SCAN per heard v2 ping (measured 44 ms med @ 20k dots — O(total
            # history) on the ingest path, growing with the unbounded archive,
            # SEC-22). With it, SQLite plans MULTI-INDEX OR (both sides SEARCH,
            # 0.03 ms med, identical result set). Additive; no semantics change.
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_ward_dots_dot_id ON ward_dots(dot_id)")
        # observations.survey_guid (guid-join grading, 2026-12-08): the guid a
        # v2 RF hearing carried, persisted so a dot arriving later (or already
        # stored) can be graded against the retained hearing — the held-hearing
        # reconciliation dot_cells.py's docstring always described. Additive;
        # existing rows stay NULL.
        if "survey_guid" not in ocols:
            self._conn.execute("ALTER TABLE observations ADD COLUMN survey_guid TEXT")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_obs_guid ON observations(survey_guid)")
        # observations.anon_token (privacy, kanban t_861750f8,
        # Gregory 2026-12-24): the optional 4th field of the v0/v1 survey text
        # body (`0|lat|lon|<tok>`) — a session-generated anonymous token that
        # lets the server correlate one client session's pings WITHOUT treating
        # the on-air node identity as the correlation key. Nullable; 3-field
        # bodies and every pre-feature row stay NULL (zero read impact).
        if "anon_token" not in ocols:
            self._conn.execute("ALTER TABLE observations ADD COLUMN anon_token TEXT")

        # regions.boundary_json (F7)
        rcols = {r["name"] for r in self._conn.execute("PRAGMA table_info(regions)").fetchall()}
        if "boundary_json" not in rcols:
            self._conn.execute("ALTER TABLE regions ADD COLUMN boundary_json TEXT")
        # regions.code / radius_km (IATA region identity + boundary radius)
        rcols = {r["name"] for r in self._conn.execute("PRAGMA table_info(regions)").fetchall()}
        if "code" not in rcols:
            self._conn.execute("ALTER TABLE regions ADD COLUMN code TEXT")
        if "radius_km" not in rcols:
            self._conn.execute("ALTER TABLE regions ADD COLUMN radius_km REAL")

    # ── node device metrics (smart ping / tapback throttle) ───────────
    def add_node_metrics(self, node_num: int, metrics: dict,
                         ts: int | None = None, source: str = "rf") -> None:
        """Store one DeviceMetrics sample for a node (chUtil / airUtilTx / battery)."""
        if not metrics:
            return
        with self.conn() as c:
            c.execute(
                "INSERT INTO node_metrics (node_num, ts, channel_util, air_util_tx,"
                " battery_level, voltage, source) VALUES (?,?,?,?,?,?,?)",
                (int(node_num), ts or int(time.time() * 1000),
                 metrics.get("channel_util"), metrics.get("air_util_tx"),
                 metrics.get("battery_level"), metrics.get("voltage"), source),
            )

    def latest_node_metrics(self, node_num: int) -> dict | None:
        """Most recent metrics row for a node, or None when never seen."""
        with self.conn() as c:
            row = c.execute(
                "SELECT node_num, ts, channel_util, air_util_tx, battery_level, voltage"
                " FROM node_metrics WHERE node_num=? ORDER BY ts DESC LIMIT 1",
                (int(node_num),),
            ).fetchone()
        return dict(row) if row else None

    def latest_metrics_all(self) -> dict:
        """Latest metrics row per node, as {node_num: {...}} in one query."""
        with self.conn() as c:
            rows = c.execute(
                "SELECT m.node_num, m.ts, m.channel_util, m.air_util_tx,"
                " m.battery_level, m.voltage"
                " FROM node_metrics m"
                " JOIN (SELECT node_num, MAX(ts) AS mt FROM node_metrics GROUP BY node_num) x"
                "   ON m.node_num=x.node_num AND m.ts=x.mt",
            ).fetchall()
        return {int(r["node_num"]): dict(r) for r in rows}

    def latest_pos_ts_all(self) -> dict:
        """Latest POSITION-observation timestamp per actor node (t_f5a36802).

        The nodes.online flag used to derive from nodes.last_seen, which the
        firmware upserts from `last_heard` — ANY packet (telemetry, neighbor
        info, admin messages). A node whose GPS feed stopped but whose radio is
        still heard stayed "online" with a green badge over a dead position feed
        (the d63a repro, 2026-11-06). This returns {node_num: last_pos_ts_ms}
        from the observations table (the real position record), using the
        covering index idx_obs_actor_pos (actor_node, ts DESC) so it is a
        single index walk. Only POSITION-bearing rows count (lat AND lon NOT
        NULL) — a heartbeat with no coords is not a position fix.
        """
        with self.conn() as c:
            rows = c.execute(
                "SELECT actor_node, MAX(ts) AS pos_ts FROM observations"
                " WHERE actor_node IS NOT NULL AND lat IS NOT NULL AND lon IS NOT NULL"
                " GROUP BY actor_node",
            ).fetchall()
        return {int(r["actor_node"]): int(r["pos_ts"]) for r in rows}

    # ── standard positions (t_30402981) ──────────────────────────────
    def add_standard_position(self, node_num, lat, lon, *, src, ts=None,
                              received_at=None, lat_i=None, lon_i=None,
                              precision_bits=None, snr=None, rssi=None,
                              alt=None, pkt_id=None, listener_node=None,
                              paint_ok=False) -> int | None:
        """Record one RF standard position (POSITION_APP) in its own table.

        Provenance is fixed at ingest: ``src`` must be ``'ear'`` (server RF
        ear) or ``'recon'`` (recon client forwarding an RF hearing) — any
        other value (including MQTT-derived paths, which never call this)
        is rejected and returns None. ``paint_ok`` is the caller's
        precision-floor verdict at ingest; imprecise positions are recorded
        with paint_ok=0, never dropped. Returns the new row id, or None when
        the row is rejected (bad src / non-finite or out-of-range coords).
        Commits via ``self.conn()`` — record-before-paint: this writes only
        the standard_positions table; no grid/dot state is touched here.
        """
        if src not in ("ear", "recon"):
            return None
        try:
            node_num = int(node_num)
            lat_f, lon_f = float(lat), float(lon)
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(lat_f) and math.isfinite(lon_f)
                and -90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
            return None
        now = int(time.time() * 1000)
        def _num(v):
            try:
                return float(v) if v is not None else None
            except (TypeError, ValueError):
                return None
        with self.conn() as c:
            cur = c.execute(
                "INSERT INTO standard_positions"
                " (node_num, listener_node, lat, lon, lat_i, lon_i, alt,"
                "  precision_bits, ts, received_at, src, snr, rssi, pkt_id,"
                "  paint_ok) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (node_num,
                 int(listener_node) if listener_node is not None else None,
                 lat_f, lon_f,
                 int(lat_i) if lat_i is not None else None,
                 int(lon_i) if lon_i is not None else None,
                 _num(alt),
                 int(precision_bits) if precision_bits is not None else None,
                 int(ts) if ts is not None else now,
                 int(received_at) if received_at is not None else now,
                 src, _num(snr), _num(rssi),
                 int(pkt_id) if pkt_id is not None else None,
                 1 if paint_ok else 0),
            )
            return cur.lastrowid

    def standard_positions(self, src=None, limit=1000):
        """Recent standard_positions rows, newest first (read helper)."""
        q = "SELECT * FROM standard_positions"
        params = []
        if src is not None:
            q += " WHERE src=?"; params.append(src)
        q += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        with self.conn() as c:
            return c.execute(q, params).fetchall()

    # ── noise floor (F2) ──────────────────────────────────────────────
    def add_noise(self, dbm: float, ts: int | None = None, source: str = "server",
                  node_num: int | None = None) -> None:
        """Store one ambient noise-floor reading (dBm)."""
        with self.conn() as c:
            c.execute(
                "INSERT INTO noise_readings (ts, dbm, source, node_num) VALUES (?,?,?,?)",
                (ts or int(time.time() * 1000), float(dbm), source, node_num),
            )

    def noise_series(self, from_ms: int | None = None, to_ms: int | None = None,
                     limit: int = 2000) -> list[sqlite3.Row]:
        """Noise readings ascending; bounded window when given."""
        q = "SELECT ts, dbm, source FROM noise_readings"
        conds, params = [], []
        if from_ms is not None:
            conds.append("ts >= ?"); params.append(from_ms)
        if to_ms is not None:
            conds.append("ts <= ?"); params.append(to_ms)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        q += " ORDER BY ts ASC LIMIT ?"
        params.append(limit)
        with self.conn() as c:
            return c.execute(q, params).fetchall()

    def noise_summary(self) -> dict:
        """10th-percentile baseline + latest reading (calibration style).

        Excludes the Meshtastic no-signal sentinel -128.0 (int8 rxRssi min), which
        otherwise drags the baseline to a phantom -128 dBm floor. The percentile
        is computed over a recent window (last 48h) so a floor that moves stays
        current instead of being pinned by months of history.
        """
        cutoff = int(time.time() * 1000) - 48 * 3600 * 1000
        with self.conn() as c:
            rows = c.execute(
                "SELECT dbm FROM noise_readings WHERE dbm > -128 AND ts >= ?"
                " ORDER BY dbm ASC LIMIT ? OFFSET (SELECT COUNT(*)/10 FROM noise_readings"
                " WHERE dbm > -128 AND ts >= ?)",
                (cutoff, 5000, cutoff),
            ).fetchall()
            latest = c.execute(
                "SELECT ts, dbm FROM noise_readings WHERE dbm > -128 ORDER BY ts DESC LIMIT 1"
            ).fetchone()
        baseline = rows[0]["dbm"] if rows else None
        return {
            "baseline_dbm": baseline,
            "latest_dbm": latest["dbm"] if latest else None,
            "latest_ts": latest["ts"] if latest else None,
            "count": c.execute("SELECT COUNT(*) n FROM noise_readings WHERE dbm > -128").fetchone()["n"],
        }

    def latest_noise_dbm(self) -> float | None:
        """Last stored floor EXCLUDING the -128 no-signal sentinel, for seeding.

        Returns None when the table is empty or holds only sentinels — the
        sampler then waits for the first live packet, which is correct.
        """
        with self.conn() as c:
            row = c.execute(
                "SELECT dbm FROM noise_readings WHERE dbm > -128 ORDER BY ts DESC LIMIT 1"
            ).fetchone()
        return row["dbm"] if row else None

    @contextmanager
    def conn(self):
        with self._lock:
            yield self._conn
            self._conn.commit()

    def generation(self) -> int:
        """Monotonic marker for "has any data changed?" (P4: cross-process).

        Combines two independent signals so it bumps when *any* process
        commits, and is stable in between (so read-only gunicorn workers of
        the web tier invalidate their local response cache correctly):

        - ``total_changes`` bumps when THIS connection writes.
        - ``PRAGMA data_version`` bumps when ANY connection commits a new
          WAL snapshot this connection can now see — without it a read-only
          web worker would serve byte-stale grids forever.

        Both reads are O(1). Used by ``jsoncache`` to invalidate the heavy
        JSON endpoints on a write instead of on a timer.
        """
        with self._lock:
            g = self._conn.total_changes + self._conn.execute(
                "PRAGMA data_version").fetchone()[0]
            prev = getattr(self, "_gen_max", None)
            if prev is None or g > prev:
                self._gen_max = g
            return self._gen_max

    def upsert_node(self, node: dict) -> None:
        """Insert or update a mesh node from a NodeInfo-derived dict.

        Preserves last_seen monotonicity (never rewinds it) so online/offline
        is based on the latest time we *actually* heard the node.
        """
        with self.conn() as c:
            c.execute(
                """INSERT INTO nodes (node_num, long_name, short_name, last_lat, last_lon,
                       last_alt, last_seen)
                   VALUES (:node_num, :long_name, :short_name, :last_lat, :last_lon,
                           :last_alt, :last_seen)
                   ON CONFLICT(node_num) DO UPDATE SET
                       long_name=COALESCE(excluded.long_name, nodes.long_name),
                       short_name=COALESCE(excluded.short_name, nodes.short_name),
                       last_lat=COALESCE(excluded.last_lat, nodes.last_lat),
                       last_lon=COALESCE(excluded.last_lon, nodes.last_lon),
                       last_alt=COALESCE(excluded.last_alt, nodes.last_alt),
                       last_seen=MAX(nodes.last_seen, excluded.last_seen)""",
                node,
            )

    def nodes(self, limit: int = 300) -> list[sqlite3.Row]:
        with self.conn() as c:
            return c.execute(
                "SELECT * FROM nodes ORDER BY last_seen DESC LIMIT ?", (limit,)
            ).fetchall()

    # ── app clients (per-device API keys) ─────────────────────────────
    def register_client(self, name: str = "wardriver", client_id: str | None = None, secret: str | None = None) -> dict:
        cid = client_id or secrets.token_hex(4)
        sec = secret or secrets.token_hex(16)
        with self.conn() as c:
            c.execute(
                "INSERT OR IGNORE INTO app_clients (client_id, secret, name) VALUES (?,?,?)",
                (cid, sec, name),
            )
            row = c.execute("SELECT client_id, secret, name FROM app_clients WHERE client_id=?", (cid,)).fetchone()
        return dict(row)

    def client_by_secret(self, secret: str) -> sqlite3.Row | None:
        """Return the client row whose SECRET matches (constant-time compare)."""
        with self.conn() as c:
            rows = c.execute("SELECT client_id, secret, name FROM app_clients").fetchall()
        for r in rows:
            if hmac.compare_digest(r["secret"], secret):
                return r
        return None

    def list_clients(self) -> list[sqlite3.Row]:
        with self.conn() as c:
            # never leak the secret itself in listings
            return c.execute("SELECT id, client_id, name FROM app_clients").fetchall()

    # ── invite codes (self-serve registration gate) ─────────────────────
    def create_invite(self, note: str = "", max_uses: int = 1, code: str = "") -> dict | None:
        code = code or secrets.token_hex(4)
        now = int(time.time() * 1000)
        with self.conn() as c:
            c.execute(
                "INSERT OR IGNORE INTO invites (code, note, created_ts, max_uses, used_count, active) "
                "VALUES (?,?,?,?,0,1)",
                (code, note, now, max(1, int(max_uses))),
            )
            row = c.execute("SELECT code, note, max_uses, used_count, active FROM invites WHERE code=?", (code,)).fetchone()
        return dict(row) if row else None

    def list_invites(self) -> list[sqlite3.Row]:
        with self.conn() as c:
            return c.execute("SELECT id, code, note, created_ts, max_uses, used_count, active FROM invites ORDER BY created_ts DESC").fetchall()

    def redeem_invite(self, code: str) -> bool:
        """Atomically consume one use of an active invite. True if it may proceed."""
        code = (code or "").strip()
        if not code:
            return False
        with self._lock:
            with self.conn() as c:
                row = c.execute("SELECT id, used_count, max_uses, active FROM invites WHERE code=?", (code,)).fetchone()
                if not row or not row["active"]:
                    return False
                if row["used_count"] >= row["max_uses"]:
                    return False
                c.execute("UPDATE invites SET used_count = used_count + 1 WHERE id=?", (row["id"],))
            return True

    def revoke_invite(self, code: str) -> bool:
        with self.conn() as c:
            cur = c.execute("UPDATE invites SET active=0 WHERE code=?", (code,))
            return cur.rowcount > 0

    def revoke_client(self, client_id: str) -> bool:
        with self.conn() as c:
            cur = c.execute("DELETE FROM app_clients WHERE client_id=?", (client_id,))
            return cur.rowcount > 0

    # ── grid maintenance ──────────────────────────────────────────────
    def clear_grid(self) -> int:
        """No-op: grid_cells is retired (Option B, 2026-12-04).

        The served grid is derived from observations by the hot cache; there
        is no materialized table to clear. Kept as a no-op so the admin
        endpoint's contract (returns a count) is unchanged. Admin resets that
        need to empty the map clear observations (clear_observations).
        """
        return 0

    def clear_observations(self) -> int:
        """Delete ALL raw observations. Returns the count removed.

        Admin-only operation (invoked via the admin reset endpoint). The
        first-mapped leaderboard is COMPUTED from observations (see
        community.compute_leaderboard), so wiping them is the only way to
        reset the leaderboard; stats/topology/ride buckets derive from the
        same rows and reset with them.
        """
        with self.conn() as c:
            cur = c.execute("DELETE FROM observations")
        return cur.rowcount

    def clear_dots(self) -> int:
        """Delete ALL client dots (ward_dots). Returns the count removed.

        DOT-ONLY (Gregory 2026-12-07): the served grid is summarized from
        ward_dots, so an admin reset that empties the map MUST clear the dot
        archive — observations alone no longer drive the grid. Admin-only
        (invoked via the admin reset endpoint).
        """
        with self.conn() as c:
            cur = c.execute("DELETE FROM ward_dots")
        return cur.rowcount

    # ── server config (admin-configurable settings) ──────────────────
    # Key/value store for admin-tunable knobs (Gregory 2026-12-08): cell
    # opacity window + floor, age-out window. Cached in-process with a short
    # TTL so the hot serve path never hits SQLite per cell; set_config
    # invalidates immediately so the writing process sees its own change at
    # once. Absent keys fall back to the module defaults in coverage.py.
    _CONFIG_CACHE_TTL_S = 5.0

    def get_config(self, key: str, default=None):
        """Read one server_config value (cached; falls back to ``default``)."""
        now = time.monotonic()
        cache = getattr(self, "_config_cache", None)
        if cache is None or now - cache[0] > self._CONFIG_CACHE_TTL_S:
            with self.conn() as c:
                rows = c.execute("SELECT key, value FROM server_config").fetchall()
            self._config_cache = (now, {r["key"]: r["value"] for r in rows})
        raw = (self._config_cache[1] or {}).get(key)
        if raw is None:
            return default
        try:
            return float(raw) if ("." in raw or "e" in raw.lower()) else int(raw)
        except (TypeError, ValueError):
            return default

    def set_config(self, key: str, value) -> None:
        """Write one server_config value; invalidates the read cache."""
        with self.conn() as c:
            c.execute(
                "INSERT INTO server_config (key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(key), str(value)))
        self._config_cache = None

    def all_config(self) -> dict:
        """All server_config values as {key: raw-string}."""
        with self.conn() as c:
            rows = c.execute("SELECT key, value FROM server_config").fetchall()
        return {r["key"]: r["value"] for r in rows}

    # ── regions ───────────────────────────────────────────────────────
    def create_region(self, name: str, bbox: dict | None = None) -> dict:
        """Create a region (returns existing row if name collides)."""
        now = int(time.time() * 1000)
        with self.conn() as c:
            c.execute(
                "INSERT OR IGNORE INTO regions (name, min_lat, max_lat, min_lon, max_lon, created_ts) "
                "VALUES (?,?,?,?,?,?)",
                (name, (bbox or {}).get("min_lat"), (bbox or {}).get("max_lat"),
                 (bbox or {}).get("min_lon"), (bbox or {}).get("max_lon"), now),
            )
            row = c.execute("SELECT * FROM regions WHERE name=?", (name,)).fetchone()
        return dict(row)

    def list_regions(self) -> list[sqlite3.Row]:
        with self.conn() as c:
            return c.execute("SELECT * FROM regions ORDER BY id").fetchall()

    def get_region(self, region_id: int) -> sqlite3.Row | None:
        with self.conn() as c:
            return c.execute("SELECT * FROM regions WHERE id=?", (region_id,)).fetchone()

    def region_bbox(self, region_id: int) -> tuple[float, float, float, float] | None:
        """(lo_lat, hi_lat, lo_lon, hi_lon) for a region, or None if unset/absent."""
        row = self.get_region(region_id)
        if row is None or row["min_lat"] is None:
            return None
        return (row["min_lat"], row["max_lat"], row["min_lon"], row["max_lon"])

    def default_region(self) -> int:
        """Get-or-create the single auto-derived region ('Auto')."""
        with self.conn() as c:
            row = c.execute("SELECT id FROM regions WHERE name='Auto'").fetchone()
        if row:
            return row["id"]
        return self.create_region("Auto")["id"]

    def expand_region_bbox(self, region_id: int, lat: float, lon: float) -> None:
        """Grow the region's bbox to include a point (auto-derive)."""
        # SECURITY 2026-12-15 (SEC-26): chokepoint guard. One non-finite or
        # out-of-range point poisons the bbox for EVERY region-scoped reader
        # (MIN/MAX absorb Infinity; the served /api/regions then returns
        # min_lat=inf and the admin map center breaks). The /api/dots
        # auto-derive loop was the unvalidated entry; callers validate now,
        # and this makes the invariant local so no future caller can regress
        # it. Valid points are unaffected.
        if not (isinstance(lat, (int, float)) and isinstance(lon, (int, float))
                and not isinstance(lat, bool) and not isinstance(lon, bool)
                and math.isfinite(lat) and math.isfinite(lon)
                and -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return
        with self.conn() as c:
            c.execute(
                """UPDATE regions SET
                     min_lat = COALESCE(MIN(min_lat, ?), ?),
                     max_lat = COALESCE(MAX(max_lat, ?), ?),
                     min_lon = COALESCE(MIN(min_lon, ?), ?),
                     max_lon = COALESCE(MAX(max_lon, ?), ?)
                   WHERE id=?""",
                (lat, lat, lat, lat, lon, lon, lon, lon, region_id),
            )

    def set_boundary(self, region_id: int, geojson: dict | None) -> bool:
        """Store (or clear, with None) a region's GeoJSON boundary (F7)."""
        import json as _json
        with self.conn() as c:
            cur = c.execute(
                "UPDATE regions SET boundary_json=? WHERE id=?",
                (_json.dumps(geojson) if geojson is not None else None, region_id),
            )
            return cur.rowcount > 0

    def get_boundary(self, region_id: int) -> dict | None:
        with self.conn() as c:
            row = c.execute("SELECT boundary_json FROM regions WHERE id=? AND boundary_json IS NOT NULL", (region_id,)).fetchone()
        if not row:
            return None
        try:
            import json as _json
            return _json.loads(row["boundary_json"])
        except Exception:
            return None

    def set_region_identity(self, region_id: int, name=None, code=None,
                            radius_km=None, geojson=None) -> bool:
        """Update a region's identity + optional circle boundary.

        Each kwarg is written when given. Passing the CLEAR sentinel (defined
        below) sets that column to NULL; omitting a kwarg leaves it unchanged.
        Returns True if a row matched.
        """
        import json as _json
        writes = []
        for col, val in (("name", name), ("code", code),
                         ("radius_km", radius_km), ("boundary_json", geojson)):
            if val is CLEAR:
                writes.append((col, None))           # explicit clear
            elif val is not None:
                if col == "radius_km":
                    writes.append((col, float(val)))
                elif col == "boundary_json":
                    writes.append((col, _json.dumps(val)))
                else:
                    writes.append((col, val))
        if not writes:
            return False
        with self.conn() as c:
            if c.execute("SELECT id FROM regions WHERE id=?", (region_id,)).fetchone() is None:
                return False
            for col, val in writes:
                c.execute(f"UPDATE regions SET {col}=? WHERE id=?", (val, region_id))
        return True

    # ── named rides (persistent; dynamic buckets remain for ad-hoc) ───
    def create_ride(self, name: str, start_ts: int | None = None, owner: str | None = None) -> dict:
        now = int(time.time() * 1000)
        with self.conn() as c:
            c.execute(
                "INSERT OR IGNORE INTO rides (start_ts, end_ts, name, owner) VALUES (?,?,?,?)",
                (start_ts or now, None, name, owner),
            )
            row = c.execute("SELECT * FROM rides WHERE name=? AND owner IS ? ORDER BY id DESC LIMIT 1",
                            (name, owner)).fetchone()
        return dict(row)

    def end_ride(self, ride_id: int, end_ts: int | None = None) -> bool:
        with self.conn() as c:
            cur = c.execute("UPDATE rides SET end_ts=? WHERE id=? AND end_ts IS NULL",
                            (end_ts or int(time.time() * 1000), ride_id))
            return cur.rowcount > 0

    def rides_crud(self) -> list[sqlite3.Row]:
        with self.conn() as c:
            return c.execute("SELECT * FROM rides ORDER BY start_ts DESC").fetchall()

    def get_ride(self, ride_id: int) -> sqlite3.Row | None:
        with self.conn() as c:
            return c.execute("SELECT * FROM rides WHERE id=?", (ride_id,)).fetchone()
