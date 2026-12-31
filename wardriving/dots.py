# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-only
"""Client dot archive (2026-11-25 dot-sync design D1/D6).

Clients paint session dots (positions, ACKs, and — crucially — foreign
"Intercept" hears the RF ear never catches). Without client hears the server
cannot return purple cells, so EVERY dot must reach the server durably.

`ward_dots` is that archive: one row per client dot, idempotent by
(client_id, dot_id). Coalesced spool rows (a cell+tier aggregate, D6) arrive
with count>1 and a representative position; raw dots arrive with count=1.
Synced dots never duplicate; the client trims its local store only on the
per-dot ack frontier this table answers.

Additive only: api/report, api/grid, api/nodes, sessions untouched.
"""
from __future__ import annotations

import math
import re
import time

# GUID shape for the guid-join key (2026-12-08): the v2 survey contract's
# per-dot guid as it appears in a `guid:<guid>` dot_id. Hex (the client's
# hash-derived convention) or a MeshCore-style <node>!<channel> token —
# anything bounded and non-empty we accept, but bounded so a hostile dot_id
# can't drag the join index.
_GUID_COL_RE = re.compile(r"[0-9a-fA-F]{4,32}|[0-9a-fA-F]{1,8}![0-9a-fA-F]{1,4}")

DOTS_SCHEMA = """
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
    -- retained hearing (observations.survey_guid) and this dot. NULL for
    -- non-v2 dots.
    survey_guid TEXT,
    UNIQUE(client_id, dot_id)
);
CREATE INDEX IF NOT EXISTS idx_ward_dots_client ON ward_dots(client_id, ts);
CREATE INDEX IF NOT EXISTS idx_ward_dots_session ON ward_dots(client_id, session_id);
"""
# NOTE: the pkt_id / graded_ts columns + their indexes are added by db._migrate
# (not here) — a pre-existing ward_dots table (old DotArchive) lacks those
# columns, and CREATE INDEX on a missing column would fail at executescript
# time. _migrate runs ALTER TABLE ADD COLUMN then creates these indexes.


def _i64(v):
    """Coerce a client-supplied numeric to an int64-safe int, or None.

    Raises ValueError on junk / NaN / inf / out-of-int64 — the caller's
    per-dot except counts that dot as rejected instead of 500'ing (sqlite3
    raises OverflowError on bigints it cannot bind, which used to escape the
    (TypeError, ValueError) guard; SECURITY 2026-12-08, SEC-20).
    """
    if v is None or v == "":
        return None
    try:
        n = int(v)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("not an integer")
    if not (-(2**63) <= n <= 2**63 - 1):
        raise ValueError("out of int64 range")
    return n


# ── SECURITY 2026-12-15 (SEC-24): server-rung corroboration ─────────────
# kind is client-supplied on the wire, but the three hex rungs below are
# SERVER-RESOLVED: green/teal/yellow mean "the server's RF ear (or the
# recon ladder) heard this dot's packet" — a fact only the server can
# know. The dot-only model made ward_dots.kind the sole paint source, so
# a client-asserted kind regrew the SEC-1 guarantee through the new
# surface: probe-confirmed 2026-12-15 that kind:"#1e7e34" with zero RF
# evidence served a BIDIR ("server-confirmed") cell at /api/grid.
#
# The /api/dots route therefore corroborates each server-rung assert
# against retained src='rf' evidence BEFORE the archive write:
#   * pkt join — the dot's pkt_id (wire field, or the p<N>/p-<N> dot_id
#     convention, uint32-masked like grade_dot) matching a retained RF
#     hearing WITHIN _CORROBORATION_RADIUS_M of the dot's position. The
#     radius covers the worst honest case in the prod audit (2026-12-15:
#     16/16 ungraded server-rung dots corroborate; 15 within 14 m — the
#     same GPS fix; the 710 m outlier is a count=312 folded spool row
#     whose representative position is a cell aggregate, not the ping).
#     Position binding matters because /api/observations exposes pkt_id
#     publicly — without it, a harvested id would corroborate a forged
#     dot anywhere on the map.
#   * guid join — the dot's guid (wire field or guid:<g> dot_id) matching
#     a retained RF hearing's survey_guid (the heard-first v2 join; guid
#     entropy is the SEC-16 escalation, not this gate's concern).
# Uncorroborated server-rung asserts are demoted to CYAN (#17a2b8,
# "acked") — the highest rung a client may honestly claim for its own
# packet. Existing rows are never touched (sync is INSERT OR IGNORE;
# grading is an in-place UPDATE), server-side grading (grade_dot /
# grade_dot_by_guid / heard-first) is untouched and can still raise a
# demoted dot later, and honest re-syncs of confirmed dots carry the
# corroborated pkt_id — so this only governs what a sync may CREATE.
_SERVER_ONLY_KINDS = frozenset({"#1e7e34", "#0d9488", "#fadb14"})
_CLAMP_TO = "#17a2b8"  # cyan / acked — the client-honest ceiling
_CORROBORATION_RADIUS_M = 1500.0
_P_ID_RE = re.compile(r"p(-?\d+)")
_M_LAT = math.pi * 6371000.0 / 180.0  # metres per degree of latitude


