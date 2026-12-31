# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Dot-sourced coverage cells (Gregory's rule, 2026-12-07).

RULE: "Cells represent summarized dots. If it isn't a dot, it doesn't belong
in a cell." The client's session dot (ward_dots, synced via /api/dots) is the
ONLY artifact that can occupy a grid cell. Server observations are retained
in full (node pills, co-travel history, WS-sync-delay reconciliation) but
have NO paint path of their own.

Flow:
  1. Client makes a dot (gray/pending) and syncs it to the server.
  2. Server's RF ear hears that dot's packet -> observation row (record-only).
  3. Server tells the client the dot is confirmed (server_ack WS event).
  4. The dot's kind flips to green -> the cell re-summarizes to green.

Reconciliation (guid): the v2 survey contract mints a client guid per dot.
On air only `2|<guid>` rides; the coords travel over the internet. When the
ear hears a guid BEFORE the dot has synced (offline client), the hearing is
HELD (observations retain it) and applied the moment the dot arrives — never
dropped. The guid is the exact join key between the ear's observation and the
client's dot, so reconciliation needs no fuzzy time/position matching.

This module owns:
  * DOT_KIND_BY_COLOR / dot_kind_to_status — wire kind -> COV_* status ladder
  * compute_dot_cells() — the served grid, summarized from ward_dots ONLY
"""
from __future__ import annotations

import math
import time

from .db import (COV_BIDIR, COV_DISC, COV_DROP, COV_OBS_TEAL, COV_OBS_YELLOW,
                 COV_RX)

# Mirror of coverage.py cell math (kept here so this module stays a leaf).
EARTH_R = 6371000.0
GRID_REF_LAT = 43.0
M_LAT = math.pi * EARTH_R / 180.0
M_LON = math.pi * EARTH_R / 180.0 * math.cos(math.radians(GRID_REF_LAT))

# ── wire kind -> coverage status ─────────────────────────────────────────
# Clients send the dot's COLOR hex as `kind` on the wire (StatusPalette.Dots).
# Map each to the COV_* rung it represents. The cell's status is the BEST
# (highest-rung) dot kind it contains — monotone climb, user model 2026-10-11:
# "dots are truth, cells are their quantized summary".
GRAY = "#9aa0a6"      # PENDING  — sent, no response yet
PURPLE = "#b388ff"    # HEARD    — heard by a third party at this spot
CYAN = "#17a2b8"      # ACKED    — the mesh acked this dot
GREEN = "#1e7e34"     # CONFIRMED — the server's RF ear heard THIS dot
RED = "#bd2130"       # DROP     — no relay / timeout
BLACK = "#000000"     # COVERED  — smart skip: already covered
WHITE = "#ffffff"     # CONGESTED — smart skip: channel congested
PINK = "#ff69b4"      # COTRAVEL / SKIP_OTHER — skip-like, never coverage
TEAL = "#0d9488"      # observer tier: one moving observer confirmed
YELLOW = "#fadb14"    # observer tier: >=2 independent moving observers

# kind (lowercased hex) -> COV_* status. Unknown kinds map to DROP (a dot we
# cannot classify contributes no coverage rung, but it IS a dot, so the cell
# still renders at the floor). EXCEPTION: the 'guid' kind is a REGISTRY MARKER
# (the v2 per-dot guid the client syncs alongside its survey dot), NOT a
# coverage dot — it must never paint (Gregory 2026-12-08: "red cell after
# wipe" was a guid row defaulting to DROP). dot_kind_to_status returns None
# for it; compute_dot_cells skips None-rung rows entirely.
DOT_KIND_BY_COLOR = {
    GREEN: COV_BIDIR,        # server-confirmed = the green rung
    TEAL: COV_OBS_TEAL,
    YELLOW: COV_OBS_YELLOW,
    CYAN: COV_RX,            # acked
    PURPLE: COV_DISC,        # heard
    GRAY: COV_DROP,          # pending — renders at the floor
    RED: COV_DROP,           # timeout
    BLACK: COV_DROP,         # smart skip
    WHITE: COV_DROP,         # smart skip
    PINK: COV_DROP,          # co-travel / skip — never a coverage rung
}

# Registry-marker kinds: stored in ward_dots for the guid join but NEVER
# painted as coverage. compute_dot_cells skips them; the hot cache's dot_rung
# returns -1 so they can't win a cell's best-kind comparison.
NON_PAINT_KINDS = {"guid"}

# Rung order for "best dot in cell" (higher wins). Mirrors the hot cache's
# ladder (hot_cache._RANK_BY_STATUS) so both served paths agree.
_STATUS_RANK = {
    COV_DROP: 0,
    COV_DISC: 1,
    COV_RX: 2,
    COV_OBS_YELLOW: 3,
    COV_OBS_TEAL: 4,
    COV_BIDIR: 5,
}

# Kinds that are skip-like: they render the cell at the floor but never
# contribute a coverage rung above DROP.
_SKIP_KINDS = {PINK, BLACK, WHITE}


def dot_kind_to_status(kind: str) -> int | None:
    """Map a wire dot kind (color hex) to its COV_* status rung.

    Returns None for registry-marker kinds (NON_PAINT_KINDS, e.g. 'guid') —
    those rows are stored for the guid join but must NEVER paint a cell.
    Unknown non-marker kinds map to COV_DROP (a dot we cannot classify
    contributes no coverage rung, but it IS a dot, so the cell still renders
    at the floor).
    """
    if not kind:
        return COV_DROP
    k = str(kind).strip().lower()
    if k in NON_PAINT_KINDS:
        return None
    return DOT_KIND_BY_COLOR.get(k, COV_DROP)


# ── dot grading (Gregory's model, 2026-12-07) ───────────────────────────
# "Client makes a dot, server hears it, server tells client dot is now green."
# The client's dot is the ONLY paintable artifact. A retained hearing — the
# server's RF ear OR a recon client on the Wardriving channel (both hear the
# same private-channel packet) — carries the pkt_id the client stamped on its
# dot. Matching the two grades the dot; the dot's kind flips and the cell
# re-summarizes from the dot's CURRENT kind.
#
# Wire kinds the grader can promote a dot TO:
GRADE_GREEN = "#1e7e34"    # server-confirmed (the client's own survey, heard)
GRADE_TEAL = "#0d9488"     # observer tier: a node held its spot / indep. hop
GRADE_YELLOW = "#fadb14"   # observer tier: >=2 independent moving observers

# Rung order for "never demote a graded dot" (higher = stronger evidence).
_KIND_RANK = {
    GRAY: 0, RED: 0, BLACK: 0, WHITE: 0, PINK: 0,
    PURPLE: 1,          # heard — a third party witnessed it
    CYAN: 2,            # acked — the mesh acked it
    YELLOW: 3,          # observer-confirmed (moving pair)
    TEAL: 4,            # observer-confirmed (fixed spot / hop)
    GREEN: 5,           # server-confirmed
}


def kind_rank(kind: str) -> int:
    """Evidence rank of a wire dot kind (higher = stronger). Unknown = 0."""
    if not kind:
        return 0
    return _KIND_RANK.get(str(kind).strip().lower(), 0)


def grade_dot(db, pkt_id: int, grade_kind: str, ts: int | None = None,
              on_change=None) -> bool:
    """Flip the dot carrying ``pkt_id`` to ``grade_kind`` — monotone, never demote.

    Returns True when a dot was matched and its kind raised. The match is the
    exact pkt_id join (Gregory's model): every hearing path — the server's RF
    ear AND a recon client on the Wardriving channel — carries the same packet
    id the client stamped on its dot, so this needs no fuzzy time/position
    matching. A dot already at an equal-or-stronger rung is left untouched
    (confirmed-never-demoted, web parity).

    ``grade_kind`` is the wire color the grader resolved (green/teal/yellow).
    The row's ``kind`` is updated in place; the served cell re-summarizes from
    the dot's current kind on the next grid query.

    ``on_change`` is an optional zero-arg callback fired when a dot's kind was
    actually raised — the caller uses it to invalidate the grid caches (the
    hot cache + the grid_replay replay cache), since grading is an in-place
    UPDATE that an append-only mirror would otherwise miss.
    """
    if pkt_id is None or not grade_kind:
        return False
    try:
        pkt_id = int(pkt_id) & 0xFFFFFFFF
    except (TypeError, ValueError):
        return False
    target = str(grade_kind).strip().lower()
    target_rank = kind_rank(target)
    if target_rank <= 0:
        return False
    changed = False
    with db.conn() as c:
        rows = c.execute(
            "SELECT id, kind FROM ward_dots WHERE pkt_id=?", (pkt_id,)).fetchall()
        _now = int(time.time() * 1000)
        for r in rows:
            if kind_rank(r["kind"]) >= target_rank:
                continue        # already at-or-above this rung — never demote
            # Stamp the grade watermark so the hot cache's append-only
            # incremental mirror re-fetches this row (grading is an UPDATE,
            # not an insert — id > watermark would never see it).
            c.execute("UPDATE ward_dots SET kind=?, graded_ts=? WHERE id=?",
                      (target, _now, r["id"]))
            changed = True
    if changed and on_change is not None:
        try:
            on_change()
        except Exception:
            pass
    return changed


def grade_dot_by_guid(db, guid: str, grade_kind: str, ts: int | None = None,
                      on_change=None) -> bool:
    """Flip the dot carrying ``guid`` to ``grade_kind`` — the v2 join key.

    A v2 survey ping rides ``2|<guid>`` on air; the mesh assigns the packet id
    at transmit time and the client never learns it, so v2 dots can NOT carry
    pkt_id. The guid IS the join key between the ear's retained hearing
    (``observations.survey_guid``) and the client's dot (``ward_dots.survey_guid``
    or ``dot_id = 'guid:<guid>'``). This is the reconciliation dot_cells.py's
    module docstring always described — implemented 2026-12-08 after the field
    wardrive proved v2 pings could never grade via the pkt_id join alone.

    Monotone: a dot already at an equal-or-stronger rung is left untouched.

    ``on_change`` is the same zero-arg cache-invalidation callback as grade_dot.
    """
    if not guid or not grade_kind:
        return False
    guid = str(guid).strip()
    if not guid:
        return False
    target = str(grade_kind).strip().lower()
    target_rank = kind_rank(target)
    if target_rank <= 0:
        return False
    changed = False
    with db.conn() as c:
        # Match on the explicit column OR the guid:<guid> dot_id convention.
        rows = c.execute(
            "SELECT id, kind FROM ward_dots "
            "WHERE survey_guid=? OR dot_id=?",
            (guid, f"guid:{guid}")).fetchall()
        _now = int(time.time() * 1000)
        for r in rows:
            if kind_rank(r["kind"]) >= target_rank:
                continue        # already at-or-above this rung — never demote
            c.execute("UPDATE ward_dots SET kind=?, graded_ts=? WHERE id=?",
                      (target, _now, r["id"]))
            changed = True
    if changed and on_change is not None:
        try:
            on_change()
        except Exception:
            pass
    return changed


def guid_is_heard(db, guid: str) -> bool:
    """True when a retained RF observation carries ``guid`` (the ear heard it).

    The held-hearing check: a dot arriving LATE (offline client, sync after the
    ping) can be graded retroactively only if the hearing was retained. This is
    the read side of the reconciliation — the write side persists
    ``observations.survey_guid`` at ingest.
    """
    if not guid:
        return False
    with db.conn() as c:
        # src='rf' only (merge resolution 2026-12-26, SEC-25 family): the
        # docstring's contract — ONLY the server's own ear corroborates. A
        # client-plantable row (src='app'/'obs', incl. recon forwards) must
        # never satisfy the heard-first check, or an HTTP report could mint
        # a green dot via grade_dot_by_guid.
        row = c.execute(
            "SELECT 1 FROM observations WHERE src='rf' AND survey_guid=? LIMIT 1",
            (str(guid).strip(),)).fetchone()
    return row is not None


def _cell_x(lon: float, size: float) -> int:
    return math.floor(lon * M_LON / size)


def _cell_y(lat: float, size: float) -> int:
    return math.floor(lat * M_LAT / size)


def _cell_to_latlon(cx: int, cy: int, size: float) -> tuple[float, float]:
    """SW corner (lat, lon) of a cell — inverse of the keying above."""
    return cy * size / M_LAT, cx * size / M_LON


def _cell_opacity(last_ts: int | None, now_ms: int, cfg=None) -> float:
    """Time-opacity: full for the dwell period, linear decay to the floor.

    ADMIN-CONFIGURABLE (2026-12-08): when ``cfg`` (an OpacityConfig) is
    given, the curve reads server_config; otherwise the historical defaults
    apply (1.0 for 30 days, decay to 0.10 over 30 days). compute_dot_cells
    passes the configured object so the served cells match coverage exactly.
    """
    if cfg is not None:
        return cfg.opacity(last_ts, now_ms)
    if not last_ts:
        return 0.10
    age = now_ms - last_ts
    month = 30 * 24 * 3600 * 1000
    if age <= month:
        return 1.0
    t = (age - month) / month
    return max(0.10, round(1.0 - 0.9 * t, 3))


def compute_dot_cells(db, cell_size: float = 300.0,
                      at_ms: int | None = None,
                      since_ms: int | None = None,
                      client_id: str | None = None) -> list[dict]:
    """Summarize ward_dots into coverage cells. THE served grid source.

    A cell exists ONLY because at least one dot landed in it. Its status is
    the best dot kind in the cell. Observations never appear here — they have
    no paint path (Gregory's rule, 2026-12-07).

    Returns the same cell dict shape the clients already consume (cell_x,
    cell_y, cell_size, sw_lat, sw_lon, status, first_ts, last_ts,
    sample_count, opacity, quality, acked, heard, ...).
    """
    size = float(cell_size or 300.0)
    now_ms = int(at_ms) if at_ms is not None else int(time.time() * 1000)
    # ADMIN-CONFIGURABLE (2026-12-08): the opacity curve reads server_config
    # (falls back to the historical defaults). Built once per call; the DB
    # layer caches the read so this never hits SQLite per cell.
    try:
        from .opacity_config import OpacityConfig
        _ocfg = OpacityConfig(db)
    except Exception:
        _ocfg = None

    # LADDER HONOR (t_76f01cfe): `since` must NOT pre-filter the dot rows
    # before aggregation. Filtering to `ts >= since` summarized a cell from
    # only the NEWEST dots, so a newer low-rung dot (red timeout) regressed
    # a cell that had already climbed to green — the buffer ignored the
    # known ladder position. `since` now only selects CHANGED cells (a dot
    # with ts >= since, or a dot graded in place since then); the cell's
    # status always aggregates ALL dots (ts <= at), monotone best-rung.
    q = "SELECT client_id, dot_id, ts, lat, lon, kind, count, graded_ts FROM ward_dots WHERE lat IS NOT NULL AND lon IS NOT NULL"
    params: list = []
    if client_id is not None:
        q += " AND client_id = ?"
        params.append(client_id)
    if at_ms is not None:
        q += " AND ts <= ?"
        params.append(int(at_ms))
    q += " ORDER BY ts ASC"

    with db.conn() as c:
        # ward_dots is part of the base schema (db.py), but a pre-migration DB
        # could lack it — treat as empty rather than crash the served path.
        # Use fetchall() (not fetchone()) so minimal DB stand-ins that only
        # implement fetchall() still work (tests/test_grid_replay_cache.py).
        _ht = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='ward_dots'").fetchall()
        if not _ht:
            return []
        rows = c.execute(q, params).fetchall()

    # Aggregate per cell: best rung + counts + time bounds.
    cells: dict[tuple[int, int], dict] = {}
    changed: set[tuple[int, int]] = set()
    for r in rows:
        d = dict(r)
        kind = str(d.get("kind") or "").strip().lower()
        rung = dot_kind_to_status(kind)
        if rung is None:
            # Registry-marker row (e.g. 'guid'): stored for the guid join,
            # never painted. Skip ENTIRELY — checked BEFORE the cell is
            # created, so a guid row never spawns an empty phantom cell
            # (Gregory 2026-12-08 iOS bug: "map showing proof cell
            # contents" was guid rows creating status=0/sample_count=0
            # cells that painted on the map).
            continue
        cx, cy = _cell_x(d["lon"], size), _cell_y(d["lat"], size)
        if since_ms is not None and (d["ts"] >= since_ms
                                     or (d.get("graded_ts") or 0) >= since_ms):
            changed.add((cx, cy))
        cell = cells.get((cx, cy))
        if cell is None:
            cell = {
                "status": COV_DROP, "sample_count": 0,
                "first_ts": d["ts"], "last_ts": d["ts"],
                "acked": False, "heard": False,
            }
            cells[(cx, cy)] = cell
        # Monotone climb: a cell shows its top recorded dot.
        if _STATUS_RANK.get(rung, 0) > _STATUS_RANK.get(cell["status"], 0):
            cell["status"] = rung
        # sample_count counts the dot rows (folded rows carry count>1).
        cell["sample_count"] += max(1, int(d.get("count") or 1))
        if d["ts"] < cell["first_ts"]:
            cell["first_ts"] = d["ts"]
        if d["ts"] > cell["last_ts"]:
            cell["last_ts"] = d["ts"]
        # acked/heard flags for the client's dot-promotion path.
        if kind == CYAN:
            cell["acked"] = True
        if kind == PURPLE:
            cell["heard"] = True

    out = []
    for (cx, cy), cell in cells.items():
        # A cell with only skip-like dots (pink/black/white) still renders at
        # the floor — it IS a dot — but never climbs above DROP.
        slat, slon = _cell_to_latlon(cx, cy, size)
        status = cell["status"]
        out.append({
            "cell_x": cx, "cell_y": cy, "cell_size": size,
            "sw_lat": slat, "sw_lon": slon,
            "status": status,
            "first_ts": cell["first_ts"], "last_ts": cell["last_ts"],
            "sample_count": cell["sample_count"],
            "last_proven_ts": (cell["last_ts"]
                               if status in (COV_RX, COV_BIDIR,
                                             COV_OBS_TEAL, COV_OBS_YELLOW)
                               else None),
            "max_rssi": None,     # RF measure is an observation fact, not a dot
            "max_snr": None,
            "acked": bool(cell["acked"]),
            "heard": bool(cell["heard"]),
            "co_travel": False, "co_travel_dots": 0, "co_travel_pkts": [],
            "obs_teal_pkts": [], "obs_yellow_pkts": [], "obs_promotions": [],
            "opacity": _cell_opacity(cell["last_ts"], now_ms, cfg=_ocfg),
            "quality": max(0, min(3, {
                COV_BIDIR: 2, COV_OBS_TEAL: 2, COV_OBS_YELLOW: 1,
                COV_RX: 1, COV_DISC: 1, COV_DROP: 0,
            }.get(status, 0) + (1 if cell["sample_count"] >= 5 else 0))),
        })
        if at_ms is not None:
            out[-1]["at"] = at_ms
    if since_ms is not None:
        # Changed-since only: cells whose dots are new or were graded in
        # place since the cursor — always at their full-history (ladder)
        # status, never re-summarized from the window alone.
        out = [o for o in out if (o["cell_x"], o["cell_y"]) in changed]
    return out