def _meter_dist(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Equirectangular metres — ample for a 1.5 km corroboration radius."""
    mlon = _M_LAT * math.cos(math.radians((lat1 + lat2) / 2.0))
    return math.hypot((lat1 - lat2) * _M_LAT, (lon1 - lon2) * mlon)


def _pkt_candidates(d: dict) -> set:
    """uint32 packet ids a dot claims: the wire pkt_id field, or the
    p<N>/p-<N> dot_id convention (negative = two's-complement rendering,
    seen in the wild: p-866765181 == 3428202115). Mirrors _i64's
    permissiveness so a stringified pkt_id still corroborates."""
    out = set()
    p = d.get("pkt_id")
    if p is not None and not isinstance(p, bool):
        try:
            out.add(int(p) & 0xFFFFFFFF)
        except (TypeError, ValueError, OverflowError):
            pass
    m = _P_ID_RE.fullmatch(str(d.get("dot_id") or "").strip())
    if m:
        try:
            out.add(int(m.group(1)) & 0xFFFFFFFF)
        except (TypeError, ValueError, OverflowError):
            pass
    return out


def _dot_guid(d: dict):
    """The dot's guid-join key: wire field or guid:<g> dot_id, validated
    with the same column regex upsert uses."""
    g = d.get("guid")
    if isinstance(g, str) and g and _GUID_COL_RE.fullmatch(g):
        return g
    did = str(d.get("dot_id") or "")
    if did.startswith("guid:"):
        cand = did[5:].strip()
        if cand and _GUID_COL_RE.fullmatch(cand):
            return cand
    return None


def clamp_server_rungs(db, dots: list) -> int:
    """Demote uncorroborated server-rung kind asserts to cyan (SEC-24).

    Mutates the dot dicts in place; returns the number demoted. Called by
    the /api/dots route BEFORE upsert — the wire edge is the trust
    boundary; in-process callers (grading, migrations, dev tools) are
    trusted and are not clamped. Evidence queries are batched (one
    chunked IN per 500 candidate keys), not per dot.
    """
    claimed = [d for d in dots if isinstance(d, dict)
               and str(d.get("kind") or "").strip().lower()
               in _SERVER_ONLY_KINDS]
    if not claimed:
        return 0
    pkt_c: set = set()
    guid_c: set = set()
    per_dot = []
    for d in claimed:
        cands = _pkt_candidates(d)
        guid = _dot_guid(d)
        pkt_c |= cands
        if guid:
            guid_c.add(guid)
        per_dot.append((d, cands, guid))
    heard_pkt: dict = {}   # uint32 pkt -> [(lat, lon), ...]
    heard_guids: set = set()
    with db.conn() as c:
        plist = sorted(pkt_c)
        for i in range(0, len(plist), 500):
            chunk = plist[i:i + 500]
            q = ",".join("?" * len(chunk))
            for r in c.execute(
                    "SELECT pkt_id, lat, lon FROM observations"
                    " WHERE src='rf' AND pkt_id IN (%s)" % q, chunk):
                if r["lat"] is not None and r["lon"] is not None:
                    heard_pkt.setdefault(r["pkt_id"], []).append(
                        (r["lat"], r["lon"]))
        glist = sorted(guid_c)
        for i in range(0, len(glist), 500):
            chunk = glist[i:i + 500]
            q = ",".join("?" * len(chunk))
            for r in c.execute(
                    "SELECT survey_guid FROM observations"
                    " WHERE src='rf' AND survey_guid IN (%s)" % q, chunk):
                heard_guids.add(r["survey_guid"])
    demoted = 0
    for d, cands, guid in per_dot:
        ok = bool(guid) and guid in heard_guids
        if not ok and cands:
            lat, lon = d.get("lat"), d.get("lon")
            if isinstance(lat, (int, float)) and isinstance(lon, (int, float)) \
                    and not isinstance(lat, bool) and not isinstance(lon, bool) \
                    and math.isfinite(lat) and math.isfinite(lon):
                for pid in cands:
                    for (plat, plon) in heard_pkt.get(pid, ()):
                        if _meter_dist(lat, lon, plat, plon) \
                                <= _CORROBORATION_RADIUS_M:
                            ok = True
                            break
                    if ok:
                        break
        if not ok:
            d["kind"] = _CLAMP_TO
            demoted += 1
    return demoted


class DotArchive:
    def __init__(self, db):
        self.db = db
        with db.conn() as c:
            c.executescript(DOTS_SCHEMA)

    def upsert(self, client_id: str, dots: list[dict]) -> dict:
        """Store dots idempotently; returns per-dot acks.

        Each dot dict: dot_id (required), ts, lat, lon, kind (required),
        session, tier, cell_x, cell_y, count, first_ts, last_ts.
        Idempotent: an existing (client, dot_id) is NOT overwritten — its
        stored id/arrival is what acks, so client retries are free.
        """
        now = int(time.time() * 1000)
        acked, stored, rejected = [], 0, 0
        with self.db.conn() as c:
            for d in dots:
                # SECURITY 2026-12-15 (SEC-28): non-dict elements (dots:[5],
                # ["str"], [null], [[..]]) crashed the loop with AttributeError
                # -> 500 (unhandled — same family as SEC-19/20; the route
                # validates the LIST, not its ELEMENTS). Junk elements are
                # rejected, not fatal; honest clients only ever send dicts.
                if not isinstance(d, dict):
                    rejected += 1
                    continue
                # SECURITY 2026-12-08 (SEC-21): cap client-controlled strings —
                # 100 KB dot_id / dot_ids[] values were stored verbatim (DB
                # bloat). Honest dot ids run <= ~30 chars ("p1", cell+kind folds).
                dot_id = str(d.get("dot_id") or "").strip()[:128]
                kind = str(d.get("kind") or "").strip()
                lat = d.get("lat")
                lon = d.get("lon")
                if not dot_id or not kind or not isinstance(lat, (int, float)) \
                        or not isinstance(lon, (int, float)) or not (-90 <= lat <= 90) \
                        or not (-180 <= lon <= 180):
                    rejected += 1
                    continue
                # Folded rows (D6) carry dot_ids: every dot the client spooled
                # into this aggregate. Each id is stored as its own row sharing
                # the aggregate's facts (client never re-sends folded ids), and
                # ALL of them ack — the client trims the folded row only when
                # every id it carries is acked.
                extra = d.get("dot_ids")
                ids: list[str] = [dot_id]
                if isinstance(extra, list):
                    for x in extra[:1000]:
                        x = str(x or "").strip()[:128]  # SEC-21 cap (see above)
                        if x and x not in ids:
                            ids.append(x)
                try:
                    _guid = None
                    for j, iid in enumerate(ids):
                        # v2 (t_db1a19b3): a `guid` field rides ONLY the leading
                        # (representative) id of a fold — the fold's coords are
                        # that dot's coords, so a guid on a child would be a
                        # wrong join. Registry registration happens in the
                        # route handler; the archive just keeps the field
                        # available for it on replayed rows.
                        # pkt_id (Gregory's dot-grading model, 2026-12-07): the
                        # mesh packet id the client stamped on this dot (its
                        # ackId). THE join key between a retained hearing
                        # (server RF ear OR recon on the Wardriving channel) and
                        # this dot — carried on the leading row of a fold; a
                        # child inherits the fold's packet only via its own id.
                        _pkt = d.get("pkt_id")
                        if _pkt is not None:
                            try:
                                _pkt = int(_pkt) & 0xFFFFFFFF
                            except (TypeError, ValueError):
                                _pkt = None
                        # GUID JOIN KEY (guid-join grading, 2026-12-08): the v2
                        # per-dot guid. A v2 ping rides `2|<guid>` on air and
                        # the client never learns the mesh packet id, so the
                        # guid IS the join key between the ear's retained
                        # hearing and this dot. Taken from the wire `guid`
                        # field or, failing that, parsed out of the
                        # `guid:<guid>` dot_id convention clients use.
                        _guid = d.get("guid")
                        if not (_guid and isinstance(_guid, str)):
                            _guid = None
                        if _guid is None and iid.startswith("guid:"):
                            _cand = iid[5:].strip()
                            if _cand and _GUID_COL_RE.fullmatch(_cand):
                                _guid = _cand
                        c.execute(
                            "INSERT OR IGNORE INTO ward_dots "
                            "(client_id, dot_id, session_id, ts, lat, lon, kind, tier, "
                            " cell_x, cell_y, count, first_ts, last_ts, arrival_ts, pkt_id, "
                            " survey_guid) "
                            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (client_id, iid, str(d.get("session") or "")[:64] or None,
                             # SECURITY 2026-12-08 (SEC-20): huge numerics used to
                             # escape the (TypeError, ValueError) guard as sqlite3
                             # OverflowError -> 500; _i64 turns them into a
                             # per-dot reject. Honest values are small ints.
                             _i64(d.get("ts")) or now, float(lat), float(lon), kind[:32],
                             _i64(d.get("tier")), _i64(d.get("cell_x")), _i64(d.get("cell_y")),
                             max(1, _i64(d.get("count")) or 1) if j == 0 else 1,
                             _i64(d.get("first_ts")), _i64(d.get("last_ts")), now,
                             _pkt if j == 0 else None,
                             _guid if j == 0 else None))
                    stored += c.total_changes  # informational; per-dot ack below
                    # GUID JOIN — HEARD-FIRST ORDER (2026-12-08): this dot may
                    # have synced AFTER the ear already heard its v2 ping (the
                    # common live order: ping flies, ear retains the hearing
                    # with its guid, client syncs the dot minutes later). Grade
                    # against the retained hearing right here so the dot paints
                    # green without waiting for a re-hearing.
                    if _guid:
                        try:
                            from . import dot_cells as _dc
                            if _dc.guid_is_heard(self.db, _guid):
                                _dc.grade_dot_by_guid(
                                    self.db, _guid, _dc.GRADE_GREEN)
                        except Exception:
                            pass
                except (TypeError, ValueError, OverflowError):  # +OverflowError: SEC-20 belt-and-braces
                    rejected += 1
                    continue
                acked.extend(ids)
        return {"ok": True, "acked": acked, "rejected": rejected}

    def have(self, client_id: str, dot_ids: list[str]) -> list[str]:
        """Ack-by-id query (the delivery proof the client trims on)."""
        if not dot_ids:
            return []
        out: list[str] = []
        with self.db.conn() as c:
            # chunk for SQLite's parameter limit
            for i in range(0, len(dot_ids), 500):
                chunk = dot_ids[i:i + 500]
                q = ",".join("?" * len(chunk))
                rows = c.execute(
                    f"SELECT dot_id FROM ward_dots WHERE client_id=? AND dot_id IN ({q})",
                    (client_id, *chunk)).fetchall()
                out.extend(r["dot_id"] for r in rows)
        return out
