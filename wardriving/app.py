# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Flask application: REST API + WebSocket live push.

Served in one process:
  - REST/HTTP via waitress (Flask) on WARD_PORT          (default 8000)
  - WebSocket live push via the `websockets` (asyncio) library
    on WARD_WS_PORT                                       (default 8001)

Why this split: waitress (our REST server of choice) cannot upgrade to
WebSockets, and the common gevent-websocket / a2wsgi bridges either ship a
broken permessage-deflate implementation or collide with flask-sock. The
`websockets` library is a clean, spec-compliant ASGI-free WebSocket server
that shares the same Hub + DB as the REST side, so live events pushed on WS
are exactly the observations written by the ingest/app paths.

REST endpoints (see DESIGN.md §5):
  GET  /api/health
  GET  /api/nodes
  GET  /api/grid
  GET  /api/observations?limit=&actor=
  POST /api/report          (wardriver/observer app reports a hearing)
  POST /api/clients          (register an app client)

WebSocket:
  ws://<host>:<wsport>/ws  live "heard" events pushed to wardriver apps.
"""
from __future__ import annotations

import asyncio
import contextlib
import gzip
import hashlib
import hmac
import itertools
import json
import math
import pathlib
import logging
import os
import queue
import re
import secrets
import sys
import threading
import time

import websockets  # spec-compliant WebSocket server for the /ws live-push channel
from flask import Flask, Response, jsonify, request, send_from_directory

from .coverage import (
    DEFAULT_CELL_SIZE_M,
    FALLBACK_COLOR,
    GRID_REF_LAT,
    STATUS_COLOR,
    STATUS_NAME,
    CoverageEngine,
    cell_polygon,
)
from .db import CLEAR, COV_OBS_TEAL, COV_OBS_YELLOW, DB
from .jsoncache import JsonCache
from .hot_cache import HotCache

# Server version = THE RELEASE TAG, derived dynamically. Nothing hardcodes a
# version number (stale-bookkeeping class: a constant once served 0.2.0 for
# 339 commits of real work). Resolution order, all dynamic:
#   1. WARD_VERSION env (set per-deploy by promote.sh from git describe)
#   2. git describe --tags on the running tree (dev boxes: live truth)
#   3. honest 'unknown' (never a lie, never a stale default)
# SOURCE OF TRUTH: the live git describe of the running tree beats any env
# constant — when WARD_VERSION and the tree disagree, the tree wins; restamp
# or drop the env (docs/RELEASE_VERSIONING.md).
# The client-facing release string strips describe noise (-N-gSHA, -dirty).
def _version_from_git() -> str:
    import subprocess
    try:
        out = subprocess.run(["git", "describe", "--tags", "--always"],
                             capture_output=True, text=True, timeout=5,
                             cwd=os.path.dirname(os.path.abspath(__file__)))
        return (out.stdout or "").strip()
    except Exception:
        return ""


WARD_VERSION = (os.environ.get("WARD_VERSION") or _version_from_git()
                or "unknown")


def server_release(version: str) -> str:
    """Reduce any tag/describe form to the bare client-facing release.

    Canonical server-release tags are bare vX.Y.Z; the server-* namespace is
    legacy (the 0.3.x line) but still parses — see docs/RELEASE_VERSIONING.md.
    Client UIs show bare releases ("srv 0.4.0"): strip describe noise
    (-N-gSHA, -dirty), the 'v' prefix, and legacy tag-namespace prefixes
    (Gregory: "server-" is bulky on a phone). The strip happens at serve
    time; git tags keep whatever name they were tagged with."""
    return re.sub(r"^(WARD-|wardriving-)?(server-|web-|client-|android-|ios-)",
                  "",
                  re.sub(r"-(\d+)-g[0-9a-f]+(-dirty)?$", "",
                         re.sub(r"^v", "", version)))


SERVER_RELEASE = server_release(WARD_VERSION)
_START_TIME = time.time()

log = logging.getLogger("wardriving.app")


def _peek_grid_count(hc) -> int:
    """Cell count for POLL endpoints (/api/health, /api/regions, /api/stats,
    /api/admin/health), which only need a number.

    HANG FIX 2 (2026-12-06): reads the count cached by the most recent
    unsfiltered /api/grid query — free, no rebuild, no 300ms full-grid scan
    per poll. Only the FIRST call in a process (before any grid query has
    run) pays for one real query; after that it is a cached read."""
    if hc is None:
        return 0
    n = hc.peek_cell_count()
    if n is None:
        n = len(hc.query_cells())
    return n


def _circle_geojson(lat: float, lon: float, radius_km: float,
                    segments: int = 48) -> dict | None:
    """Build a GeoJSON Polygon approximating a circle around (lat, lon).

    Radius in km; 1 degree of latitude ~= 111.32 km, longitude scaled by cos(lat).
    Returns a Polygon FeatureCollection-free 'Polygon' GeoJSON dict matching the
    shape the client boundary layer expects.
    """
    import math
    if radius_km <= 0:
        return None
    lat_deg = radius_km / 111.32
    lon_deg = radius_km / (111.32 * max(0.01, math.cos(math.radians(lat))))
    ring = []
    for i in range(segments):
        a = 2 * math.pi * i / segments
        ring.append([round(lon + lon_deg * math.sin(a), 6),
                     round(lat + lat_deg * math.cos(a), 6)])
    ring.append(ring[0])  # close
    return {"type": "Polygon", "coordinates": [ring]}


# ── Ingest input validation (SECURITY-2026-11-13) ─────────────────────
# A hostile client with any self-service key must not be able to poison the
# coverage stats. Every bound is a closed range (`lo <= v <= hi`), never an
# equality test — lon=±180 must pass, lon=181 must not (the -180==180 bug
# class). Values that flow into the SQLite INSERT must also be int64-safe:
# sqlite3 raises OverflowError on bigger ints (an unhandled 500 today).
_NODE_ID_MAX = 2**32 - 1
_LAT_RANGE = (-90.0, 90.0)
_LON_RANGE = (-180.0, 180.0)
_FUTURE_SKEW_MS = 10 * 60_000
# Anonymous session token (privacy, kanban t_861750f8): the
# optional 4th field of the v0/v1 survey text body (`0|lat|lon|<tok>`), also
# accepted as an `anon_token` string on /api/report. Same charset + length cap
# as the on-air parser (ingest._POS_TEXT_RE) and the web client minter
# (radio.js mintAnonToken): [A-Za-z0-9_-], at most 32 chars. Absent = unchanged.
_ANON_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1


def _int64_ok(v) -> bool:
    """True when v fits SQLite's int64 parameter binding.

    Flask's <int:> converter accepts arbitrarily long digit strings and JSON
    carries arbitrarily large ints; sqlite3 raises OverflowError binding
    anything bigger (an unguarded 500 — SECURITY 2026-12-08, SEC-19).
    """
    return isinstance(v, int) and not isinstance(v, bool) and _INT64_MIN <= v <= _INT64_MAX


def _finite_in(v, lo, hi) -> bool:
    """True when v is a real (non-bool, finite) number inside [lo, hi].

    math.isfinite rejects NaN/Infinity — both parse out of a JSON request body
    with Python's json module, so a raw `lo <= v <= hi` comparison would
    silently pass NaN through every gate (all comparisons against NaN are
    False, so a `not ...` guard would even wave it through).

    SECURITY 2026-12-15: a >float-magnitude int (JSON parses 10**400 as an
    exact int) makes math.isfinite's float conversion raise OverflowError —
    the same unhandled-crash family as SEC-19/20, reachable through every
    _finite_in caller (report lat/lon, the /api/dots region auto-derive).
    Treat it as not-finite instead of crashing.
    """
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return False
    try:
        return math.isfinite(v) and lo <= v <= hi
    except (OverflowError, TypeError, ValueError):
        return False


# ── bulk-read filter trims (sec review 2026-12-25, kanban t_f0154bfd) ──
# Gregory's decision (verbatim): "hard reject" — /api/rides and
# /api/observations.csv require a narrowing filter; unfiltered bulk dumps
# get the house-shaped 400 filters_required instead of 1.9 MB / 4 MB scans.
_RIDES_CAP = 500       # most-recent dynamic rides returned per query
_CSV_CAP = 100_000     # rows per observations.csv export (most recent kept)


def _bulk_read_filter(args):
    """Parse the mandatory narrowing filter for the bulk-read URLs.

    At least ONE of: actor=<node id>, days=1..365, since=<ms>, until=<ms>.
    Returns (where_sql, params, parsed, error): where_sql is None on error;
    error is None on success, else a dict for the house-shaped 400 body.
    parsed = {"actor": int|None, "since": int|None, "until": int|None}.
    """
    where: list = []
    params: list = []
    parsed = {"actor": None, "since": None, "until": None}
    actor = args.get("actor")
    if actor:
        parsed["actor"] = _parse_node_id(actor)
        if parsed["actor"] is None:
            return None, None, parsed, {
                "error": "bad_node",
                "message": "actor must be an int, 0x/!hex, or hex string"}
        where.append("actor_node=?")
        params.append(parsed["actor"])
    days = args.get("days", type=int)
    since = args.get("since", type=int)
    until = args.get("until", type=int)
    if days is not None:
        if not (1 <= days <= 365):
            return None, None, parsed, {
                "error": "bad_days", "message": "days must be 1..365"}
        if since is None:
            since = int(time.time() * 1000) - days * 86_400_000
    if since is not None:
        parsed["since"] = since
        where.append("ts>=?")
        params.append(since)
    if until is not None:
        parsed["until"] = until
        where.append("ts<=?")
        params.append(until)
    if not where:
        return None, None, parsed, {
            "error": "filters_required",
            "message": "bulk reads require actor=<node> and/or days=1..365 "
                       "(or since/until in ms)"}
    return " AND ".join(where), params, parsed, None


def _parse_node_id(v):
    """Coerce a client-supplied mesh node/packet id to an int in
    [0, 2**32-1], or None when unparseable/out of range.

    Accepts ints, decimal strings, and hex with the Meshtastic conventions
    ("!aabbccdd", "0xaabbccdd", bare hex digits). The old inline
    `int(value, 0)` turned a junk string into an unhandled ValueError (HTTP
    500) and accepted absurd magnitudes — both are closed here. Bare decimal
    digit strings keep their base-10 meaning (matching the old `int(s, 0)`).
    """
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v if 0 <= v <= _NODE_ID_MAX else None
    if isinstance(v, float):
        return int(v) if v.is_integer() and 0 <= v <= _NODE_ID_MAX else None
    if isinstance(v, str):
        s = v.strip().lower().lstrip("!")
        if not s:
            return None
        try:
            if s.startswith(("0x", "0o", "0b")):
                n = int(s, 0)
            elif all(c.isdigit() for c in s):
                n = int(s, 10)
            elif all(c in "0123456789abcdef" for c in s):
                n = int(s, 16)
            else:
                return None
        except ValueError:
            return None
        return n if 0 <= n <= _NODE_ID_MAX else None
    return None


def _clean_str(v, maxlen: int):
    """Strip control chars (log-injection / markup noise) and truncate.

    Returns None for non-str values so callers can fall back to their defaults.
    """
    if not isinstance(v, str):
        return None
    return re.sub(r"[\x00-\x1f\x7f]", " ", v)[:maxlen]


def _validate_report(data: dict) -> str | None:
    """Validate + normalize a /api/report payload IN PLACE.

    Returns None when the report is usable, else a short reason key returned to
    the client with a 400. Legitimate clients only ever send GPS-plausible
    numbers, so this cannot reject honest traffic; it closes the hostile-client
    paths: NaN/Infinity coordinates, out-of-range lat/lon (poisoned grid cells
    at absurd cells), >int64 magnitudes (sqlite OverflowError → 500), future
    `ts` (an immortal cell under time-decay: ts in the far future makes the
    cell never age), and junk node ids (unhandled int() crash).
    """
    # SECURITY 2026-12-15 (SEC-25): RF-ingest-internal fields. survey_guid
    # is the heard-first grading join key — dots.py grades a synced dot
    # GREEN when a retained observation carries its guid, so a client that
    # could plant survey_guid over HTTP would pair its own dot sync to a
    # fabricated "retained hearing" and mint a server-confirmed cell with
    # zero radio (probe-confirmed 2026-12-15: plant survey_guid via
    # /api/report -> sync dot guid:<same> -> auto-graded green). Only the
    # in-process mesh reader (src='rf') may set these. Prod audit
    # 2026-12-15: 100% of survey_guid/contract/paired rows are src='rf'
    # (777/2643/2643) and no honest HTTP client sends them (PWA report
    # bodies verified field-by-field; native greps empty; tools grade by
    # pkt_id, never by guid). Strip at the edge — add_observation's
    # defaults (NULL) apply instead. The mesh-ingest path never passes
    # through here.
    #
    # Recon-forward exemption (merge resolution 2026-12-26): observer/recon
    # clients LEGITIMATELY carry the on-air `2|<guid>` join key over HTTP —
    # the recon block resolves it server-side against the guid registry and
    # drops unresolvable guids silently, so a fabricated guid still retains
    # no row (registry membership means the server's own ear heard it).
    # survey_contract/survey_paired are NEVER exempt: the recon block sets
    # those server-side after resolution, so no client may claim
    # internet-backed status. The exemption also requires observer mode ON —
    # with it off the recon block never runs, and an unresolved guid on a
    # retained row would re-open the planting door. The grading side is
    # closed independently: guid_is_heard only trusts src='rf' rows.
    from . import observer as _obs
    _recon_forward = (data.get("observer_role") in ("recon", "observer")
                      and _obs.enabled())
    _strip = (("survey_contract", "survey_paired") if _recon_forward
              else ("survey_guid", "survey_contract", "survey_paired"))
    for _k in _strip:
        data.pop(_k, None)
    for key, (lo, hi) in (("lat", _LAT_RANGE), ("lon", _LON_RANGE),
                          ("heard_lat", _LAT_RANGE), ("heard_lon", _LON_RANGE),
                          ("obs_lat", _LAT_RANGE), ("obs_lon", _LON_RANGE)):
        if data.get(key) is not None and not _finite_in(data[key], lo, hi):
            return f"bad_{key}"
    for key, (lo, hi) in (("alt", (-1000.0, 40000.0)),          # HABs fly high; still finite
                          ("rssi", (-160.0, 50.0)), ("snr", (-50.0, 50.0)),
                          ("rx_rssi", (-160.0, 50.0)), ("rx_snr", (-50.0, 50.0)),
                          ("hops", (0, 32)), ("precision_bits", (0, 64))):
        if data.get(key) is not None and not _finite_in(data[key], lo, hi):
            return f"bad_{key}"
    ts = data.get("ts")
    if ts is not None:
        if not _finite_in(ts, 0, 2**63 - 1):
            return "bad_ts"
        # Clamp a future clock instead of trusting it: a far-future ts makes
        # the cell never age under time-decay (stat poisoning), while a client
        # whose clock drifted ahead keeps working (only ~never relevant ones).
        if ts > time.time() * 1000 + _FUTURE_SKEW_MS:
            data["ts"] = int(time.time() * 1000)
    for key in ("actor_node", "listener_node", "relay_node", "heard_from",
                "pkt_id"):
        if data.get(key) is not None:
            n = _parse_node_id(data[key])
            if n is None:
                return f"bad_{key}"
            data[key] = n
    rid = data.get("ride_id")
    if rid is not None:
        if not _finite_in(rid, 0, 2**63 - 1) or (isinstance(rid, float) and not rid.is_integer()):
            return "bad_ride_id"
        data["ride_id"] = int(rid)
    for key in ("client_acked", "client_heard", "manual_position"):
        if key in data and data[key] is not None:
            data[key] = 1 if data[key] else 0
    for key, n in (("app_id", 128), ("src", 32), ("portnum", 48),
                   ("observer_role", 32), ("antenna", 32)):
        if data.get(key) is not None:
            if not isinstance(data[key], str):
                return f"bad_{key}"
            data[key] = _clean_str(data[key], n)
    # Anonymous session token (t_861750f8): optional string, charset + length
    # capped like the on-air 4th field. Absent/None = unchanged v0 behavior;
    # a token that does not fit the contract is rejected (never silently
    # stored as junk), but an honest client's token always passes.
    tok = data.get("anon_token")
    if tok is not None:
        if not isinstance(tok, str) or not _ANON_TOKEN_RE.fullmatch(tok):
            return "bad_anon_token"
    return None


def _normalize_node_payload(n) -> dict | None:
    """Normalize a client-supplied node dict into DB shape, or None if unplottable.

    Accepts either Meshtastic-flavored keys (num, user{longName}, last_heard,
    position{latitudeI,...}) or the wire shape we use internally. Only returns
    a node when it has both a coordinates and a node id (privacy: no doxxing).

    SECURITY-2026-11-13 hardening: node ids are range-checked (uint32 mesh
    ids — an out-of-int64 value used to crash the sqlite bind), coordinates
    must be finite and in range, and the user-set names are control-stripped
    and truncated to 64/16 chars. Real firmware caps longName at 40 chars and
    shortName at 4, so honest traffic is untouched while a hostile client can
    no longer bloat the nodes table, the WS fan-out frames, or every client's
    node popup with megabyte names.
    """
    if not isinstance(n, dict):
        return None
    user = n.get("user") or {}
    pos = n.get("position") or n.get("pos") or {}
    if "latitudeI" in pos:                    # Meshtastic node-info dict
        lat = pos.get("latitudeI") / 1e7
        lon = pos.get("longitudeI") / 1e7
    else:
        lat = pos.get("lat", n.get("lat"))
        lon = pos.get("lon", n.get("lon"))
    node_num = n.get("node_num") or n.get("num")
    if node_num is None or lat is None or lon is None:
        return None
    node_num = _parse_node_id(node_num)
    if node_num is None or not _finite_in(lat, *_LAT_RANGE) or not _finite_in(lon, *_LON_RANGE):
        return None
    last_seen = n.get("last_seen") or n.get("last_heard") or int(time.time() * 1000)
    if last_seen and isinstance(last_seen, (int, float)) and last_seen < 10**12:
        last_seen = int(last_seen) * 1000
    if not _finite_in(last_seen, 0, 2**63 - 1):
        last_seen = int(time.time() * 1000)
    if last_seen > time.time() * 1000 + _FUTURE_SKEW_MS:
        last_seen = int(time.time() * 1000)
    long_name = _clean_str(n.get("long_name") or user.get("longName"), 64)
    short_name = _clean_str(n.get("short_name") or user.get("shortName"), 16)
    last_alt = pos.get("altitude") or pos.get("alt")
    if last_alt is not None and not _finite_in(last_alt, -1000, 40000):
        last_alt = None
    return {
        "node_num": node_num,
        "long_name": long_name,
        "short_name": short_name,
        "last_lat": float(lat),
        "last_lon": float(lon),
        "last_alt": last_alt,
        "last_seen": int(last_seen),
    }


def _color_with_alpha(color: str, alpha: float) -> str:
    """Bake opacity into a ``#RRGGBB`` colour as 8-digit ``#RRGGBBAA``.

    The official Meshtastic app honours each feature's ``color`` property, so
    carrying the alpha there lets a faint live overlay be made legible without
    relying on any renderer-specific opacity property (see
    docs/geojson/README.md § Legibility). ``alpha`` is clamped to [0,1].
    """
    aa = round(max(0.0, min(1.0, alpha)) * 255)
    return f"{color}{aa:02X}"


def _filter_cells(cells: list[dict], status_filter: str,
                  minq: int | None, min_samples: int | None) -> list[dict]:
    """Shared post-filters for /api/grid and /grid.geojson (single source).

    ``status`` is a comma list of COV codes to keep; ``minq``/``min_samples``
    drop cells below the given quality/sample-count floor. Kept in one place so
    the two routes cannot drift apart.
    """
    if status_filter:
        keep = {int(s) for s in status_filter.split(",") if s.strip().isdigit()}
        cells = [c for c in cells if c["status"] in keep]
    if minq is not None:
        cells = [c for c in cells if (c.get("quality") or 0) >= minq]
    if min_samples is not None:
        cells = [c for c in cells if (c.get("sample_count") or 0) >= min_samples]
    return cells


# P5 step 2 — omit a key when its value is already the client's default. Both
# first-party clients substitute the same value: the web client uses `?? 0` /
# `Array.isArray(...)` / `c.co_travel` truthiness, and the native app decodes via
# GridCell.fromMap with `?: 0` / `?: false` / `?: emptyList()` defaults (that
# decoder has been the only one since v0.5.0 — there is no strict schema decode).
#
# Deliberately NOT omitted:
#   opacity    — the client's fallback is 0.10 but the server sends a time-faded
#                1.0; omitting it would dim the whole map.
#   cell_size  — looks constant at 300, but a ?size=100 response would then be
#                drawn with the client's hardcoded 300 default (3x too large).
#   status/last_ts/sample_count/quality/sw_lat/sw_lon — always load-bearing.
# RETAINED ON PURPOSE (Gregory, 2026-10-27): first_ts / acked / heard are read by
# no current client, but they are the raw evidence behind a cell's status — the
# "why is this cell RX?" trail. Trimming them was proposed as step 3 and declined:
# "keep the evidence, don't drop". Do not remove them to save bytes.
_GRID_OMIT_WHEN = {
    "co_travel": False,
    "co_travel_dots": 0,
    "co_travel_pkts": [],
    "last_proven_ts": None,
    "max_rssi": None,
    "max_snr": None,
}


def _trim_grid_defaults(cells: list[dict]) -> list[dict]:
    """Drop keys whose value equals the client-side default (P5 step 2).

    Lossless by construction: a client that fills the default back in sees the
    exact row it saw before. Applied in the route, NOT in the shared
    _filter_cells(), because /grid.geojson and the region bbox pass both still
    read the full rows.
    """
    return [
        {k: v for k, v in cell.items()
         if not (k in _GRID_OMIT_WHEN and v == _GRID_OMIT_WHEN[k])}
        for cell in cells
    ]


def cells_to_featurecollection(cells: list[dict], name: str = "wardriving-coverage",
                               alpha: float = 1.0,
                               fill_opacity: float | None = None) -> dict:
    """Convert grid cells to a GeoJSON FeatureCollection for the phone app.

    Feature shape matches docs/geojson/make_cell_overlay.py exactly (the format
    our web client and the official Meshtastic app both consume):
        {"type":"Feature",
         "properties":{"cell_x","cell_y","cell_size","status","status_name",
                       "color","n","q"},
         "geometry":{"type":"Polygon","coordinates":[[[lon,lat],.. closed ..]]}}
    ``n`` = sample_count, ``q`` = quality (the client's heat inputs).

    ``alpha`` < 1.0 bakes an 8-digit ``#RRGGBBAA`` opacity into each ``color``;
    at the default 1.0 the colour stays the plain 6-digit palette value.

    ``fill_opacity`` (0..1), when given, adds a per-feature ``fill-opacity``
    property. That is the *simplestyle-spec* key the official Meshtastic
    **Android** app actually reads (`feature["fill-opacity"]`, default 0.35,
    multiplied by the layer's own opacity slider — see
    ``feature/map-maplibre/.../layers/CustomLayers.kt``), so it is the correct
    lever for making a sparse live grid legible on Android; ``alpha`` remains
    for consumers that understand 8-digit hex. ``None`` (default) omits the key
    entirely, leaving every existing consumer unchanged.
    """
    feats = []
    for c in cells:
        status = int(c.get("status") or 0)
        cx, cy = int(c["cell_x"]), int(c["cell_y"])
        size = float(c.get("cell_size") or DEFAULT_CELL_SIZE_M)
        color = STATUS_COLOR.get(status, FALLBACK_COLOR)
        if alpha < 1.0:
            color = _color_with_alpha(color, alpha)
        props = {
            "cell_x": cx,
            "cell_y": cy,
            "cell_size": size,
            "status": status,
            "status_name": STATUS_NAME.get(status, "?"),
            "color": color,
            "n": int(c.get("sample_count") or 0),
            "q": int(c.get("quality") or 0),
        }
        if fill_opacity is not None:
            props["fill-opacity"] = fill_opacity
        feats.append({
            "type": "Feature",
            "properties": props,
            "geometry": {"type": "Polygon", "coordinates": [cell_polygon(cx, cy, size)]},
        })
    return {
        "type": "FeatureCollection",
        "name": name,
        "properties": {
            "generator": "wardriving-server GET /grid.geojson",
            "cell_size_m": DEFAULT_CELL_SIZE_M,
            "grid_ref_lat": GRID_REF_LAT,
            "legend": {str(k): {"name": STATUS_NAME[k], "color": STATUS_COLOR[k]} for k in STATUS_NAME},
        },
        "features": feats,
    }


class Hub:
    """Fan-out of live events to connected WebSocket clients.

    Producers (ingest thread, REST /api/report) call `publish()`, which puts a
    JSON payload onto every connected client's `queue.Queue`. Each WebSocket
    connection coroutine drains *its own* queue and sends from its event loop.
    This avoids any cross-thread socket writes (the websockets lib requires
    send/recv on the owning loop).
    """

    def __init__(self):
        self._clients: dict = {}  # websocket -> queue.Queue
        self._batches: dict = {}  # websocket -> list of pre-serialised payloads
        self._lock = threading.Lock()
        # SECURITY-2026-11-13 (unbounded fan-out DoS): every connected client
        # used to get an UNLIMITED queue.Queue that only it drains. A client
        # that connects and never reads grew server memory linearly with every
        # observation forever, and connection count was uncapped. All three
        # bounds are env knobs; healthy clients never see a drop (they drain
        # their queue continuously).
        self.queue_max = int(os.environ.get("WARD_WS_QUEUE_MAX", "1024"))
        self.batch_max = int(os.environ.get("WARD_WS_BATCH_MAX", "512"))
        self.max_clients = int(os.environ.get("WARD_WS_MAX_CLIENTS", "256"))

    def add(self, ws, batch: bool = False) -> bool:
        """Register a client socket. Returns False when the connection cap is
        reached (the handler then closes the socket). Caller-owned (ws, q)
        tuples from the observer tests bypass the cap."""
        import queue

        # Accept either a socket (we own its queue) or a (socket, queue) pair
        # the caller owns (observer direction tests inject their own queue).
        owned = not (isinstance(ws, tuple) and len(ws) == 2)
        if owned:
            q = queue.Queue(maxsize=self.queue_max)
        else:
            ws, q = ws
        with self._lock:
            if owned and len(self._clients) >= self.max_clients:
                return False
            self._clients[ws] = q
            if batch:
                self._batches[ws] = []
        return True

    def remove(self, ws):
        with self._lock:
            self._clients.pop(ws, None)
            self._batches.pop(ws, None)

    def publish(self, event: dict):
        payload = json.dumps(event)
        with self._lock:
            # One serialisation for every client (unchanged), then either queue
            # it (legacy client) or append it to that client's batch buffer.
            # P6: batching turns a burst into ONE frame per tick instead of one
            # frame per event per client, which is the fan-out cost at scale.
            for ws, q in self._clients.items():
                buf = self._batches.get(ws)
                if buf is None:
                    # Bounded queue (SECURITY-2026-11-13): a stalled client
                    # must not grow memory without limit. Drop the OLDEST
                    # undelivered event so a reconnecting-but-healthy client
                    # keeps the freshest live stream (last-mile dots matter
                    # more than the ones it already missed).
                    try:
                        q.put_nowait(payload)
                    except queue.Full:
                        with contextlib.suppress(queue.Empty):
                            q.get_nowait()
                        with contextlib.suppress(queue.Full):
                            q.put_nowait(payload)
                else:
                    buf.append(payload)
                    if len(buf) > self.batch_max:
                        del buf[:len(buf) - self.batch_max]

    def flush_batch(self, ws):
        """Return one frame holding every event buffered for `ws`, or None.

        The events are already valid JSON objects, so the frame is assembled by
        joining them — no re-serialisation of the individual events.
        """
        with self._lock:
            buf = self._batches.get(ws)
            if not buf:
                return None
            self._batches[ws] = []
        return '{"type":"batch","events":[' + ",".join(buf) + "]}"

    def drain(self, ws):
        """Non-blocking pop of one queued payload for `ws` (called by its own loop)."""
        import queue

        q = self._clients.get(ws)
        if q is None:
            return None
        try:
            return q.get_nowait()
        except queue.Empty:
            return None


class RecordingSink:
    """Bridge from the ingest thread to the CoverageEngine + hub.

    The ingest worker calls `on_observation(obs)`; we write it to the DB via
    the CoverageEngine and fan it out to WebSocket clients so RF-originated
    observations also appear live. `on_node(node)` records mesh node identity
    + last-seen so the client can render node positions with online/offline.
    """

    def __init__(self, db, coverage: CoverageEngine, hub: Hub, heard_delay_ms: int = 0,
                 known_wardriver=None):
        self.db = db
        self.coverage = coverage
        self.hub = hub
        # Write-through invalidation for the /api/grid hot cache. Set by
        # create_app after the cache exists; None in tests/fakes (no cache).
        # Every stored observation flips this so the next /api/grid poll
        # rebuilds from disk — no age-window staleness.
        self.hot_cache = None
        # callable(node_num) -> bool: True when this node has posted src='app'
        # (a wardriving client). Wired by create_app from its
        # _node_reported_wardriver cache; None disables the foreign-telemetry
        # gate (tests/fakes). See on_observation.
        self.known_wardriver = known_wardriver
        # Internet-pairing gate (Gregory 2026-12-01): PairCache shared with
        # /api/report. A legacy-contract ('0') mesh survey reply paints only
        # when the client also reported the same event over the internet;
        # v2-guid replies are internet-backed by construction. Set by
        # create_app; None disables the gate (tests/fakes).
        self.pair = None
        self.noise_hook = None   # set to noise_sampler.note_rssi when available
        # TEST KNOB (WARD_HEARD_DELAY_MS): hold the server-confirm ("heard") WS
        # push for RF observations by N ms so a wardriver can observe the DOT
        # lifecycle gray -> cyan (node ack) -> green (server RF confirm) with a
        # long, visible cyan phase. 0 = off (immediate push). The observation is
        # still recorded and the grid still updates immediately — ONLY the live
        # WS confirmation the client uses for green is delayed.
        self.heard_delay_ms = int(heard_delay_ms or 0)

    def on_observation(self, obs: dict, record_only: bool = False) -> int:
        # FOREIGN-TELEMETRY GATE (Gregory 2026-12-01: "foreign node telemetry is
        # not reliable — disable that mechanism to populate the cells"). The
        # replay path has enforced this since 2026-10-27 ("Foreign RF gate":
        # only a node that has posted src='app' once counts as a client); the
        # LIVE path contradicted it, shading cells from any stranger's
        # POSITION_APP broadcast the ear heard. Store the row (node pill +
        # co-travel history need it) but never let it paint a cell. A node
        # becomes paint-eligible on its first src='app' report (the app's own
        # GPS-locked report); its mesh replies ride TEXT_MESSAGE_APP and are
        # untouched.
        if (not record_only and obs.get("src") == "rf"
                and obs.get("portnum") == "POSITION_APP"
                and self.known_wardriver is not None
                and not self.known_wardriver(obs.get("actor_node"))):
            record_only = True
        # INTERNET-PAIRING GATE (Gregory 2026-12-01): a legacy-contract mesh
        # survey reply (coords on air, anyone with the channel key can fake it)
        # paints a cell ONLY when the client also reported the same event over
        # the internet. Unpaired rows are stored record-only; the client's
        # /api/report repairs and paints them when the second leg lands (the
        # pair is symmetric — see pairing.PairCache). v2-guid rows are
        # internet-backed by construction (survey_paired=1 from ingest) and
        # pass untouched.
        if (self.pair is not None and obs.get("src") == "rf"
                and obs.get("survey_contract") == "0"):
            if self.pair.paired(obs.get("actor_node"), obs.get("ts") or 0,
                                obs.get("lat"), obs.get("lon")):
                obs["survey_paired"] = 1
            else:
                obs["survey_paired"] = 0
                record_only = True
        if self.noise_hook and obs.get("src") == "rf" and obs.get("rssi") is not None:
            with contextlib.suppress(Exception):
                self.noise_hook(obs["rssi"])
        status = self.coverage.add_observation(obs, record_only=record_only)
        if status is None:
            # Re-delivery of an RF event already stored (radio buffer replay on
            # reconnect / relay copy). Nothing changed: no cell update, no live
            # event — publishing one would draw a duplicate dot for a single
            # reception.
            return status
        # Write-through (Option B): a stored observation changes the grid —
        # invalidate the in-memory /api/grid copy so the next poll rebuilds
        # from disk and sees the fresh row immediately.
        if self.hot_cache is not None:
            self.hot_cache.invalidate()
        if record_only:
            return status
        evt = {"type": "heard", "obs": obs, "status": status}
        # TEST: delay ONLY the RF server-confirm push (the dot's green trigger).
        if self.heard_delay_ms > 0 and obs.get("src") == "rf":
            _evt, _actor, _dl = evt, obs.get("actor_node"), self.heard_delay_ms

            def _release(_evt=_evt, _actor=_actor, _dl=_dl):
                log.info("TEST: released delayed RF confirm after %d ms (actor=%s) -> dot may green", _dl, _actor)
                self.hub.publish(_evt)
            threading.Timer(self.heard_delay_ms / 1000.0, _release).start()
        else:
            self.hub.publish(evt)
        return status

    def cell_has_proven(self, lat: float, lon: float) -> bool:
        """Delegate: is the grid cell containing (lat, lon) already proven (green)?"""
        return self.coverage.cell_has_proven(lat, lon)

    def on_node(self, node: dict) -> None:
        self.db.upsert_node(node)
        self.hub.publish({"type": "node", "node": node})

    def on_node_metrics(self, node_num: int, metrics: dict, source: str = "rf") -> None:
        """Store a DeviceMetrics sample (chUtil/airUtilTx/battery) and publish it live."""
        if not metrics:
            return
        try:
            self.db.add_node_metrics(int(node_num), metrics, source=source)
        except Exception:
            log.exception("node metrics write failed")
            return
        self.hub.publish({"type": "node_metrics", "node_num": int(node_num),
                          "metrics": metrics, "source": source})

    def on_server_ack(self, obs: dict) -> None:
        """Publish a WS 'server_ack' event: the server -- via its RF ear -- affirmed
        a report (green-forming), which is the unofficial-named server ACK the client
        uses to promote the matching ack/source dot to green.

        ``obs`` carries actor_node (the reporting node), listener_node (the ear node)
        and pkt_id (the mesh packet id == the client's dot ackId) so the client can
        green the EXACT dot that produced the packet without guessing by cell.
        """
        if not obs or not obs.get("listener_node"):
            return
        evt = {"type": "server_ack", "obs": obs}
        self.hub.publish(evt)


# F10 (2026-12-26): CSP report-only policy for the public PWA + API.
# Report-only until a clean report window proves nothing breaks; then flip
# to Content-Security-Policy. Shape follows the real asset setup: pages
# carry inline scripts/styles, maplibre needs blob: workers, and direct-http
# bases discover a ws:// port via /api/health, so connect-src allows ws/wss.
_CSP_REPORT_ONLY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "connect-src 'self' ws: wss:; "
    "worker-src 'self' blob:; "
    "font-src 'self' data:; "
    "manifest-src 'self'; "
    "base-uri 'self'; form-action 'self'; frame-ancestors 'none'; "
    "report-uri /api/csp-report"
)


def create_app(db_path: str | None = None, ingest_mode: str | None = None, port_device: str | None = None) -> Flask:
    db_path = db_path or os.environ.get("WARD_DB", "./wardriving.db")
    ingest_mode = ingest_mode or os.environ.get("WARD_INGEST_MODE", "sim")
    port_device = port_device or os.environ.get("WARD_INGEST_PORT", "/dev/ttyUSB0")

    db = DB(db_path)
    # lifecycle tuning from env (WARD_HYSTERESIS, WARD_RETENTION_HOURS,
    # WARD_PROVEN_RETENTION_HOURS)
    hysteresis = int(os.environ.get("WARD_HYSTERESIS", "3"))
    retention_hours = float(os.environ.get("WARD_RETENTION_HOURS", "24"))
    proven_hours = float(os.environ.get("WARD_PROVEN_RETENTION_HOURS", "0") or 0) or retention_hours * 7.0
    coverage = CoverageEngine(db, hysteresis=hysteresis, retention_hours=retention_hours,
                              proven_retention_hours=proven_hours)
    hub = Hub()
    heard_delay_ms = int(os.environ.get("WARD_HEARD_DELAY_MS", "0") or 0)
    # Bench ladder (2026-10-06): stagger the per-tier live pushes so every
    # status is observable on ONE happy path — cyan (client) immediate, teal/
    # yellow (observer) at WARD_OBS_PUSH_DELAY_MS, green (server) via
    # WARD_HEARD_DELAY_MS. Both default 0 (real-world behaviour, no delay).
    obs_push_delay_ms = int(os.environ.get("WARD_OBS_PUSH_DELAY_MS", "0") or 0)
    # KNOWN-WARDRIVER gate for hear-as-observer (2026-11-21): a node that has
    # posted src='app' at least once has opted into wardriving. Positive-only
    # cache — a stranger that joins must flip on its FIRST report, so negatives
    # always re-check the DB; positives never expire. Since 2026-12-01 this same
    # truth also gates the LIVE cell write (foreign-telemetry gate, Gregory).
    _wardriver_seen: set[int] = set()

    def _node_reported_wardriver(node) -> bool:
        try:
            n = int(node)
        except (TypeError, ValueError):
            return False
        if n in _wardriver_seen:
            return True
        try:
            with db.conn() as c:
                ok = c.execute(
                    "SELECT 1 FROM observations WHERE src='app' AND actor_node=?"
                    " LIMIT 1", (n,)).fetchone() is not None
        except Exception:
            return False
        if ok:
            _wardriver_seen.add(n)
        return ok

    sink = RecordingSink(db, coverage, hub, heard_delay_ms=heard_delay_ms,
                         known_wardriver=_node_reported_wardriver)
    # Write-through hot cache (Option B): wire the /api/grid cache into the
    # sink so every stored observation invalidates it. The cache is created
    # below (line ~800); this forward-references it via a closure-safe setter.
    # (hot_cache is defined later in create_app; assign after it exists.)
    _sink_ref = sink
    # Internet-pairing gate cache (Gregory 2026-12-01): shared by the mesh leg
    # (RecordingSink.on_observation) and the internet leg (/api/report).
    from .pairing import PairCache
    sink.pair = PairCache(db)
    if not sink.pair.enabled():
        log.info("internet-pairing gate: OFF (WARD_PAIR_WINDOW_S=0 — legacy paint-on-air)")

    if heard_delay_ms > 0:
        log.info("TEST: delaying RF server-confirm (heard) WS push by %d ms — dot will hold cyan until then", heard_delay_ms)
    # Tapback emoji reactions (server-side toggle; disable with WARD_TAPBACK=off).
    from . import metrics as _metrics
    from . import tapback as _tapback
    log.info("tapback emoji reactions: %s (WARD_TAPBACK=%s; ✅ first-in-cell / 👍 subsequent; tx gap %.1fs, resp delay %.1fs)",
             "ON" if _tapback.enabled() else "OFF", os.environ.get("WARD_TAPBACK", "<default on>"),
             _tapback.tx_gap_s(), _tapback.response_delay_s())

    # Tracerouter: uses the live serial interface when present (sim mode -> None).
    tracerouters = {"iface": None}   # populated by the ingest worker

    def get_iface():
        return tracerouters.get("iface")

    # Utilization gate for Tapback throttling (spec R11 / O4): resolve the EAR's
    # own chUtil from the latest SELF DeviceMetrics we stored (heard telemetry).
    # Unknown until the radio reports; the gate fails OPEN meanwhile.
    def _util_provider():
        try:
            iface = get_iface()
            info = getattr(iface, "myInfo", None)
            num = int(info.my_node_num) if info is not None else None
            if num is not None:
                m = db.latest_node_metrics(num)
                if m and m.get("channel_util") is not None:
                    return m["channel_util"]
        except Exception:
            log.debug("channel-utilization probe failed", exc_info=True)
        return None
    _metrics.set_utilization_provider(_util_provider)

    cooldown_ms = int(os.environ.get("WARD_TRACEROUTE_COOLDOWN_MS", "30000"))
    from .traceroute import Tracerouter
    tracerouter = Tracerouter(iface_provider=get_iface, cooldown_ms=cooldown_ms)

    app = Flask(__name__)
    # P4: process role — "data" (ingest+WS+waitress, owns writes),
    # "web" (gunicorn read-only tier, served heavy GETs via tailscale serve),
    # "all" (single process, the pre-P4 topology; default).
    role = os.environ.get("WARD_ROLE", "all")
    app.config["WARD_ROLE"] = role
    app.config["SECRET_KEY"] = os.environ.get("WARD_SECRET") or secrets.token_hex(16)
    # SECURITY-2026-11-13 (unbounded request bodies): cap every request body —
    # Werkzeug answers 413 above it. The largest legitimate bodies are region
    # boundary GeoJSON imports (MB scale); reports are bytes, and APKs never
    # travel over HTTP into the server. Default 8 MiB, env-overridable.
    app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("WARD_MAX_BODY_BYTES", "8388608"))
    # API key for write endpoints; disabled (empty) when WARD_AUTH=off.
    api_key = "" if os.environ.get("WARD_AUTH", "").lower() == "off" else (
        os.environ.get("WARD_SECRET") or ""
    )

    # ── response cache (write-invalidated) ────────────────────────────
    # The heavy JSON endpoints (grid / nodes / *.geojson) are CPU-bound:
    # SQLite read + polygon math + json.dumps. N polling clients would
    # otherwise rebuild byte-identical bodies N times on one core. Share one
    # build per data change instead (see jsoncache.py).
    cache = JsonCache()
    # t_54c99f51 stale-while-revalidate: a generation/TTL miss with a body at
    # most WARD_STALE_MAX_S old is served immediately as X-Cache: STALE while
    # ONE background rebuild per key runs (>= WARD_REBUILD_MIN_INTERVAL_S
    # apart). Without this, /api/grid replay rebuilds (10-17 s) block the
    # request path straight through client timeouts.
    def _stale_max_s() -> float:
        # per-call env read, mirroring _env_ttl(): tests monkeypatch the env
        try:
            return float(os.environ.get("WARD_STALE_MAX_S", "120"))
        except ValueError:
            return 120.0

    from .jsoncache import StaleRebuilder
    try:
        _rebuild_min = float(os.environ.get("WARD_REBUILD_MIN_INTERVAL_S", "5"))
    except ValueError:
        _rebuild_min = 5.0
    rebuilder = StaleRebuilder(_rebuild_min)

    # ── hot cache for dot/cell views (G3-G4) ─────────────────────────
    # In-memory SQLite with last N days of dots for fast /api/grid queries.
    # Replaces the old grid_replay() O(N) Python scan with SQL views.
    hot_cache_days = int(os.environ.get("WARD_HOT_CACHE_DAYS", "7"))
    hot_cache_min_refresh = float(os.environ.get("WARD_HOT_CACHE_MIN_REFRESH_S", "5"))
    hot_cache = HotCache(db_path or os.environ.get("WARD_DB", "wardriving.db"),
                         days=hot_cache_days, db=db,
                         min_refresh_interval_s=hot_cache_min_refresh)
    hot_cache.refresh()
    app.config["HOT_CACHE"] = hot_cache
    # Wire write-through: every stored observation invalidates the cache.
    _sink_ref.hot_cache = hot_cache

    def _json_cached(endpoint: str, build, ttl_s: float | None = None,
                     swr_max_s: float | None = None) -> Response:
        """Serve a heavy JSON endpoint cache-first, stale-while-revalidate.

        ``build()`` returns ``(body: str, mimetype: str)`` and runs only when
        no usable entry exists. The key is the endpoint plus the FULL query
        string, so filtered / parameterised variants never collide; an entry
        expires when the DB write generation changes (data can't be stale) or
        the TTL elapses. On expiry: if a body younger than WARD_STALE_MAX_S
        exists it is served NOW (X-Cache: STALE) and ``build()`` reruns on a
        background thread; otherwise (cold cache / beyond the ceiling) the
        caller waits through the build. ``build()`` may therefore run OFF the
        request thread — it must capture everything from request.args before
        wrapping (the Flask request proxy is unbound off-thread).
        ``X-Cache: HIT|MISS|STALE`` makes the behaviour curl-decidable.
        """
        key = (endpoint, request.full_path)
        gen = db.generation()
        hit = cache.get(key, gen, ttl_s)
        if hit is not None:
            body, mimetype = hit
            state = "HIT"
        else:
            eff_ttl = cache.ttl_s if ttl_s is None else ttl_s
            swr_max = _stale_max_s() if swr_max_s is None else swr_max_s
            stale = cache.get_stale(key, swr_max) if eff_ttl > 0 else None
            if stale is not None:
                def _rebuild():
                    # gen read BEFORE the build: any write during the slow
                    # replay re-invalidates these bytes rather than stamping
                    # them current (same guarantee as the inline path).
                    g = db.generation()
                    fresh = build()
                    cache.put(key, g, fresh)
                rebuilder.try_start(key, _rebuild)
                body, mimetype = stale
                state = "STALE"
            else:
                body, mimetype = build()
                cache.put(key, gen, (body, mimetype))
                state = "MISS"
        resp = Response(body, mimetype=mimetype)
        resp.headers["X-Cache"] = state
        resp.headers["Vary"] = "Accept-Encoding"
        return resp

    def _client_ok(provided: str) -> bool:
        """Auth check that accepts EITHER the admin WARD_SECRET or any
        registered app-client secret (constant-time). Returns True/False."""
        if not api_key:            # auth disabled
            return True
        if not provided:
            return False
        if hmac.compare_digest(api_key, provided):
            return True
        return db.client_by_secret(provided) is not None

    def _require_client():
        """Flask helper: returns an error response or None if authorized."""
        if _client_ok(request.headers.get("X-API-Key", "")):
            return None
        return jsonify({"ok": False, "error": "unauthorized"}), 401

    # Rate limiting for write/auth endpoints (configurable via env).
    from .ratelimit import RateLimiter

    limiter = RateLimiter(
        per_minute=int(os.environ.get("WARD_RATE_LIMIT_PER_MIN", "1200")),
        burst=int(os.environ.get("WARD_RATE_BURST", "100")),
    )

    def _rate_limited() -> tuple | None:
        """Return a 429 response if the calling key/IP is over its budget."""
        key = request.headers.get("X-API-Key", "")
        ip = request.headers.get("X-Forwarded-For", request.remote_addr or "")
        if limiter.allow(key, ip):
            return None
        resp = jsonify({"ok": False, "error": "rate_limited"})
        resp.status_code = 429
        resp.headers["Retry-After"] = str(limiter.retry_after(key, ip))
        return resp

    def _require_write():
        """Combine auth + rate-limit for mutating endpoints."""
        resp = _require_client()
        if resp:
            return resp
        return _rate_limited()

    # Optional read-auth: when WARD_AUTH_READ=1, even GET endpoints require a
    # valid key (default off: reads open on the tailnet). For public deployments.
    read_auth = os.environ.get("WARD_AUTH_READ", "").lower() in ("1", "true", "on", "yes")

    @app.before_request
    def _gate_reads():
        if read_auth and request.method == "GET" and not _client_ok(request.headers.get("X-API-Key", "")):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        return None

    @app.after_request
    def _served_by(resp):
        """P4: mark which tier served this request so edge routing is curl-decidable."""
        resp.headers.setdefault("X-Served-By", role)
        return resp

    @app.after_request
    def _gzip_response(resp):
        """gzip text/JSON bodies when the client offers it.

        JSON compresses ~5-8x and is most of the client's bytes. Skip
        ``direct_passthrough`` (Flask's send_file) — those already carry an ETag
        and answer conditional requests with a cheap 304, which beats
        re-encoding them on every hit.
        """
        if resp.direct_passthrough or resp.status_code >= 300:
            return resp
        if "gzip" not in request.headers.get("Accept-Encoding", "").lower():
            return resp
        if resp.headers.get("Content-Encoding"):
            return resp
        ctype = resp.mimetype or ""
        if not (ctype.startswith("application/json") or ctype == "application/geo+json"
                or ctype.startswith("text/") or "javascript" in ctype):
            return resp
        data = resp.get_data()
        if len(data) < 512:
            return resp
        resp.set_data(gzip.compress(data, 6))
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Vary"] = "Accept-Encoding"
        return resp

    @app.after_request
    def _security_headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        # F10 (2026-12-26): HSTS + CSP report-only. Browsers ignore HSTS on
        # plain-http responses, so setting it unconditionally is safe behind
        # the TLS-terminating funnel. No preload flag — that is a one-way
        # commitment we are not making. CSP stays report-only until a clean
        # report window proves nothing breaks, then flips to enforcing.
        resp.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
        resp.headers.setdefault("Content-Security-Policy-Report-Only", _CSP_REPORT_ONLY)
        if request.path.startswith("/api/"):
            resp.headers.setdefault("Cache-Control", "no-store")
        return resp

    # ── Static landing page (public: learn + live coverage map) ─────
    @app.get("/")
    def index():
        return app.send_static_file("landing.html")

    # ── Live status page (ops view, moved from / to /status/) ────────
    @app.get("/status/")
    def status_page():
        return app.send_static_file("index.html")

    # ── PWA client (served from static/client) ───────────────────────
    @app.get("/client/")
    def client():
        return app.send_static_file("client/index.html")

    @app.get("/client/version.json")
    def client_version_manifest():
        """Release manifest for the in-app updater.

        Cache-Control: no-store — a cached manifest would pin a phone to an old
        build forever, which defeats the entire point of the version check.
        """
        try:
            resp = app.send_static_file("client/version.json")
        except Exception:
            return jsonify({"error": "no manifest"}), 404
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        return resp

    @app.get("/client/wardriving-native-latest.apk")
    def client_latest_apk():
        """Stable URL that always serves the newest native APK.

        Resolves through version.json (the single source of truth the in-app
        updater also reads), so the "latest" link can never drift from the
        release the app is told to install. no-store: a cached 20 MB APK under a
        stable name would silently pin a phone to an old build.
        """
        try:
            manifest = json.loads((pathlib.Path(app.static_folder) / "client" / "version.json").read_text())
            name = pathlib.PurePosixPath(manifest["url"]).name
        except Exception:
            return jsonify({"error": "no release manifest"}), 404
        resp = app.send_static_file(f"client/{name}")
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        resp.headers["Content-Type"] = "application/vnd.android.package-archive"
        resp.headers["Content-Disposition"] = f'attachment; filename="{name}"'
        return resp

    @app.get("/app.apk")
    def app_apk():
        """Public short download link — same bytes as /client/wardriving-native-latest.apk.

        Resolves through version.json exactly like client_latest_apk(), so this
        short URL can never drift from the signed release the in-app updater
        installs. no-store + explicit APK mimetype (approved 2026-10-29).
        """
        return client_latest_apk()

    @app.get("/client/<path:filename>")
    def client_files(filename):
        return app.send_static_file(f"client/{filename}")

    # ── REST ─────────────────────────────────────────────────────────
    @app.get("/api/health")
    def health():
        now = time.time()
        # light liveness probe: a failed quick SELECT means the DB is wedged.
        db_ok = False
        obs = nodes = cells = None
        rng = {"mn": 0, "mx": 0}
        try:
            with db.conn() as c:
                c.execute("SELECT 1").fetchone()
                obs = c.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
                nodes = c.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
                rng = c.execute(
                    "SELECT COALESCE(MIN(ts),0) mn, COALESCE(MAX(ts),0) mx FROM observations"
                ).fetchone()
            db_ok = True
        except Exception:
            log.exception("health db probe failed")
        # Option B: grid_cells is retired; the served grid is derived from
        # observations by the hot cache. Report the cached cell count when
        # available (keeps the health payload's shape).
        # HANG FIX (2026-12-06): query_cells() can trigger a full ~30k-row
        # cache rebuild (4-6s at prod scale). It MUST NOT run inside db.conn()
        # — that holds db._lock for the whole scan, and health is polled every
        # 15s by every client's version chip, so concurrent polls all block on
        # the lock until the 8 waitress threads saturate and the TCP accept
        # queue (backlog 1024) overflows → the server looks hung and new
        # connections (iOS /api/hello) time out. The cache uses its OWN sqlite
        # connection (WAL-safe concurrent read), so querying it AFTER the
        # db.conn() block closes needs no db._lock and can't stall other
        # requests. (The refresh itself is still serialized by the cache's own
        # _lock, which is correct — only ONE rebuild runs at a time.)
        _hc = app.config.get("HOT_CACHE")
        cells = _peek_grid_count(_hc)
        # Ingest watchdog state (single-process + web-only tiers both expose it;
        # the P4 web tier has no ingest worker → null).
        _ext = app.extensions.get("wardriving") if app.extensions else None
        ing = _ext.get("ingest") if isinstance(_ext, dict) else None
        watchdog = None
        if ing is not None and callable(getattr(ing, "watchdog_snapshot", None)):
            try:
                watchdog = ing.watchdog_snapshot()
            except Exception:
                log.exception("health watchdog probe failed")
        return jsonify({
            "ok": True,
            # Client UIs (iOS/Android/PWA 'srv …' chip) render this verbatim —
            # serve the bare release, never the raw describe stamp (Gregory
            # 2026-11-30: 'srv 0.3.1' over 'srv server-0.3.1-4-g79b3699').
            # promote.sh stamps bare tags, so bare WARD_VERSION and
            # SERVER_RELEASE agree on prod; SERVER_RELEASE is the dynamic
            # derivation and wins (dev trees: live truth).
            "version": SERVER_RELEASE,
            # F3 trim (2026-12-26): role + db path were server-internal
            # fingerprinting material — dropped from the public payload.
            # ws_port STAYS: it is the functional WS-discovery field for
            # direct http bases, read by web app.js:578, Android
            # LiveFeedGate.kt:88 and iOS SurveyController.swift:2563.
            "ingest_mode": ingest_mode,
            "db_ok": db_ok,
            "uptime_s": int(now - _START_TIME),
            "counts": {"observations": obs, "nodes": nodes, "grid_cells": cells},
            "obs_ts": {"min": rng["mn"], "max": rng["mx"]},
            "ws_port": int(os.environ.get("WARD_WS_PORT", "8001")),
            "ts": int(now),
            "traceroute": bool(tracerouters.get("iface")),
            "watchdog": watchdog,
        })

    node_online_secs = int(os.environ.get("WARD_NODE_ONLINE_SECS", "7200"))  # Meshtastic 2h

    @app.get("/api/hello")
    def hello():
        """Public region handshake (multi-region P1): WHICH server is this?

        Discovery primitive for client onboarding: a client that picked region
        ``BUF`` from the directory calls this on the server it is about to use
        and verifies identity + grid parameters BEFORE registering. Grid param
        mismatch must be refused by the client: cell keys are only comparable
        when both sides share cell_size + GRID_REF_LAT (see coverage.py).
        Region identity ladder: env override, else first regions row that
        declares a code (admin IATA identity), else nulls (unconfigured server).
        """
        region_code = (os.environ.get("WARD_REGION_CODE") or "").strip() or None
        region_name = (os.environ.get("WARD_REGION_NAME") or "").strip() or None
        try:
            lat = float(os.environ.get("WARD_REGION_LAT", "") or "")
            lon = float(os.environ.get("WARD_REGION_LON", "") or "")
        except ValueError:
            lat = lon = None
        if region_code is None or region_name is None or lat is None:
            for r in db.list_regions():
                if r["code"]:
                    region_code = region_code or r["code"]
                    region_name = region_name or r["name"]
                    if lat is None and r["min_lat"] is not None:
                        lat = (r["min_lat"] + r["max_lat"]) / 2.0
                        lon = (r["min_lon"] + r["max_lon"]) / 2.0
                    break
        mode = (os.environ.get("WARD_REGISTER_MODE", "open") or "open").strip().lower()
        return jsonify({
            "ok": True,
            "region_code": region_code,
            "region_name": region_name,
            "lat": lat, "lon": lon,
            "version": SERVER_RELEASE,
            "cell_size": DEFAULT_CELL_SIZE_M,
            "grid_ref_lat": GRID_REF_LAT,
            "registration": "invite" if mode == "invite" else "open",
        })

    @app.get("/api/servers")
    def servers_directory():
        """Public server directory (multi-region P1): where can people play?

        Serves the directory file (default: the repo-shipped
        ``static/servers.json``; ``WARD_SERVERS_FILE`` overrides — that file is
        what future directory-repo PRs touch). Entries need at least an IATA
        code + https url; anything else is a config bug, skip it loudly rather
        than hand a client a dead tile.
        """
        path = pathlib.Path(os.environ.get("WARD_SERVERS_FILE")
                            or (pathlib.Path(app.static_folder) / "servers.json"))
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            return jsonify({"ok": False, "error": "no_directory"}), 404
        except (ValueError, OSError):
            log.exception("directory file unreadable: %s", path)
            return jsonify({"ok": False, "error": "directory_unreadable"}), 500
        out = []
        for s in data.get("servers", []):
            url = str(s.get("url") or "").rstrip("/")
            if not s.get("iata") or not url.startswith("https://"):
                log.warning("directory: skipping invalid entry %r", s)
                continue
            s = dict(s)
            s["url"] = url
            out.append(s)
        return jsonify({"ok": True, "updated": data.get("updated"), "servers": out})

    @app.get("/directory")
    def directory_page():
        return app.send_static_file("directory.html")

    # ── Route planner web app (cell-collection loops) ──────────────────
    # Deterministic optimizer port (wardriving/routeplanner.py): plan a loop
    # origin -> destination -> origin that surveys the most UNCOLLECTED grid
    # cells within a configurable %% budget over the ideal round trip.
    from . import routeplanner as _routeplanner

    @app.get("/plan/")
    def plan_page():
        return app.send_static_file("plan.html")

    @app.post("/api/route/plan")
    def route_plan_submit():
        """Queue a route plan; 202 + job_id, poll GET /api/route/plan/<job_id>.

        Public and compute-only like /api/grid: the only side effects are disk
        caches. The OSRM base and geocoder are FIXED server-side (no
        user-controlled URLs — no SSRF surface); a single PlanJobs worker
        paces external calls, and the queue is capped (429 at capacity)."""
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "bad_json"}), 400
        origin = str(data.get("origin") or "").strip()
        destination = str(data.get("destination") or "").strip()
        if not origin or not destination or len(origin) > 200 or len(destination) > 200:
            return jsonify({"ok": False, "error": "bad_params",
                            "message": "origin and destination required (<=200 chars)"}), 400
        try:
            budget_pct = float(data.get("budget_pct", 10))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "bad_budget",
                            "message": "budget_pct must be a number 0..50"}), 400
        if not (0.0 <= budget_pct <= 50.0):
            return jsonify({"ok": False, "error": "bad_budget",
                            "message": "budget_pct must be 0..50"}), 400
        jobs = app.extensions["wardriving"]["plan_jobs"]
        try:
            job_id, deduped = jobs.submit({"origin": origin,
                                           "destination": destination,
                                           "budget_pct": budget_pct})
        except _routeplanner.QueueFull:
            return jsonify({"ok": False, "error": "queue_full",
                            "message": "planner busy — try again shortly"}), 429
        return jsonify({"ok": True, "job_id": job_id, "state": "queued",
                        "deduped": deduped}), 202

    @app.get("/api/route/plan/<job_id>")
    def route_plan_status(job_id):
        jobs = app.extensions["wardriving"]["plan_jobs"]
        j = jobs.get(job_id)
        if j is None:
            return jsonify({"ok": False, "error": "unknown_job"}), 404
        return jsonify(j)

    @app.post("/api/client-debug")
    def client_debug():
        """Insecure dev-only: receive client-side diagnostics (radio connect,
        frames, my_info decode) and surface them in the server log so a
        browser console that can't be read headlessly still yields evidence.
        Bound payload, no secrets, never stored — logged, then dropped.

        SECURITY-2026-11-13 hardening: the endpoint is unauthenticated, so it
        is now rate-limited (log-flood DoS was free before), and event/msg
        have control characters stripped BEFORE logging — a hostile client
        used to forge arbitrary multi-line journal entries (log injection)."""
        rl = _rate_limited()
        if rl:
            return rl
        try:
            d = request.get_json(force=True, silent=True) or {}
            ev = re.sub(r"[\x00-\x1f\x7f]", " ", str(d.get("event") or ""))[:80]
            msg = re.sub(r"[\x00-\x1f\x7f]", " ", str(d.get("msg") or ""))[:400]
            if ev and ev.lower() == "init":
                log.info("CLIENT-DEBUG init %s", msg)
            elif ev:
                log.info("CLIENT-DEBUG %s: %s", ev, msg)
            return jsonify({"ok": True})
        except Exception:
            return jsonify({"ok": False}), 400

    @app.post("/api/csp-report")
    def csp_report():
        """CSP report-only violation collector (F10, 2026-12-26).

        House pattern from /api/client-debug: unauthenticated but
        rate-limited (log-flood DoS is never free), body bounded to 8 KB
        (real reports are tiny), control characters stripped BEFORE
        logging (log-injection guard), logged then dropped — never stored.
        The enforce-flip decision reads these logs after a clean window.
        """
        rl = _rate_limited()
        if rl:
            return rl
        if (request.content_length or 0) > 8192:
            return jsonify({"ok": False, "error": "body_too_large"}), 413
        try:
            d = json.loads(request.get_data(as_text=True) or "{}")
            csp = d.get("csp-report") or {}

            def _clean(v, n):
                return re.sub(r"[\x00-\x1f\x7f]", " ", str(v or ""))[:n]

            log.info(
                "CSP-REPORT doc=%s blocked=%s directive=%s",
                _clean(csp.get("document-uri"), 200),
                _clean(csp.get("blocked-uri"), 200),
                _clean(csp.get("violated-directive") or csp.get("effective-directive"), 100),
            )
            return "", 204
        except Exception:
            return jsonify({"ok": False, "error": "bad_report"}), 400

    @app.get("/api/nodes")
    def nodes():
        """Known mesh nodes with a position, each annotated online/offline.

        Online per Meshtastic logic (NodeDB `NUM_ONLINE_SECS` = 2h): a node is
        online iff now - last_seen < WARD_NODE_ONLINE_SECS. Nodes without a GPS
        position are omitted (no doxxing / nothing to plot).
        """
        def _build():
            now_ms = int(time.time() * 1000)
            online_cutoff = now_ms - node_online_secs * 1000
            rows = db.nodes(limit=400)
            metrics = db.latest_metrics_all()
            # t_f5a36802: online must reflect POSITION freshness, not radio
            # liveness. last_seen comes from firmware last_heard (ANY packet),
            # so a node with a dead GPS feed but a live radio stayed green.
            # We now gate on the latest position OBSERVATION for the actor;
            # last_seen is still reported (radio_seen) for transparency.
            pos_ts = db.latest_pos_ts_all()
            out = []
            for r in rows:
                d = dict(r)
                # skip nodes with no position
                if d.get("last_lat") is None or d.get("last_lon") is None:
                    continue
                nn = int(d.get("node_num") or 0)
                m = metrics.get(nn)
                if m:
                    d["channel_util"] = m.get("channel_util")
                    d["air_util_tx"] = m.get("air_util_tx")
                    d["battery_level"] = m.get("battery_level")
                    d["metrics_ts"] = m.get("ts")
                ts = d.get("last_seen") or 0
                # online = a POSITION fix within the window (obs-fresh), not a
                # packet within the window. Radio heard but no fresh position
                # => offline for coverage purposes (the d63a bug).
                pts = pos_ts.get(nn)
                d["pos_age_s"] = max(0, (now_ms - pts) // 1000) if pts else None
                d["online"] = pts is not None and pts > online_cutoff
                d["radio_seen_online"] = ts > online_cutoff  # any-packet liveness
                d["online_secs"] = node_online_secs
                d["age_s"] = max(0, (now_ms - ts) // 1000) if ts else None
                out.append(d)
            out.sort(key=lambda x: (not x["online"], x.get("pos_age_s") or x.get("age_s") or 0))
            # P5 step 1: compact separators. Byte-identical JSON semantics;
            # only the ", " / ": " whitespace goes away (~10% of a row array).
            return json.dumps(out, separators=(",", ":")), "application/json"

        # Short TTL: `online`/`age_s` are wall-clock derived, so a cached body
        # must not outlive the freshness the 30 s poller expects.
        nodes_ttl = cache.ttl_s if cache.ttl_s <= 5.0 else 5.0
        # STALE ceiling here is TIGHT (5 s, not WARD_STALE_MAX_S): the body
        # embeds wall-clock online/age fields recomputed only at build time,
        # and the rebuild is milliseconds — 120 s of stale `age_s` under write
        # churn would outlive the 30 s poll freshness contract (§ test_nodes_*).
        return _json_cached("api/nodes", _build, ttl_s=nodes_ttl, swr_max_s=5.0)

    @app.get("/api/topology")
    def topology():
        """Mesh topology for repeater-coverage + neighbor lines (F11/round-4).

        Returns every node with a position, every node-to-node "heard" link
        (listener heard actor) with count/strength, and — when ?node= is given —
        the grid cells that node's transmissions were heard in (its coverage
        footprint). ?cell_size= sets the coverage footprint cell size.
        """
        from .community import compute_topology
        node = request.args.get("node", type=_parse_node_id)
        cell_size = request.args.get("cell_size", type=float) or 300.0
        if not math.isfinite(cell_size):  # SECURITY 2026-12-08 (SEC-12 family):
            cell_size = 300.0             # nan is truthy and slips past `or 300.0`
        return jsonify(compute_topology(db, node=node, cell_size=cell_size))

    @app.get("/api/regions")
    def regions():
        """List coverage regions with their bounding boxes + cell counts."""
        # HANG FIX (2026-12-06): query_cells() can trigger a full cache rebuild
        # (seconds). Compute it ONCE, OUTSIDE db.conn() — it returns the global
        # derived cell count regardless of region, so calling it per-region
        # inside the loop was both redundant AND holding db._lock across the
        # rebuild (the accept-queue-saturation hang; see /api/health note).
        _hc = app.config.get("HOT_CACHE")
        global_cell_count = _peek_grid_count(_hc)
        out = []
        with db.conn() as c:
            for r in db.list_regions():
                d = dict(r)
                d.pop("boundary_json", None)   # bulky; served separately
                # Option B: grid_cells retired — region cell counts come from
                # the hot cache's derived cells (region scoping is a grid_replay
                # concern; the cache serves the global count here).
                d["cell_count"] = global_cell_count
                d["has_boundary"] = db.get_boundary(d["id"]) is not None
                out.append(d)
        return jsonify(out)

    @app.get("/api/regions/<int:region_id>/boundary")
    def region_boundary(region_id):
        """GeoJSON boundary of a region (F7) — Feature or FeatureCollection."""
        if not _int64_ok(region_id):  # SECURITY 2026-12-08 (SEC-19): <int:> accepts
            return jsonify({"ok": False, "error": "no_boundary"}), 404  # 23-digit ids; the bind overflows -> 500
        g = db.get_boundary(region_id)
        if g is None:
            return jsonify({"ok": False, "error": "no_boundary"}), 404
        return jsonify(g)

    @app.put("/api/regions/<int:region_id>/boundary")
    def set_region_boundary(region_id):
        """Import a GeoJSON boundary for a region (F7). Admin/client key."""
        resp = _require_write()
        if resp:
            return resp
        # SECURITY 2026-12-08 (SEC-19): out-of-int64 path id -> clean 404, not a bind OverflowError 500.
        if not _int64_ok(region_id) or db.get_region(region_id) is None:
            return jsonify({"ok": False, "error": "no_such_region"}), 404
        g = request.get_json(force=True, silent=True)
        ok_shape = isinstance(g, dict) and (
            g.get("type") in ("Feature", "FeatureCollection", "Polygon", "MultiPolygon")
        )
        if not ok_shape:
            return jsonify({"ok": False, "error": "bad_geojson",
                            "message": "body must be GeoJSON (Polygon/Feature/FeatureCollection)"}), 400
        db.set_boundary(region_id, g)
        return jsonify({"ok": True, "region_id": region_id})

    @app.delete("/api/regions/<int:region_id>/boundary")
    def clear_region_boundary(region_id):
        resp = _require_write()
        if resp:
            return resp
        if not _int64_ok(region_id):  # SECURITY 2026-12-08 (SEC-19)
            return jsonify({"ok": False}), 404
        ok = db.set_boundary(region_id, None)
        return jsonify({"ok": ok}), (200 if ok else 404)

    @app.get("/api/ladder")
    def ladder_meta():
        """Active coverage-ladder order (WARD_LADDER) for the client.

        green_top (default) -> GREEN on top; teal_top (bench) -> TEAL on top.
        Returns {name, order, green_set} so the client ranks/colours cells with
        the SAME order the server promotes with.
        """
        from . import ladder as _ladder
        return jsonify(_ladder.as_payload())

    @app.get("/api/grid")
    def grid():
        """Coverage grid with server-side filters (F4).

        ?region= scope by region · ?at= history replay as-of ts
        ?size=100|300  cell size in metres (detailed/simplified modes)
        ?actor=        only observations from one actor node
        ?since=        only observations after ts (ms)
        ?status=       comma list of COV statuses to keep (e.g. 1,5)
        ?minq=         minimum quality 0-3
        ?min_samples=  only cells with at least this many samples (effective coverage)
        ?consumed_hops= only evidence that CONSUMED at most this many relays on
                       the way to its listener (0 = direct only). NULL hops
                       (unknown) always pass; a ceiling filters out
                       far-relayed evidence. Named for the column's meaning —
                       consumed hops, not the packet's hop budget.
                       (t_fe41818e, MeshMonitor parity.)
        """
        region = request.args.get("region", type=int)
        at = request.args.get("at", type=int)
        size = request.args.get("size", type=float)
        actor = request.args.get("actor")
        since = request.args.get("since", type=int)
        consumed_hops = request.args.get("consumed_hops", type=int)

        # Validate filter inputs BEFORE doing any work so a bad param is a clean
        # JSON 400, never a bare HTML 500 (which breaks the client's r.json()).
        if actor:
            try:
                actor = int(actor, 16)
            except ValueError:
                return jsonify({"ok": False, "error": "bad_actor",
                                "message": f"actor must be hex: {actor!r}"}), 400
            # SECURITY 2026-12-08 (SEC-12 family): decimal digits are valid hex
            # too — a 23-digit "decimal" actor parses fine and then overflows the
            # SQLite int64 bind (500). Node ids are uint32 anyway.
            if not 0 <= actor <= _NODE_ID_MAX:
                return jsonify({"ok": False, "error": "bad_actor",
                                "message": f"actor must fit a node id (0..{_NODE_ID_MAX})"}), 400
        # SECURITY 2026-12-08 (SEC-12 family): out-of-int64 magnitudes pass
        # type=int parsing and then explode the SQLite parameter bind (500).
        for _nm, _v in (("region", region), ("at", at), ("since", since)):
            if _v is not None and not _int64_ok(_v):
                return jsonify({"ok": False, "error": f"bad_{_nm}",
                                "message": f"{_nm} must fit int64"}), 400
        if size is not None and size not in (100.0, 300.0):
            return jsonify({"ok": False, "error": "bad_size",
                            "message": "size must be 100 or 300"}), 400
        if consumed_hops is not None and not (0 <= consumed_hops <= 7):
            return jsonify({"ok": False, "error": "bad_consumed_hops",
                            "message": "consumed_hops must be 0..7 (0 = direct only)"}), 400

        # SWR (t_54c99f51): every request-arg read happens HERE, before the
        # closure. _build may run on a background rebuild thread where the
        # Flask request proxy is unbound — a request.* inside it would raise.
        status_filter = request.args.get("status", "")
        minq = request.args.get("minq", type=int)
        min_samples = request.args.get("min_samples", type=int)

        def _build():
            # Option B (2026-12-04): the hot cache is the fast served path for
            # the default live view. Queries the cache can't mirror fall back to
            # grid_replay(): region bbox scoping, non-300m cell sizes, and
            # observer mode (the SQL path mirrors the core ladder but not the
            # recon/observer TEAL/YELLOW promotion machinery). (The cache loads
            # ALL observations, so ?at=/?since= playback still works — those are
            # ts filters applied at query time.)
            from . import observer as _observer
            cache = app.config.get("HOT_CACHE")
            use_cache = False
            if cache is not None and not _observer.enabled():
                if cache.needs_refresh():
                    cache.refresh()
                # Region scoping needs bbox math the cache doesn't carry;
                # non-300m sizes key different cells. Both fall back to replay.
                # DOT-SOURCED CELLS (2026-12-07): the cache mirrors ward_dots;
                # actor/consumed_hops are observation-only concepts the dot
                # archive carries neither of — those queries fall back too.
                use_cache = (region is None
                             and actor is None
                             and consumed_hops is None
                             and (size is None or size == 300.0))

            if use_cache:
                cells = cache.query_cells(at_ms=at, since_ms=since,
                                          actor=actor,
                                          consumed_hops=consumed_hops)
            else:
                cells = coverage.grid_replay(
                    at_ms=at,
                    cell_size=size,
                    actor=actor,
                    since_ms=since,
                    region_id=region,
                    consumed_hops=consumed_hops,
                )
            
            cells = _filter_cells(
                cells,
                status_filter=status_filter,
                minq=minq,
                min_samples=min_samples,
            )
            # P5 step 2: drop keys already equal to the client's default, then
            # P5 step 1: compact separators (see nodes() above).
            cells = _trim_grid_defaults(cells)
            return json.dumps(cells, separators=(",", ":")), "application/json"

        # ETag/304 (t_4665d77a): the version is the DB write generation plus
        # the exact query string (since=/size=/filters scope the body). When
        # the generation is unchanged the served bytes cannot have changed
        # for that query, so a matching If-None-Match earns a 304 — the
        # client's delta poll becomes a headers-only round trip. Opacity
        # decays with wall-clock on the server, so a 304 keeps the client's
        # last copy slightly stale by design; the periodic FULL backstop
        # (client, no If-None-Match) re-bases decay + aged-out cells.
        _etag = f'"grid-{db.generation()}-{hashlib.sha1(request.full_path.encode()).hexdigest()[:16]}"'
        _inm = request.headers.get("If-None-Match", "")
        if _inm and _etag in (t.strip() for t in _inm.split(",")) or _inm.strip() == "*":
            resp = Response(status=304)
            resp.headers["ETag"] = _etag
            return resp
        resp = _json_cached("api/grid", _build)
        resp.headers["ETag"] = _etag
        return resp

    @app.get("/api/grid/cell")
    def grid_cell():
        """Winning observation for one cell (cell-click popup).

        ?x=&y=  grid cell coords · ?size=100|300
        ?consumed_hops=  ceiling over relays used to reach the listener — the
                        popup must mirror a filtered map (t_fe41818e).
        Returns {status, status_name, sample_count, first_ts, last_ts,
        winning:{ts,src,actor_node,long_name,short_name,listener_node,rssi,snr,
        hops,relay_node,dist_m,portnum,manual_position}}. For a red (DROP) cell
        rssi/snr are null.
        """
        try:
            cx = int(request.args.get("x"))
            cy = int(request.args.get("y"))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "bad_coords"}), 400
        size = request.args.get("size", type=float) or None
        if size is not None and size not in (100.0, 300.0):
            return jsonify({"ok": False, "error": "bad_size"}), 400
        consumed_hops = request.args.get("consumed_hops", type=int)
        if consumed_hops is not None and not (0 <= consumed_hops <= 7):
            return jsonify({"ok": False, "error": "bad_consumed_hops",
                            "message": "consumed_hops must be 0..7 (0 = direct only)"}), 400
        d = coverage.cell_detail(cx, cy, size, consumed_hops=consumed_hops)
        if d is None:
            return jsonify({"ok": True, "cell_x": cx, "cell_y": cy,
                            "status": None, "details": None})
        return jsonify(d)

    def _grid_params():
        """Parse + validate the shared grid request params.

        Returns ``(params, None)`` or ``(None, error_response)``. Validation
        happens BEFORE any work and BEFORE the cache, so a bad param is always a
        clean JSON 400 and never a cached body. Shared by /grid.geojson and
        /map/<name>.geojson so the two routes cannot drift.
        """
        region = request.args.get("region", type=int)
        at = request.args.get("at", type=int)
        size = request.args.get("size", type=float)
        actor = request.args.get("actor")
        since = request.args.get("since", type=int)

        if actor:
            try:
                actor = int(actor, 16)
            except ValueError:
                return None, (jsonify({"ok": False, "error": "bad_actor",
                                       "message": f"actor must be hex: {actor!r}"}), 400)
            # SECURITY 2026-12-08 (SEC-12 family): decimal digits are valid hex
            # too — cap to the uint32 node-id space before the bind overflows (500).
            if not 0 <= actor <= _NODE_ID_MAX:
                return None, (jsonify({"ok": False, "error": "bad_actor",
                                       "message": f"actor must fit a node id (0..{_NODE_ID_MAX})"}), 400)
        # SECURITY 2026-12-08 (SEC-12 family): region/at/since must fit int64
        # (out-of-range magnitudes pass type=int, then OverflowError on the bind).
        for _nm, _v in (("region", region), ("at", at), ("since", since)):
            if _v is not None and not _int64_ok(_v):
                return None, (jsonify({"ok": False, "error": f"bad_{_nm}",
                                       "message": f"{_nm} must fit int64"}), 400)
        if size is not None and size not in (100.0, 300.0):
            return None, (jsonify({"ok": False, "error": "bad_size",
                                   "message": "size must be 100 or 300"}), 400)

        alpha_raw = request.args.get("alpha")
        if alpha_raw is None:
            alpha = 1.0
        else:
            try:
                alpha = float(alpha_raw)
            except (TypeError, ValueError):
                alpha = None
            # reject non-numeric / non-finite (nan, inf) as a clean JSON 400
            if alpha is None or alpha != alpha or alpha in (float("inf"), float("-inf")):
                return None, (jsonify({"ok": False, "error": "bad_alpha",
                                       "message": f"alpha must be a float 0..1: {alpha_raw!r}"}), 400)

        fill_opacity_raw = request.args.get("fill_opacity")
        fill_opacity = None
        if fill_opacity_raw is not None:
            try:
                fill_opacity = float(fill_opacity_raw)
            except (TypeError, ValueError):
                fill_opacity = None
            if fill_opacity is None or fill_opacity != fill_opacity or fill_opacity in (float("inf"), float("-inf")):
                return None, (jsonify({"ok": False, "error": "bad_fill_opacity",
                                       "message": f"fill_opacity must be a float 0..1: {fill_opacity_raw!r}"}), 400)
            fill_opacity = max(0.0, min(1.0, fill_opacity))

        return {
            "region": region, "at": at, "size": size, "actor": actor,
            "since": since, "alpha": alpha, "fill_opacity": fill_opacity,
            "name": request.args.get("name"),
            "status": request.args.get("status", ""),
            "minq": request.args.get("minq", type=int),
            "min_samples": request.args.get("min_samples", type=int),
        }, None

    def _grid_build(name_default: str, p: dict) -> dict:
        """Build the grid FeatureCollection for validated params ``p``."""
        # Single classifier (2026-10-15): always replay. The default view is the
        # top-rung summary of contained fine cells — the materialized table is not
        # a render path any more.
        cells = coverage.grid_replay(
            at_ms=p["at"], cell_size=p["size"], actor=p["actor"],
            since_ms=p["since"], region_id=p.get("region"))
        cells = _filter_cells(cells, status_filter=p["status"], minq=p["minq"],
                              min_samples=p["min_samples"])
        return cells_to_featurecollection(
            cells, name=p["name"] or name_default, alpha=p["alpha"],
            fill_opacity=p["fill_opacity"])

    def _grid_geojson_response(endpoint: str, name_default: str, no_store: bool = False):
        """Validated, cached ``application/geo+json`` response for the grid routes."""
        p, err = _grid_params()
        if err:
            return err

        def _build():
            return json.dumps(_grid_build(name_default, p)), "application/geo+json"

        resp = _json_cached(endpoint, _build)
        if no_store:
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/grid.geojson")
    def grid_geojson():
        """Live coverage grid as a GeoJSON FeatureCollection.

        Serves the exact shape the official Meshtastic app imports as a network
        map layer (docs/geojson/README.md) — geometry from the authoritative
        300 m cell grid (coverage.cell_polygon) and the app.js status palette.
        Accepts the same cheap filters as /api/grid: ?region= ?at= ?size=100|300
        ?actor= ?since= ?status= ?minq= ?min_samples=. Content-Type is
        application/geo+json because the phone app type-sniffs the URL.

        ?alpha=0..1 (default 1.0) bakes opacity into each feature's `color` as
        8-digit #RRGGBBAA; ?fill_opacity=0..1 adds a per-feature `fill-opacity`
        (the simplestyle key the official Android app reads — the right lever to
        make a sparse live grid legible). Both opt-in; defaults change nothing.
        """
        return _grid_geojson_response("grid.geojson", "wardriving-coverage")

    @app.get("/map/<path:filename>")
    def map_layer(filename):
        """Public, always-live map layer for the phone apps (Meshtastic network layer).

        Any ``*.geojson`` name is served, regenerated from the CURRENT grid on
        every request — near-real-time by construction (no stale snapshot file to
        keep in sync) — with ``Cache-Control: no-store`` so the phone re-fetches
        instead of reusing a cached copy. The FeatureCollection ``name`` defaults
        to the file's stem, and every /grid.geojson parameter applies, so the
        legible variant is simply::

            https://<host>/map/grid.geojson?fill_opacity=0.9

        Add it in the Meshtastic app as a *network layer* (URL must end .geojson;
        a query string is fine — the app classifies by URL path).
        """
        if not filename.lower().endswith(".geojson"):
            return jsonify({"ok": False, "error": "not_geojson",
                            "message": f"only .geojson is served here: {filename!r}"}), 404
        return _grid_geojson_response(
            f"map:{filename}",
            filename.rsplit(".", 1)[0] or "wardriving-coverage",
            no_store=True,
        )

    @app.get("/api/observations")
    def observations():
        # SECURITY 2026-12-08 (SEC-12 family): junk crashed int() (500) and
        # negatives passed the cap through — SQLite LIMIT -1 means UNLIMITED
        # (full-history read). Closed range [1..2000]; junk -> clean 400.
        try:
            limit = int(request.args.get("limit", 200))
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "bad_limit",
                            "message": "limit must be an integer"}), 400
        limit = min(max(limit, 1), 2000)
        actor = request.args.get("actor")
        consumed_hops = request.args.get("consumed_hops", type=int)
        if consumed_hops is not None and not (0 <= consumed_hops <= 7):
            return jsonify({"ok": False, "error": "bad_consumed_hops",
                            "message": "consumed_hops must be 0..7 (0 = direct only)"}), 400
        q = "SELECT * FROM observations"
        params: list = []
        if actor:
            _act_parsed = _parse_node_id(actor)
            if _act_parsed is None:
                return jsonify({"ok": False, "error": "bad_node",
                                "message": "actor must be an int, 0x/!hex, or hex string"}), 400
            q += " WHERE actor_node=?"
            params.append(_act_parsed)
        if consumed_hops is not None:
            q += (" WHERE " if not params else " AND ")
            # NULL hops (unknown) always pass the ceiling (t_fe41818e).
            q += "hops IS NULL OR hops <= ?"
            params.append(consumed_hops)
        q += " ORDER BY ts DESC LIMIT ?"
        params.append(limit)
        with db.conn() as c:
            rows = c.execute(q, params).fetchall()
        # SEC 2026-12-25 (t_f7a3006e): anon_token is session-correlation
        # privacy metadata, not a transmit payload - it stays in the DB for
        # owner-side correlation but must never be readable from a public
        # data-browser response. This is the only SELECT * -> jsonify path;
        # /api/grid/cell serializes an explicit field list and
        # /api/observations.csv a fixed column list (both already token-free).
        # Pinned by tests/test_api.py::test_observations_endpoint_strips_anon_token.
        return jsonify([{k: v for k, v in dict(r).items() if k != "anon_token"}
                    for r in rows])

    @app.get("/api/stats")
    def stats():
        from .stats import compute_stats

        def _build():
            # HANG FIX (2026-12-06): query_cells() can trigger a full cache
            # rebuild (seconds) — compute it OUTSIDE db.conn() so the rebuild
            # never holds db._lock (accept-queue-saturation hang; see
            # /api/health note).
            _hc = app.config.get("HOT_CACHE")
            grid_count = _peek_grid_count(_hc)
            with db.conn() as c:
                rows = [dict(r) for r in c.execute("SELECT * FROM observations").fetchall()]
                # Option B: grid_cells retired — the served grid is derived from
                # observations by the hot cache (grid_count computed above).
                node_count = c.execute("SELECT count(*) n FROM nodes").fetchone()["n"]
                meta = c.execute(
                    "SELECT COUNT(*) n, COALESCE(MIN(ts),0) mn, COALESCE(MAX(ts),0) mx FROM observations"
                ).fetchone()
            out = compute_stats(rows, grid_count, node_count)
            # retention carve-out: how much history we hold + age
            out["db_obs_count"] = meta["n"]
            out["oldest_ts"] = meta["mn"]
            out["newest_ts"] = meta["mx"]
            out["retention_hours"] = retention_hours
            out["proven_retention_hours"] = coverage.proven_retention_hours
            # Content-identical to jsonify's DefaultJSONProvider output
            # (sorted keys, compact separators); verified byte-equal on a live
            # prod copy except jsonify's trailing "\n" — invisible to parsers.
            # (perf review 2026-12-09, re-port of 3614b8f onto the Option-B
            # handler shape.)
            return json.dumps(out, sort_keys=True,
                              separators=(",", ":")), "application/json"

        # Generation-keyed cache (perf review 2026-12-02, re-cut on current
        # main 2026-12-09): compute_stats is purely data-derived (no
        # wall-clock fields — verified in stats.py), yet every anonymous hit
        # paid a FULL observations scan (~31k rows; 0.8-1.2 s uncontended,
        # 3.2-4.2 s under load, measured 2026-12-09) for a 367-byte answer.
        # Params mirror /api/nodes: tight TTL + tight STALE ceiling so
        # counters stay within the poll freshness contract under write churn.
        stats_ttl = cache.ttl_s if cache.ttl_s <= 5.0 else 5.0
        return _json_cached("api/stats", _build, ttl_s=stats_ttl, swr_max_s=5.0)

    @app.get("/api/rides")
    def rides():
        """Ride list. REQUIRES a narrowing filter (_bulk_read_filter):
        actor=<node> and/or days=1..365 / since / until (ms) — unfiltered
        bulk dumps are hard-rejected (sec review 2026-12-25, t_f0154bfd,
        Gregory: "hard reject"). The filter is pushed into the observation
        scan; the most recent _RIDES_CAP dynamic rides are kept. Named
        rides are auth-created and few: window-filtered by start_ts when
        placeable (NULL start_ts stays included) and EXCLUDED when an actor
        filter is present — owner is a name string, not a node id, so named
        rides cannot be matched to an actor."""
        from .stats import bucket_rides
        clause, fparams, parsed, ferr = _bulk_read_filter(request.args)
        if ferr:
            return jsonify({"ok": False, **ferr}), 400
        with db.conn() as c:
            rows = [dict(r) for r in c.execute(
                f"SELECT actor_node, ts FROM observations WHERE {clause} "
                "ORDER BY ts ASC", fparams).fetchall()]
        dynamic = bucket_rides(rows)[-_RIDES_CAP:]
        # merge in persistent named rides (marked as such)
        named = []
        for r in db.rides_crud():
            if not r["name"] or parsed["actor"] is not None:
                continue
            st = r["start_ts"]
            if st is not None:
                if parsed["since"] is not None and st < parsed["since"]:
                    continue
                if parsed["until"] is not None and st > parsed["until"]:
                    continue
            n = dict(r)
            n["named"] = True
            n["dynamic"] = False
            named.append(n)
        for d in dynamic:
            d["named"] = False
            d["dynamic"] = True
        return jsonify(named + dynamic)

    @app.post("/api/rides")
    def create_ride():
        """Create a named ride (auth; admin or client key)."""
        resp = _require_write()
        if resp:
            return resp
        data = request.get_json(force=True, silent=True) or {}
        # SECURITY 2026-12-08: out-of-int64 start_ts exploded the bind (500,
        # SEC-20); name/owner stored verbatim at 100 KB (SEC-21) — capped here.
        name = str(data.get("name") or "ride-" + secrets.token_hex(2)).strip()[:128]
        start_ts = data.get("start_ts")
        if start_ts not in (None, "") and not _finite_in(start_ts, _INT64_MIN, _INT64_MAX):
            return jsonify({"ok": False, "error": "bad_start_ts",
                            "message": "start_ts must fit int64"}), 400
        owner = data.get("owner")
        owner = str(owner)[:64] if owner is not None else None
        r = db.create_ride(name, start_ts=start_ts, owner=owner)
        return jsonify(r), 201 if r.get("id") else 200

    @app.post("/api/rides/<int:ride_id>/end")
    def end_ride(ride_id):
        resp = _require_write()
        if resp:
            return resp
        # SECURITY 2026-12-08 (SEC-19/SEC-20): huge path id or end_ts used to
        # reach the SQLite bind as an OverflowError (500).
        if not _int64_ok(ride_id):
            return jsonify({"ok": False, "error": "not_found_or_closed"}), 404
        data = request.get_json(force=True, silent=True) or {}
        end_ts = data.get("end_ts") or int(time.time() * 1000)
        if not _finite_in(end_ts, _INT64_MIN, _INT64_MAX):
            return jsonify({"ok": False, "error": "bad_end_ts",
                            "message": "end_ts must fit int64"}), 400
        if db.end_ride(ride_id, end_ts=end_ts):
            return jsonify({"ok": True, "id": ride_id, "end_ts": end_ts})
        return jsonify({"ok": False, "error": "not_found_or_closed"}), 404

    @app.get("/api/rides/<int:ride_id>/stats")
    def ride_stats(ride_id):
        """Per-ride analytics: obs count, distinct actors, cells hit, max rssi,
        bidir count, approx distance (haversine over actor positions)."""
        # SECURITY 2026-12-08 (SEC-19): <int:> accepts 23-digit ids and the
        # get_ride bind overflows (500). A huge id cannot exist — answer with
        # the same shape a miss answers with.
        if not _int64_ok(ride_id):
            return jsonify({"ok": True, "id": ride_id, "name": None, "count": 0})
        ride = db.get_ride(ride_id) if ride_id else None
        ride = dict(ride) if ride else None
        if ride_id and ride is None:
            return jsonify({"ok": True, "id": ride_id, "name": None, "count": 0})
        if ride:
            base = "SELECT * FROM observations WHERE ts BETWEEN ? AND ?"
            params = (ride["start_ts"], ride["end_ts"] or int(time.time() * 1000))
        else:
            base = "SELECT * FROM observations"
            params = ()
        with db.conn() as c:
            rows = [dict(r) for r in c.execute(base, params).fetchall()]
        if not rows:
            return jsonify({"ok": True, "id": ride_id, "name": (ride or {}).get("name"), "count": 0})
        from math import dist
        actors = {r["actor_node"] for r in rows if r["actor_node"] is not None}
        cells = {(r["lat"], r["lon"]) for r in rows if r.get("lat") is not None}
        rssis = [r["rssi"] for r in rows if r.get("rssi") is not None]
        bidir = sum(1 for r in rows if r.get("observer_role") in ("recon", "observer") or r.get("src") == "rf")
        distance = 0.0
        pts = sorted(((r["lat"], r["lon"]) for r in rows if r.get("lat") is not None),
                     key=lambda p: (p[0], p[1]))
        if len(pts) > 1:
            for (a1, b1), (a2, b2) in itertools.pairwise(pts):
                distance += dist((a1, b1), (a2, b2)) * 111_320  # ~deg->m
        return jsonify({
            "ok": True,
            "id": ride_id,
            "name": (ride or {}).get("name"),
            "start_ts": (ride or {}).get("start_ts"),
            "end_ts": (ride or {}).get("end_ts"),
            "count": len(rows),
            "distinct_actors": len(actors),
            "cells_hit": len(cells),
            "avg_rssi": round(sum(rssis) / len(rssis), 1) if rssis else None,
            "bidir_observations": bidir,
            "approx_distance_m": round(distance),
        })

    @app.get("/api/gaps")
    def gaps():
        """Inferred dead-zone (coverage gap) segments between fixes.

        MeshMonitor gap rule (kanban t_2b477a4d; pure logic in gaps.py): a gap
        fires between two consecutive fixes of ONE actor when dt > 2.5x the
        actor's fix cadence AND dt > 60 s AND dt <= 1800 s AND the sender
        moved >= 200 m. Cadence = median consecutive-fix dt (floored at
        10 s), overridable via ?cadence=<seconds>. Response: {ride_id, actor,
        cadence_s: {actor: sec}, actors: [{actor_node, fixes, cadence_s,
        gaps: [{from_lat, from_lon, from_ts, to_lat, to_lon, to_ts, dt_s,
        dist_m, missing_est}]}]}.

        Query paths (exactly one required):
          ?ride=<int>   a NAMED ride: its observations are those tagged
                        ride_id=<id> OR inside the ride's [start_ts,
                        end_ts|now] window (the same window rule
                        /api/rides/<id>/stats uses). Unknown ride -> 404.
          ?actor=<node>&from=<ms>&to=<ms>
                        fallback for the NULL-ride_id reality (DEV-db check
                        2026-12-24: 0/134 observations carry ride_id and the
                        rides table is empty): one actor's fixes, optional
                        unix-MS window (the unit of observations.ts per the
                        db.py schema comment). The PWA uses THIS path — it has
                        no ride id to pass (Rides UI removed 2026-10-18).

        Read endpoint: same auth posture as the sibling GET /api/rides* reads —
        open by default, gated only by the global WARD_AUTH_READ hook.
        """
        from .gaps import compute_gaps
        ride_raw = request.args.get("ride")
        actor_raw = request.args.get("actor")
        if (ride_raw is None) == (actor_raw is None):
            return jsonify({"ok": False, "error": "need_ride_or_actor",
                            "message": "pass ?ride=<id> or ?actor=<node>"}), 400
        ride_id = actor = None
        q = "SELECT ts, actor_node, lat, lon FROM observations"
        params: list = []
        if ride_raw is not None:
            try:
                ride_id = int(ride_raw)
            except ValueError:
                return jsonify({"ok": False, "error": "bad_ride_id",
                                "message": "ride must be an integer"}), 400
            ride = db.get_ride(ride_id)
            if ride is None:
                return jsonify({"ok": False, "error": "no_such_ride"}), 404
            q += " WHERE ride_id=? OR ts BETWEEN ? AND ?"
            params += [ride_id, ride["start_ts"],
                       ride["end_ts"] or int(time.time() * 1000)]
        else:
            actor = _parse_node_id(actor_raw)
            if actor is None:
                return jsonify({"ok": False, "error": "bad_node",
                                "message": "actor must be an int, 0x/!hex, or hex string"}), 400
            q += " WHERE actor_node=?"
            params.append(actor)
            for key, op in (("from", ">="), ("to", "<=")):
                v = request.args.get(key)
                if v is None:
                    continue
                try:
                    params.append(int(v))
                except ValueError:
                    return jsonify({"ok": False, "error": f"bad_{key}",
                                    "message": f"{key} must be an integer unix-ms timestamp"}), 400
                q += f" AND ts {op} ?"
        cadence_s = None
        cad_raw = request.args.get("cadence")
        if cad_raw is not None:
            try:
                cadence_s = float(cad_raw)
            except ValueError:
                cadence_s = None
            if cadence_s is None or not cadence_s > 0 or math.isinf(cadence_s):
                return jsonify({"ok": False, "error": "bad_cadence",
                                "message": "cadence must be a positive number of seconds"}), 400
        with db.conn() as c:
            rows = [dict(r) for r in c.execute(q, params).fetchall()]
        out = compute_gaps(rows, cadence_s=cadence_s)
        out["ride_id"] = ride_id
        out["actor"] = actor
        return jsonify(out)

    @app.get("/api/observations.csv")
    def observations_csv():
        """CSV export. REQUIRES a narrowing filter (_bulk_read_filter) —
        unfiltered full-history dumps are hard-rejected (sec review
        2026-12-25, t_f0154bfd, Gregory: "hard reject"). Exports the most
        recent _CSV_CAP rows of the filtered set, chronological order
        preserved (X-Rows-Truncated: 1 when the cap bit). Fixed column
        list: anon_token is never exported (sec fix 25f5551)."""
        import csv
        import io
        clause, fparams, _parsed, ferr = _bulk_read_filter(request.args)
        if ferr:
            return jsonify({"ok": False, **ferr}), 400
        with db.conn() as c:
            rows = c.execute(
                f"SELECT * FROM observations WHERE {clause} "
                f"ORDER BY ts DESC LIMIT {_CSV_CAP + 1}", fparams).fetchall()
        truncated = len(rows) > _CSV_CAP
        rows = list(reversed(rows[:_CSV_CAP]))
        out = io.StringIO()
        cols = ["id", "ts", "src", "app_id", "actor_node", "listener_node",
                "lat", "lon", "alt", "rssi", "snr", "hops", "portnum", "ride_id",
                "antenna"]
        w = csv.DictWriter(out, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(dict(r))
        resp = app.response_class(out.getvalue(), mimetype="text/csv")
        resp.headers["Content-Disposition"] = "attachment; filename=observations.csv"
        if truncated:
            resp.headers["X-Rows-Truncated"] = "1"
        return resp

    @app.post("/api/sim/run")
    def sim_run():
        """Trigger an in-process urban-simulation run that persists observations.

        Auth-protected like other write endpoints. Body may specify drivers/
        seconds; defaults to a quick 60s demo. Returns counts + status so the
        client can update the map immediately.
        """
        # Admin-only: only the admin WARD_SECRET may generate fake/simulated
        # data — a registered client key is NOT enough. Mirrors /api/admin/*.
        if api_key and not hmac.compare_digest(api_key, request.headers.get("X-API-Key", "")):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        resp = _rate_limited()
        if resp:
            return resp
        data = request.get_json(force=True, silent=True) or {}
        drivers = int(data.get("drivers", 7))
        seconds = int(data.get("seconds", 60))
        seed = data.get("seed") or 42

        from .simulator import UrbanSimulator

        sink = app.extensions["wardriving"]["sink"]
        count = {"n": 0}

        class CountingSink:
            def on_observation(self, obs):
                count["n"] += 1
                sink.on_observation(obs)   # persist + fan out live
        sim = UrbanSimulator(CountingSink(), n_drivers=drivers, seed=seed,
                             tick_s=2.0, emit_interval_s=5.0)
        sim.run(seconds, tick_s=2.0)
        return jsonify({"ok": True, "observations": count["n"]})

    @app.get("/api/traceroute")
    def traceroute():
        """Run a Meshtastic traceroute to a node and return the route + SNRs.

        Auth-protected. Applies Meshtastic's rate-limiter (30s cooldown,
        single in-flight, invalid/self checks). body ?node=<decimal|hex>.
        """
        resp = _require_write()
        if resp:
            return resp
        raw = request.args.get("node")
        try:
            node = int(raw, 0) if raw else 0
        except ValueError:
            return jsonify({"ok": False, "error": "bad_node", "message": "node must be an int"}), 400
        result = tracerouter.trace(node)
        code = 200 if result.get("ok") else 403 if result.get("error") == "cooldown" else 200
        return jsonify(result), code

    # ── line-of-sight terrain tool (F1) ────────────────────────────────
    from .los import LOSService
    los_service = LOSService()

    # ── coverage raster tiles (F8) ────────────────────────────────────
    from .tiles import TileRenderer
    tile_renderer = TileRenderer(db, coverage)

    # ── wardriving session slots (F10) ─────────────────────────────────
    from .sessions import SessionManager
    sessions = SessionManager(db, max_slots=int(os.environ.get("WARD_SESSION_SLOTS", "0")))

    @app.post("/api/sessions/start")
    def session_start():
        """Start (or resume) a wardriving session. Body: {name?, ride_id?}."""
        resp = _require_write()
        if resp:
            return resp
        data = request.get_json(force=True, silent=True) or {}
        # SECURITY 2026-12-08 (SEC-21): 100 KB X-Client-Id / name values were
        # stored verbatim (ward_sessions bloat) — capped at the edge. Registered
        # cids are 8 hex chars, so honest traffic is untouched.
        cid = str(request.headers.get("X-Client-Id") or data.get("client_id") or "anonymous")[:64]
        raw_name = data.get("name")
        name = str(raw_name)[:64] if raw_name is not None else None
        result = sessions.start(cid, name=name, ride_id=data.get("ride_id"))
        code = 200 if result.get("ok") else 429
        return jsonify(result), code

    @app.post("/api/sessions/end")
    def session_end():
        resp = _require_write()
        if resp:
            return resp
        data = request.get_json(force=True, silent=True) or {}
        # SECURITY 2026-12-08 (SEC-21): same cap as the start path.
        cid = str(request.headers.get("X-Client-Id") or data.get("client_id") or "anonymous")[:64]
        ok = sessions.end(cid)
        return jsonify({"ok": ok}), (200 if ok else 404)

    @app.get("/api/sessions")
    def session_list():
        """Currently-active wardriving sessions + slot capacity."""
        return jsonify({"ok": True, "active": sessions.list_active(),
                        "max_slots": sessions.max_slots})

    # ---- client dot archive (2026-11-25 dot-sync design D1/D6) ----------------
    # Additive API: clients push every painted session dot (positions, ACKs,
    # and foreign "Intercept" hears the RF ear never catches — the server only
    # paints purple cells because clients report them). Idempotent per
    # (client_id, dot_id); the per-dot acks are what clients trim their local
    # offline spools on. Legacy clients never call it; nothing here changes
    # api/report, api/grid, api/nodes or sessions.
    from .dots import DotArchive, clamp_server_rungs
    dots_archive = DotArchive(db)
    # v2 GUID survey registry (board t_db1a19b3): the ONLY place a mesh guid is
    # ever joined to a position — populated exclusively by internet-side calls
    # (/api/dots with guid). The mesh ingest reads it to resolve `2|guid`
    # reports; nothing on the RF path writes it.
    from .guids import GuidRegistry, is_guid as _is_guid_v2
    guid_registry = GuidRegistry(db)

    @app.post("/api/dots")
    def dots_ingest():
        """Batch ingest client session dots. Body {session?, dots:[...]};
        per-dot acks in the response. Rate-limited with other writes."""
        resp = _require_write()
        if resp:
            return resp
        data = request.get_json(force=True, silent=True) or {}
        # SECURITY 2026-12-08 (SEC-21): 100 KB X-Client-Id values were stored
        # verbatim in ward_dots/ward_guids — capped at the edge (registered
        # cids are 8 hex chars, so honest traffic is untouched).
        cid = str(request.headers.get("X-Client-Id") or data.get("client_id") or "anonymous")[:64]
        raw = data.get("dots")
        if not isinstance(raw, list) or not raw:
            return jsonify({"ok": False, "error": "dots[] required"}), 400
        if len(raw) > 1000:
            return jsonify({"ok": False, "error": "batch max 1000"}), 400
        session = str(data.get("session") or "")[:64] or None
        for d in raw:
            if isinstance(d, dict) and session and not d.get("session"):
                d["session"] = session
        # v2 (t_db1a19b3): a dot carrying `guid` registers guid -> coords on the
        # INTERNET side. This is the ONLY writer of that join; the mesh reader
        # resolves against it. Bad guid/coords are skipped for the registry but
        # never block the dot archive itself (additive field for old clients).
        _gr = (app.extensions.get("wardriving") or {}).get("guid_registry")
        if _gr is not None:
            for d in raw:
                if isinstance(d, dict) and d.get("guid") and d.get("lat") is not None \
                        and d.get("lon") is not None:
                    _is_guid_v2(d["guid"]) and _gr.register(str(cid), str(d["guid"]),
                                                            d["lat"], d["lon"])
        # SECURITY 2026-12-15 (SEC-24): server-resolved rungs (green/teal/
        # yellow) are not client-assertable at the wire edge — demote
        # uncorroborated asserts to cyan before the archive write (see
        # dots.clamp_server_rungs for the corroboration rule and the prod
        # audit behind the 1500 m radius). Server-side grading is untouched
        # and can still raise a demoted dot when the ear hears its packet.
        _demoted = clamp_server_rungs(db, raw)
        if _demoted:
            log.info("SEC-24: demoted %d uncorroborated server-rung dot "
                     "kind(s) from client %s", _demoted,
                     re.sub(r"[\x00-\x1f\x7f]", "?", str(cid)))
        result = dots_archive.upsert(str(cid), raw)
        # REGION AUTO-DERIVE (dot-only model, 2026-12-07): the served grid is
        # summarized from ward_dots, so the 'Auto' region bbox must grow from
        # DOT positions (the same points the grid is built from), not from
        # observations. Grow it for every positioned dot in this batch.
        # SECURITY 2026-12-15 (SEC-26): only dots whose coords upsert would
        # actually STORE may grow the region. The old `is not None` gate let
        # JSON Infinity / NaN through (float("inf") parses fine), and
        # expand_region_bbox's COALESCE(MIN/MAX) absorbed the poison — one
        # junk dot served min_lat=inf to every region-scoped reader (the
        # admin map center broke). upsert rejects the same dots; the bbox
        # must not see what the archive won't store.
        for d in raw:
            if isinstance(d, dict) and _finite_in(d.get("lat"), *_LAT_RANGE) \
                    and _finite_in(d.get("lon"), *_LON_RANGE):
                try:
                    coverage._auto_region(float(d["lat"]), float(d["lon"]))
                except Exception:
                    pass
        # DOT-ONLY (2026-12-07): the served grid is summarized from ward_dots,
        # so a dot sync MUST be visible to the next /api/grid read (write-then-
        # read correctness). Three caches sit between a dot write and the map:
        #   1. the hot cache mirror (append-only incremental path picks the new
        #      rows up) — invalidate it;
        #   2. the grid_replay replay cache — invalidate it;
        #   3. the /api/grid SWR JSON cache — it would otherwise serve the STALE
        #      pre-dot body (X-Cache: STALE) while a background rebuild runs, so
        #      a client that just synced sees an empty map. Clear it so the next
        #      grid read is a fresh build (MISS), not a stale serve.
        _hc = app.config.get("HOT_CACHE")
        if _hc is not None:
            _hc.invalidate()
        coverage._invalidate_replay_cache()
        cache.clear()
        return jsonify(result)

    @app.get("/api/dots/have")
    def dots_have():
        """Ack-by-id check: ?ids=a,b,c (max 500/batch) -> {ok, have:[...]}.
        The client's trim frontier and honest pending counts come from here."""
        resp = _require_client()
        if resp:
            return resp
        # SECURITY 2026-12-08 (SEC-21): same cap as the write path, so a
        # truncated cid still matches the stored rows.
        cid = str(request.headers.get("X-Client-Id") or request.args.get("client_id") or "anonymous")[:64]
        ids = [x for x in (request.args.get("ids") or "").split(",") if x][:500]
        return jsonify({"ok": True, "have": dots_archive.have(str(cid), ids)})

    @app.get("/tiles/<int:z>/<int:x>/<int:y>.png")
    def coverage_tile(z, x, y):
        """Coverage-only raster tile (transparent PNG). 404 when empty/out of range."""
        try:
            path = tile_renderer.render(z, x, y)
        except Exception:
            log.exception("tile render failed")
            return app.response_class(b"", status=500)
        if path is None or not os.path.exists(path):
            return app.response_class(b"", status=404)
        resp = send_from_directory(os.path.dirname(path), os.path.basename(path))
        resp.headers["Cache-Control"] = "public, max-age=300"
        return resp

    @app.get("/api/sweeps")
    def sweeps():
        """Recent scheduled traceroute sweep results (F6)."""
        from .sweep import recent_sweeps
        return jsonify({"ok": True, "sweeps": recent_sweeps(db)})

    # ── community: leaderboard + contributions (F5) ────────────────────
    @app.get("/api/leaderboard")
    def leaderboard():
        """First-mapped leaderboard (F5). ?size= cell size, ?limit= rows."""
        from .community import compute_leaderboard
        return jsonify(compute_leaderboard(db))

    @app.get("/api/leaderboards")
    def leaderboards():
        """Per-node metric leaderboards: explored / confirmed / recon.

        ?me=<node_num> marks the caller (top-4+you vs top-5 rule resolved
        server-side). ?size=<cell_m> grid size (default 300). ?boards=a,b,c
        restricts which boards. Future: ?boards=season_..., conquest_<region>.
        """
        from .community import compute_metric_boards, BOARDS
        cell_size = request.args.get("size", default=300.0, type=float) or 300.0
        if not math.isfinite(cell_size):  # SECURITY 2026-12-08 (SEC-12 family):
            cell_size = 300.0            # nan is truthy and slips past `or 300.0` (500)
        me = request.args.get("me")
        boards_arg = request.args.get("boards")
        boards = [b for b in boards_arg.split(",") if b] if boards_arg else None
        return jsonify(compute_metric_boards(db, me=me, cell_size=cell_size,
                                              boards=boards))

    @app.get("/api/contributions/<client_name>")
    def contributions(client_name):
        """Per-client contribution dashboard (F5)."""
        from .community import compute_contributions
        return jsonify(compute_contributions(db, client_name[:64]))

    @app.get("/api/noise")
    def noise_series():
        """Ambient noise-floor series (F2) + baseline summary.

        ?from=&to= (unix ms) bound the window; returns {readings:[...], summary:{...}}
        Defaults to the LAST 24h — before 2026-10-25 a bare call returned the
        OLDEST 2000 readings (August), so the app's sparkline drew month-old data
        even though the endpoint was healthy.
        """
        from_ms = request.args.get("from", type=int)
        to_ms = request.args.get("to", type=int)
        # SECURITY 2026-12-08 (SEC-12 family): out-of-int64 magnitudes pass
        # type=int and then OverflowError the noise_series bind (500).
        for _nm, _v in (("from", from_ms), ("to", to_ms)):
            if _v is not None and not _int64_ok(_v):
                return jsonify({"ok": False, "error": f"bad_{_nm}",
                                "message": f"{_nm} must fit int64"}), 400
        if from_ms is None:
            from_ms = int(time.time() * 1000) - 24 * 3600 * 1000
        with db.conn():
            # 30 s sampling → 2,880 rows/day; the default 2000 cap would drop the
            # NEWEST third, leaving the client's sparkline a day stale. Use a
            # limit that fits the full window; clients draw the tail anyway.
            rows = [dict(r) for r in db.noise_series(from_ms=from_ms, to_ms=to_ms, limit=4000)]
        return jsonify({"ok": True, "readings": rows, "summary": db.noise_summary()})

    @app.get("/api/los")
    def los_endpoint():
        """Terrain LOS profile between 2+ points.

        ?pts=lat1,lon1;lat2,lon2[;...]  (or repeated &pt=lat,lon)
        Optional: &ha= antenna height at first point (m), &hb= last (m), &samples=.
        Returns a clearance verdict + per-sample profile. Per-sample keys are
        ADDITIVE-only (kanban t_fa2b030d): obstruction_m = terrain above the
        LOS line (+ = blocking, metres), feeding the client link-budget /
        first-Fresnel math (wardriving/linkbudget.py). Degrades gracefully
        (200 with ok:false) when the elevation service is unreachable.
        """
        raw = request.args.get("pts", "")
        if not raw:
            raw = ";".join(request.args.getlist("pt"))
        try:
            waypoints = []
            for chunk in [c for c in raw.split(";") if c.strip()]:
                la, lo = chunk.split(",")[:2]
                waypoints.append({"lat": float(la), "lon": float(lo)})
        except (ValueError, TypeError):
            return jsonify({"ok": False, "error": "bad_points",
                            "message": "use ?pts=lat,lon;lat,lon[;...]"}), 400
        # SECURITY 2026-12-08 (SEC-12 family): float() parses "nan"/"inf"
        # happily — they sailed into the elevation math and 500'd. Closed-range
        # finite bounds, same class as _validate_report. An empty list is a
        # malformed request -> 400; a single VALID point keeps the service's own
        # ok:false degradation contract (pinned by tests/test_los.py).
        if not waypoints:
            return jsonify({"ok": False, "error": "bad_points",
                            "message": "use ?pts=lat,lon;lat,lon[;...]"}), 400
        if not all(_finite_in(w["lat"], *_LAT_RANGE) and _finite_in(w["lon"], *_LON_RANGE)
                   for w in waypoints):
            return jsonify({"ok": False, "error": "bad_points",
                            "message": "lat must be -90..90, lon -180..180"}), 400
        samples = min(max(request.args.get("samples", type=int) or 64, 8), 128)
        h_a = request.args.get("ha", type=float) or 2.0
        h_b = request.args.get("hb", type=float) or 2.0
        # SECURITY 2026-12-08: nan/inf antenna heights poison the profile math
        # (and NaN in a 200 body breaks the client's r.json()) — fall back.
        if not _finite_in(h_a, 0.0, 10000.0):
            h_a = 2.0
        if not _finite_in(h_b, 0.0, 10000.0):
            h_b = 2.0
        result = los_service.profile(waypoints, samples=samples, h_a=h_a, h_b=h_b)
        code = 200 if result.get("ok") else 503
        return jsonify(result), code

    # ── terrain-aware coverage projection (Site-Planner-lite, t_23c75ab0) ──
    from .projection import project_envelope

    @app.get("/api/projection")
    def projection_endpoint():
        """PREDICTED terrain-aware reach envelope around one site.

        ?lat=&lon= (required) site; optional &radials=, &samples_per_radial=,
        &max_range_m=, &ha=, &hb=, and RF-budget fields (&tx_dbm= &tx_gain=
        &tx_cable= &rx_gain= &rx_cable= &rx_sens= &f_mhz=) mirroring the LOS
        form. ADDITIVE-only (kanban t_23c75ab0): /api/grid, /api/los and every
        other endpoint are untouched. Reuses wardriving/linkbudget.py math and
        los_service's ElevationCache (all upstream fetches batch through it;
        tests mock wardriving.los._fetch_elevations — never the network).

        PREDICTION-ONLY: observed coverage stays truth; this answers with a
        separate predicted-status envelope the client draws as a distinct,
        toggleable, labelled layer. Degrades gracefully (503 with ok:false)
        when the elevation service is unreachable, exactly like /api/los.
        """
        try:
            lat = float(request.args.get("lat", ""))
            lon = float(request.args.get("lon", ""))
        except (ValueError, TypeError):
            return jsonify({"ok": False, "error": "bad_site",
                            "message": "use ?lat=<deg>&lon=<deg>"}), 400
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return jsonify({"ok": False, "error": "bad_site",
                            "message": "lat in [-90,90], lon in [-180,180]"}), 400

        def _f(name, default):
            v = request.args.get(name, type=float)
            if v is None or not math.isfinite(v):
                return default
            return v

        budget = {k: _f(k, None) for k in
                  ("tx_dbm", "tx_gain", "tx_cable", "rx_gain", "rx_cable",
                   "rx_sens", "f_mhz")}
        result = project_envelope(
            {"lat": lat, "lon": lon},
            los_service.elevations_for,
            radials=int(_f("radials", 36)),
            samples_per_radial=int(_f("samples_per_radial", 24)),
            max_range_m=_f("max_range_m", 5000.0),
            ha=_f("ha", 2.0),
            hb=_f("hb", 2.0),
            budget=budget,
        )
        code = 200 if result.get("ok") else 503
        return jsonify(result), code

    @app.post("/api/report")
    def report():
        """Wardriver/observer app reports a hearing over the internet (REST).

        Requires the API key (WARD_SECRET) via `X-API-Key` header, unless auth
        is explicitly disabled (WARD_AUTH=off).
        """
        resp = _require_write()
        if resp:
            return resp
        data = request.get_json(force=True, silent=True) or {}
        if not isinstance(data, dict):
            return jsonify({"ok": False, "error": "bad_json",
                            "message": "body must be a JSON object"}), 400
        if "ts" not in data:
            data["ts"] = int(time.time() * 1000)
        if "src" not in data:
            data["src"] = "app"
        # SECURITY-2026-11-13 (RF-confirmation forge): src="rf" asserts "the
        # SERVER'S OWN RF ear heard this on the radio". Only the in-process
        # radio ingest (MeshIngest -> RecordingSink) may ever stamp it; over
        # HTTP a client used to be able to send it directly, which set
        # has_rf=True in the ladder (fabricated green/teal cells), recorded a
        # fabricated best_rssi/best_snr via the RF-integrity path, and
        # broadcast a fake live "heard" dot to every connected client. Any
        # other client value (including the internal-only "telemetry") is
        # demoted to "app". The DEV-TRUST moto-g promotion below — gated on
        # WARD_TRUST_MOTO_G AND a specific key — is the sole exception.
        if data.get("src") not in ("app", "obs"):
            data["src"] = "app"
        # ── DEV-ONLY trust: accept the Moto G's reported position as a real
        # hearing. The native-app on-device drive-test reports the phone's own
        # surveyed position over the internet; in DEV the moto-g key is trusted
        # to tell the truth, so its `src=app` report is promoted to RF so the cell
        # it greened actually counts. STRICTLY dev-only: gated on WARD_TRUST_MOTO_G=1
        # (never set in prod) AND the moto-g key; any other key is unaffected. This
        # is the app's real position, not a forgery — the phone drove there.
        if os.environ.get("WARD_TRUST_MOTO_G", "").lower() in ("1", "true", "on", "yes"):
            _moto = db.client_by_secret(request.headers.get("X-API-Key", ""))
            if _moto and hmac.compare_digest(_moto["client_id"], "e35e572a") and data.get("lat") is not None:
                data["src"] = "rf"
                log.info("DEV-TRUST: moto-g report accepted as RF hearing lat=%s lon=%s", data.get("lat"), data.get("lon"))
        # normalize observer identity: role -> observer_role (wardriver/observer)
        if data.get("role") is not None:
            data["observer_role"] = data.pop("role")
        elif data.get("src") == "rf":
            data["observer_role"] = "server"
        else:
            data.setdefault("observer_role", "wardriver")

        # SECURITY-2026-11-13: bounds-check every value that flows to the DB
        # (closed ranges; NaN/Infinity/non-numeric rejected; int64-safe; junk
        # node ids answered 400 instead of an unhandled int() 500; far-future
        # ts clamped so no client can mint a never-aging cell). Reason keys
        # are machine-readable for the clients' debug channel.
        _err = _validate_report(data)
        if _err:
            return jsonify({"ok": False, "error": _err}), 400

        # ── Authoritative attribution (user 2026-11-06) ──
        # Bind the AUTHENTICATED client_id — resolved from the X-API-Key, NOT
        # the client-declared app_id — onto the observation, so iOS/Android/web
        # reports credit the *registered device*. The client may also send a
        # client_id (so the linkage is inspectable), but the server trusts only
        # what the key proves. Attribution is metadata only: it never promotes a
        # report's coverage tier (cyan stays driven by client_acked; green still
        # requires a real server RF hear).
        _auth_cli = db.client_by_secret(request.headers.get("X-API-Key", ""))
        if _auth_cli:
            data["client_id"] = _auth_cli["client_id"]

        # Optional: client shares the set of mesh nodes it observed (the union
        # of server + client views). Only retained when a position is present.
        nodes_payload = data.pop("nodes", None)
        if isinstance(nodes_payload, list):
            for n in nodes_payload:
                node = _normalize_node_payload(n)
                if node:
                    sink.on_node(node)

        # The observation's actor is itself a known node — record it too so a
        # driver/heard node shows up on the map even before NodeInfo arrives.
        if data.get("actor_node") is not None:
            _act_num = _parse_node_id(data["actor_node"])
            if _act_num is not None:
                act = {
                    "node_num": _act_num,
                    "long_name": None, "short_name": None,
                    "last_lat": data.get("lat"), "last_lon": data.get("lon"),
                    "last_alt": data.get("alt"),
                    "last_seen": data.get("ts", int(time.time() * 1000)),
                }
                if act["last_lat"] is not None and act["last_lon"] is not None:
                    sink.on_node(act)

        # ── Client-observer mode (BENCH-TEST ONLY; WARD_OBSERVER, default OFF) ──
        # OFF is a pure pass-through: observer_role is plain recording plumbing
        # (see test_observer_role_round_trip), so OFF disables only the observer
        # BEHAVIOUR (promotion/relay), never the recorded role. ON drops unbound
        # (anonymous) and self-observations. Nothing else depends on this module.
        from . import observer as _observer
        if _observer.enabled() and data.get("observer_role") in ("recon", "observer"):
            listener = data.get("listener_node")
            # unbound (anonymous) or self-observation -> dropped, nothing recorded
            if listener is None or _observer.is_self_observation(data.get("actor_node"), listener):
                return jsonify({"ok": True, "status": None})
            # only wardriving position reports are recorded/promoted
            if data.get("portnum") not in ("POSITION_APP", "TEXT_MESSAGE_APP"):
                return jsonify({"ok": True, "status": 0})
            # Guid-v2 recon forward: the client hears `2|<guid>` on air and
            # cannot resolve it (coords never ride the mesh); resolve it
            # server-side through the internet guid registry, exactly as the
            # ear does. An unknown guid resolves to nothing -> drop silently,
            # no row (mirrors ingest.py:842-848). Resolved rows carry
            # survey_paired=1 by construction (v2 is internet-backed).
            _guid = data.get("survey_guid")
            if isinstance(_guid, str) and _guid and data.get("lat") is None:
                try:
                    from .guids import is_guid as _is_guid
                    _reg = (app.extensions.get("wardriving") or {}).get("guid_registry")
                    _resolved = _reg.resolve(_guid) if (_reg is not None and _is_guid(_guid)) else None
                except Exception:
                    _resolved = None
                if _resolved is None:
                    return jsonify({"ok": True, "status": 0})
                data["lat"], data["lon"] = _resolved
                data["survey_contract"] = "2"
                data["survey_paired"] = 1
            # per-observer flood guard (trust E)
            if not _observer.note(listener, ts_ms=int(data.get("ts") or time.time() * 1000)):
                return jsonify({"ok": True, "status": 0})
            # STANDARD POSITIONS (t_30402981): a POSITION_APP forwarded by a
            # recon client is an RF hearing relayed over the internet link —
            # record it in the dedicated table with src='recon' BEFORE the
            # coverage promotion below (record-before-paint; this card never
            # paints). The precision floor gates painting only: the row is
            # stored with paint_ok from position_is_precise regardless. ts is
            # the report's already-validated (future-clamped) value;
            # received_at is the server clock. Best-effort: a record failure
            # must never break the report.
            if (data.get("portnum") == "POSITION_APP"
                    and data.get("actor_node") is not None
                    and data.get("lat") is not None and data.get("lon") is not None
                    and not data.get("via_mqtt") and not data.get("viaMqtt")
                    and data.get("transport_mechanism") != 5
                    and data.get("transportMechanism") != 5):
                try:
                    from .ingest import position_is_precise as _pip
                    _lat_i = round(float(data["lat"]) * 1e7)
                    _lon_i = round(float(data["lon"]) * 1e7)
                    db.add_standard_position(
                        data["actor_node"], float(data["lat"]), float(data["lon"]),
                        src="recon", ts=data.get("ts"),
                        received_at=int(time.time() * 1000),
                        lat_i=_lat_i, lon_i=_lon_i,
                        precision_bits=data.get("precision_bits"),
                        snr=data.get("snr") if data.get("snr") is not None else data.get("rx_snr"),
                        rssi=data.get("rssi") if data.get("rssi") is not None else data.get("rx_rssi"),
                        alt=data.get("alt"),
                        pkt_id=data.get("pkt_id"),
                        listener_node=data.get("listener_node"),
                        paint_ok=_pip(_lat_i, _lon_i,
                                      precision_bits=data.get("precision_bits")),
                    )
                except Exception:
                    log.exception("standard_position (recon) record failed (non-fatal)")
            # record the observation WITHOUT the legacy cell write; the observer
            # promotion below is the sole authority on the cell's tier.
            sink.on_observation(data, record_only=True)
            lat, lon = data.get("lat"), data.get("lon")
            first_in_cell = (lat is not None and lon is not None
                             and not coverage.cell_exists(lat, lon))
            status = coverage.add_observer_observation(data)
            # DOT GRADING (Gregory's model, 2026-12-07): a recon client hears
            # the SAME Wardriving-channel packet the server's RF ear hears, and
            # forwards it here. The retained observation (recorded above) is
            # evidence only — it grades the client's DOT via the exact pkt_id
            # join, never paints a cell of its own. The resolved ladder tier
            # (teal = a node held its spot / independent hop; yellow = >=2
            # independent moving observers) becomes the dot's new kind, and the
            # served cell re-summarizes from the dot's current kind.
            _recon_pkt = data.get("pkt_id")
            if _recon_pkt is not None:
                try:
                    from . import dot_cells as _dc
                    _grade = (_dc.GRADE_TEAL if status == COV_OBS_TEAL
                              else _dc.GRADE_YELLOW if status == COV_OBS_YELLOW
                              else None)
                    if _grade is not None:
                        def _invalidate():
                            coverage._invalidate_replay_cache()
                            _hc = app.config.get("HOT_CACHE")
                            if _hc is not None:
                                _hc.invalidate()
                        _dc.grade_dot(db, _recon_pkt, _grade, on_change=_invalidate)
                except Exception:
                    log.exception("dot grading (recon) failed (non-fatal)")
            # Live pushes (optionally delayed for the bench ladder):
            #   heard             -> grid repaint; cyan rules unchanged
            #   tapback_direction -> the observer TRANSMITS the server-chosen glyph
            evt = {"type": "heard", "obs": data, "status": status}
            direction = {"type": "tapback_direction",
                         "observer": data.get("app_id"),
                         "glyph": _observer.choose_glyph(first_in_cell),
                         "reply_id": data.get("pkt_id"),
                         "channel": "Wardriving"}

            def _push(_e=evt, _d=direction):
                hub.publish(_e)
                hub.publish(_d)

            if obs_push_delay_ms > 0:
                log.info("TEST: delaying observer push %d ms (bench ladder)", obs_push_delay_ms)
                threading.Timer(obs_push_delay_ms / 1000.0, _push).start()
            else:
                _push()
            return jsonify({"ok": True, "status": status})

        sink.on_observation(data)
        # INTERNET-PAIRING GATE (Gregory 2026-12-01): this report is the
        # internet leg of the pair. Record it in the pairing cache — if the
        # matching mesh reply arrived FIRST (stored record-only), the cache
        # repairs it (survey_paired 0 -> 1) and returns the repaired rf row so
        # its cell paints NOW, from the client-chosen event; the client's own
        # report already wrote its cell above, so the repair only re-adds the
        # rf rung to the cell the client itself painted.
        if data.get("observer_role") not in ("recon", "observer"):
            try:
                _repaired = sink.pair.note_app(
                    data.get("actor_node"), int(data["ts"]),
                    data.get("lat"), data.get("lon")) if sink.pair is not None else None
                if _repaired is not None:
                    sink.on_observation(_repaired)
            except Exception:
                log.warning("pairing repair failed", exc_info=True)
        # Co-travel companion fix (option B, rides the purple/heard report):
        # when this report names a foreign node it HEARD (heard_from) with that
        # companion's own coords, ALSO store the companion's position as a
        # 'telemetry' observation so the server builds its position history and
        # can score co-travel against this client's trajectory. src='telemetry'
        # is skipped by grid_replay (never a dot/cell) but read by
        # party_positions for co-travel detection.
        if (data.get("client_heard") and data.get("heard_from") is not None
                and data.get("heard_lat") is not None and data.get("heard_lon") is not None):
            try:
                sink.on_observation({
                    "src": "telemetry", "observer_role": None,
                    "app_id": data.get("app_id"),
                    "actor_node": data["heard_from"],
                    "listener_node": data.get("listener_node") or data.get("actor_node"),
                    "lat": data["heard_lat"], "lon": data["heard_lon"],
                    "ts": data.get("ts") or int(time.time() * 1000),
                    "rssi": None, "snr": None, "hops": None, "portnum": "POSITION_APP",
                    "pkt_id": None, "client_heard": 0, "client_acked": 0,
                }, record_only=True)
            except Exception:
                # telemetry is best-effort; never fail the client's report
                log.warning("co-travel telemetry write failed", exc_info=True)

            # WARDIVER-AS-OBSERVER (user rule 2026-10-25): every wardriver is also
            # an observer. When this client HEARS a foreign node (heard_from) at a
            # reported position, that is observer evidence for the OBSERVED node —
            # promote its cell toward TEAL/YELLOW exactly like a src='obs' recon
            # relay. The existing recon ladder's co-travel suppression already
            # refuses to promote a self-fulfilling co-traveling pair, so this never
            # fakes coverage between two radios in one backpack. Gated on observer
            # mode + the per-observer flood guard, like the explicit recon path.
            from . import observer as _observer2
            _own_act = data.get("actor_node")
            _lst = data["heard_from"]
            if _observer2.enabled() and _own_act is not None and not _observer2.is_self_observation(_own_act, _lst) \
                    and _node_reported_wardriver(_lst):
                # KNOWN-WARDRIVER gate (2026-11-21): hearing a node's ambient
                # telemetry — the boot/connect-burst position broadcasts and
                # periodic POSITION_APP traffic that floods the radio in the
                # first seconds after ANY radio attaches — is not a
                # confirmation. A hear counts as observer evidence only when
                # the heard node has opted into wardriving (posted its own
                # src='app' report). Un-noded strangers (solar stations,
                # generic MeshMonitor-era traffic) can never contribute recon
                # tiers, and hearing them can no longer promote the
                # wardriver's own cell to RECON either (the replay-side mirror
                # in coverage.py revives any historical rows the same way).
                if _observer2.note(_lst, ts_ms=int(data.get("ts") or time.time() * 1000)):
                    _obs_row = {
                        "src": "obs", "observer_role": "observer",
                        "app_id": data.get("app_id"),
                        # observed = the node the wardriver heard; observer = the
                        # wardriver (actor) who relayed it.
                        "actor_node": _lst,
                        "listener_node": _own_act,
                        "lat": data["heard_lat"], "lon": data["heard_lon"],
                        "obs_lat": data.get("lat"), "obs_lon": data.get("lon"),
                        "ts": data.get("ts") or int(time.time() * 1000),
                        "rssi": None, "snr": None, "hops": None,
                        "portnum": "POSITION_APP",
                        "pkt_id": data.get("pkt_id"),
                        "client_heard": 0, "client_acked": 0,
                    }
                    try:
                        sink.on_observation(_obs_row, record_only=True)
                    except Exception:
                        log.warning("wardriver-as-observer write failed", exc_info=True)
                    # DOT GRADING (Gregory's model, 2026-12-07): under DOT-ONLY
                    # the 'obs' row is retained evidence only — it grades the
                    # OBSERVED node's DOT via the exact pkt_id join (the same
                    # packet the heard node sent), never paints a cell of its
                    # own. The resolved tier (teal = held its spot / indep. hop;
                    # yellow = >=2 independent moving observers) becomes the dot's
                    # new kind and the served cell re-summarizes from it. Mirrors
                    # the recon path above; co-travel suppression still applies
                    # because the observed node's own dossier gates the tier.
                    try:
                        from . import dot_cells as _dc
                        _status = coverage.add_observer_observation(_obs_row)
                        _grade = (_dc.GRADE_TEAL if _status == COV_OBS_TEAL
                                  else _dc.GRADE_YELLOW if _status == COV_OBS_YELLOW
                                  else None)
                        if _grade is not None and data.get("pkt_id") is not None:
                            def _invalidate():
                                coverage._invalidate_replay_cache()
                                _hc = app.config.get("HOT_CACHE")
                                if _hc is not None:
                                    _hc.invalidate()
                            _dc.grade_dot(db, data.get("pkt_id"), _grade,
                                          on_change=_invalidate)
                    except Exception:
                        log.exception("dot grading (wardriver-observer) failed (non-fatal)")
        return jsonify({"ok": True})

    @app.post("/api/clients")
    def register_client():
        # admin-only (client secrets must not register more clients) + rate-limited
        if api_key and not hmac.compare_digest(api_key, request.headers.get("X-API-Key", "")):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        rl = _rate_limited()
        if rl:
            return rl
        data = request.get_json(force=True, silent=True) or {}
        cid = data.get("client_id") or secrets.token_hex(4)
        secret = secrets.token_hex(16)
        with db.conn() as c:
            c.execute(
                "INSERT OR IGNORE INTO app_clients (client_id, secret, name) VALUES (?,?,?)",
                (cid, secret, data.get("name") or "wardriver"),
            )
        return jsonify({"client_id": cid, "secret": secret})

    @app.post("/api/register")
    def self_register():
        """Self-serve key issuance — open by default.

        Any user can mint a client key with just a device name (open registration,
        suitable for a private tailnet). An `invite` is OPTIONAL: if one is
        supplied it must be valid and is consumed (per-use counting), but you can
        register without it. Rate-limited to throttle abuse.

        SECURITY 2026-11-13 follow-up — global invite gate (UNARMED by default):
        when env WARD_INVITE_CODE is set to a non-empty value, the request must
        carry a matching `X-Invite` header (constant-time compare) or the
        response is 403 `invite_required`. Unset/empty — the default, and the
        current deployment — leaves this endpoint's behavior exactly as before.
        """
        rl = _rate_limited()
        if rl:
            return rl
        invite_required = os.environ.get("WARD_INVITE_CODE") or ""
        if invite_required:
            provided = request.headers.get("X-Invite", "")
            if not hmac.compare_digest(provided, invite_required):
                return jsonify({"ok": False, "error": "invite_required"}), 403
        data = request.get_json(force=True, silent=True) or {}
        code = (data.get("invite") or "").strip()
        # Optional invite gate: only enforced when a code is actually provided.
        if code and not db.redeem_invite(code):
            return jsonify({"ok": False, "error": "invite_invalid", "message": "invite code missing, used up, or revoked"}), 403
        name = (data.get("name") or "wardriver").strip()[:64] or "wardriver"
        created = db.register_client(name=name)
        return jsonify({"ok": True, "client_id": created["client_id"], "secret": created["secret"], "name": name})

    # ── admin endpoints (admin WARD_SECRET only) ──────────────────────
    @app.get("/api/auth/check")
    def auth_check():
        """Validate a key with zero side effects (used by the client key field)."""
        return jsonify({"ok": _client_ok(request.headers.get("X-API-Key", ""))}), 200

    @app.get("/api/admin/clients")
    def admin_list_clients():
        if api_key and not hmac.compare_digest(api_key, request.headers.get("X-API-Key", "")):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        return jsonify([dict(r) for r in db.list_clients()])

    @app.get("/api/admin/flagged-positions")
    def admin_list_flagged_positions():
        """Admin (read-only): manual (non-GPS) precise client reports flagged for
        potential exclusion (user 2026-10-14, point 3). The admin reviews these
        and decides whether to exclude them; no auto-exclusion here."""
        if api_key and not hmac.compare_digest(api_key, request.headers.get("X-API-Key", "")):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        with db.conn() as c:
            rows = c.execute(
                "SELECT id, ts, src, app_id, actor_node, listener_node, lat, lon, "
                "rssi, snr, portnum, observer_role, client_acked, client_heard, "
                "obs_lat, obs_lon, precision_bits, manual_position "
                "FROM observations WHERE manual_position = 1 "
                "ORDER BY ts DESC LIMIT 500"
            ).fetchall()
        out = [dict(r) for r in rows]
        # Normalize node numbers to unsigned int for readability.
        for o in out:
            for k in ("actor_node", "listener_node"):
                if o.get(k) is not None:
                    o[k] = o[k] & 0xFFFFFFFF if o[k] >= 0 else o[k]
        return jsonify(out)

    @app.delete("/api/admin/clients/<client_id>")
    def admin_revoke_client(client_id):
        if api_key and not hmac.compare_digest(api_key, request.headers.get("X-API-Key", "")):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        ok = db.revoke_client(client_id)
        return jsonify({"ok": ok, "client_id": client_id}), (200 if ok else 404)

    @app.put("/api/admin/regions/<int:region_id>")
    def admin_set_region(region_id):
        """Admin-only: set a region's IATA code, display name, and radius (km).

        Builds a circular GeoJSON boundary around the region's bbox center (or a
        supplied center) so the client boundary overlay draws a radius circle —
        IATA code + radius.
        """
        if api_key and not hmac.compare_digest(api_key, request.headers.get("X-API-Key", "")):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        # SECURITY 2026-12-08 (SEC-19): <int:> accepts 23-digit ids; the get_region
        # bind overflows (500). Out-of-int64 ids cannot exist -> clean 404.
        if not _int64_ok(region_id):
            return jsonify({"ok": False, "error": "no_such_region"}), 404
        region = db.get_region(region_id)
        if region is None:
            return jsonify({"ok": False, "error": "no_such_region"}), 404
        data = request.get_json(force=True, silent=True) or {}
        # Only treat a field as "set" when the key is present; an explicitly
        # empty string / null clears it. Absent key keeps the current value.
        name = None
        if "name" in data:
            name = str(data["name"]).strip()[:64] or None
        code = None
        if "code" in data:
            code = str(data["code"]).strip().upper()[:4] or None
        radius = None
        if "radius_km" in data and data["radius_km"] not in (None, ""):
            try:
                radius = float(data["radius_km"])
            except (TypeError, ValueError):
                radius = None
        # US-units input (Gregory 2026-09-07 / t_2fa51dc3): admin may send
        # radius_miles instead of radius_km. Storage stays km (the boundary
        # GeoJSON + cell math are metric); we convert at the edge so the API
        # contract is unchanged for existing callers. radius_miles wins if both
        # are present (explicit unit choice). 1 mi = 1.609344 km exactly.
        if "radius_miles" in data and data["radius_miles"] not in (None, ""):
            try:
                radius = float(data["radius_miles"]) * 1.609344
            except (TypeError, ValueError):
                radius = None
        # SECURITY 2026-12-08: nan/inf parse through float() and would be stored
        # verbatim (radius_km=nan poisons later boundary math) — treat as unset.
        if radius is not None and not math.isfinite(radius):
            radius = None
        # center: explicit override, else region bbox center
        clat = clon = None
        if data.get("center_lat") not in (None, "") and data.get("center_lon") not in (None, ""):
            # SECURITY 2026-12-08: junk/nan/out-of-range center used to reach
            # float() unguarded (ValueError -> 500) or store NaN GeoJSON coords.
            try:
                clat, clon = float(data["center_lat"]), float(data["center_lon"])
            except (TypeError, ValueError):
                return jsonify({"ok": False, "error": "bad_center",
                                "message": "center_lat/center_lon must be numbers"}), 400
            if not (math.isfinite(clat) and math.isfinite(clon)
                    and -90.0 <= clat <= 90.0 and -180.0 <= clon <= 180.0):
                return jsonify({"ok": False, "error": "bad_center",
                                "message": "center_lat/center_lon out of range"}), 400
        elif name is None and code is None and radius is None:
            # pure clear (no identity change): still need a center for any boundary
            clat = (region["min_lat"] + region["max_lat"]) / 2.0
            clon = (region["min_lon"] + region["max_lon"]) / 2.0
        geojson = None
        if radius is not None and radius > 0:
            clat = clat if clat is not None else (region["min_lat"] + region["max_lat"]) / 2.0
            clon = clon if clon is not None else (region["min_lon"] + region["max_lon"]) / 2.0
            geojson = _circle_geojson(clat, clon, radius)
        # build the update dict: present keys only; empty/null → CLEAR sentinel
        updates = {}
        if "name" in data:
            updates["name"] = CLEAR if not str(data["name"] or "").strip() else name
        if "code" in data:
            updates["code"] = CLEAR if not str(data["code"] or "").strip() else code
        # radius: either unit key triggers a set/clear; storage is always km.
        radius_keyed = ("radius_km" in data) or ("radius_miles" in data)
        if radius_keyed:
            updates["radius_km"] = CLEAR if radius is None else radius
        if radius_keyed and radius is not None and radius > 0:
            # a fresh radius means refresh/clear any stale boundary too
            updates["geojson"] = geojson
        elif geojson is not None:
            updates["geojson"] = geojson
        ok = db.set_region_identity(region_id, **updates)
        return jsonify({"ok": ok, "region_id": region_id, "code": code,
                        "name": name, "radius_km": radius,
                        "center": [clon if clon is not None else (region["min_lon"]+region["max_lon"])/2,
                                   clat if clat is not None else (region["min_lat"]+region["max_lat"])/2],
                        "has_boundary": geojson is not None}), (200 if ok else 404)

    def _backup_db():
        """Snapshot the DB to a timestamped `.preclear-*.bak`. Returns the path,
        a 'backup_skipped: ...' or a 'backup_failed: ...' string. Shared by the
        admin clear/reset endpoints so every destructive op is reversible."""
        import datetime
        import shutil
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        try:
            src = db.path or os.environ.get("WARD_DB", "")
            if not src or not os.path.exists(src):
                return f"backup_skipped: no db at {src}"
            bpath = f"{src}.preclear-{stamp}.bak"
            # SQLite online backup via checkpoint-safe copy
            shutil.copy2(src, bpath)
            return bpath
        except Exception as e:
            return f"backup_failed: {e}"

    @app.post("/api/admin/grid/clear")
    def admin_clear_grid():
        """Admin-only: wipe ALL grid cells (coverage heat). Backs up first.

        Destructive but scoped — only deletes derived heat cells (grid_cells),
        never observations or regions. Returns the count removed + backup file.
        """
        if api_key and not hmac.compare_digest(api_key, request.headers.get("X-API-Key", "")):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        backup = _backup_db()
        n = db.clear_grid()
        return jsonify({"ok": True, "cleared": n, "backup": backup})

    @app.post("/api/admin/reset")
    def admin_reset():
        """Admin-only: wipe the coverage heat (grid_cells) AND the raw
        observations that drive the first-mapped leaderboard. Backs up first.

        Body (both optional): {"grid": true, "observations": true} — set a flag
        to false to keep that dataset. Defaults to clearing BOTH (map cells +
        leaderboard). The leaderboard is COMPUTED from observations, so a
        leaderboard reset necessarily clears them. Returns per-table counts +
        the backup file so the wipe is reversible.
        """
        if api_key and not hmac.compare_digest(api_key, request.headers.get("X-API-Key", "")):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        data = request.get_json(force=True, silent=True) or {}
        # Single-classifier (2026-10-15): the map is derived from observations via
        # grid_replay. Clearing the coverage heat therefore REQUIRES clearing the
        # observations that produce it — the grid_cells table is a vestigial cache
        # and can no longer make /api/grid come back empty on its own.
        do_grid = data.get("grid", True) is not False
        do_obs = data.get("observations", True) is not False
        do_obs = do_obs or do_grid        # grid implies observations (single source)
        backup = _backup_db()
        cleared = {}
        if do_grid:
            cleared["grid_cells"] = db.clear_grid()
            # DOT-ONLY (Gregory 2026-12-07): the served grid is summarized from
            # ward_dots, so clearing the map REQUIRES clearing the dot archive —
            # observations alone no longer drive the grid.
            cleared["ward_dots"] = db.clear_dots()
        if do_obs:
            cleared["observations"] = db.clear_observations()
        # The live map derives from observations via grid_replay; after a wipe the
        # short-TTL replay cache would keep serving stale cells that reference
        # rows we just deleted — drop it so /api/grid reflects the cleared DB.
        coverage._invalidate_replay_cache()
        # Option B: also invalidate the hot cache so /api/grid (served from the
        # in-memory mirror) reflects the wipe immediately.
        _hc = app.config.get("HOT_CACHE")
        if _hc is not None:
            _hc.invalidate()
        return jsonify({"ok": True, "cleared": cleared, "backup": backup})

    @app.get("/api/admin/invites")
    def admin_list_invites():
        if api_key and not hmac.compare_digest(api_key, request.headers.get("X-API-Key", "")):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        return jsonify([dict(r) for r in db.list_invites()])

    @app.post("/api/admin/invites")
    def admin_create_invite():
        if api_key and not hmac.compare_digest(api_key, request.headers.get("X-API-Key", "")):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        data = request.get_json(force=True, silent=True) or {}
        inv = db.create_invite(
            note=(data.get("note") or "").strip()[:128],
            max_uses=int(data.get("max_uses") or 1),
        )
        return jsonify({"ok": True, "invite": inv})

    @app.delete("/api/admin/invites/<code>")
    def admin_revoke_invite(code):
        if api_key and not hmac.compare_digest(api_key, request.headers.get("X-API-Key", "")):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        ok = db.revoke_invite(code)
        return jsonify({"ok": ok, "code": code}), (200 if ok else 404)

    @app.post("/api/admin/backup")
    def admin_backup():
        """Trigger a manual DB backup (runs backup.py / backup.sh)."""
        if api_key and not hmac.compare_digest(api_key, request.headers.get("X-API-Key", "")):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        import subprocess

        script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "backup.py")
        try:
            proc = subprocess.run(
                [sys.executable, script], capture_output=True, text=True, timeout=120,
            )
        except Exception as e:  # pragma: no cover
            return jsonify({"ok": False, "error": str(e)}), 500
        return jsonify({"ok": proc.returncode == 0, "output": proc.stdout.strip(), "stderr": proc.stderr.strip()[:500]})

    # ── admin-configurable opacity settings (Gregory 2026-12-08) ─────
    # The cell-opacity LOGIC is unchanged (full opacity for the dwell period,
    # then linear decay to the floor); the four numbers that define the curve
    # are admin-settable and persisted in server_config. Age-out follows the
    # config (dwell + decay). GET returns the effective values (configured or
    # defaults); PUT validates + stores.
    @app.get("/api/admin/config")
    def admin_get_config():
        """Effective opacity config: configured values or defaults."""
        if api_key and not hmac.compare_digest(api_key, request.headers.get("X-API-Key", "")):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        from .opacity_config import (OpacityConfig, KEY_FULL_DAYS, KEY_DECAY_DAYS,
                                     KEY_TOP, KEY_FLOOR)
        cfg = OpacityConfig(db)
        v = cfg.values()
        return jsonify({
            "ok": True,
            "config": {
                KEY_FULL_DAYS: v[KEY_FULL_DAYS],
                KEY_DECAY_DAYS: v[KEY_DECAY_DAYS],
                KEY_TOP: v[KEY_TOP],
                KEY_FLOOR: v[KEY_FLOOR],
                "standard_positions_paint": bool(db.get_config(
                    "standard_positions_paint", 0)),
            },
            "age_out_days": cfg.age_out_ms() / (24 * 3600 * 1000),
            "defaults": {
                KEY_FULL_DAYS: 30.0, KEY_DECAY_DAYS: 30.0,
                KEY_TOP: 1.0, KEY_FLOOR: 0.10,
            },
        })

    @app.put("/api/admin/config")
    def admin_set_config():
        """Validate + store the opacity config. Body: any of
        opacity_full_days, opacity_decay_days, opacity_top, opacity_floor.
        Omitted keys keep their current value. Ranges: periods 1-365 days,
        top 0.1-1.0, floor 0.0-1.0 and <= top. Age-out = dwell + decay.
        """
        if api_key and not hmac.compare_digest(api_key, request.headers.get("X-API-Key", "")):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        from .opacity_config import (OpacityConfig, ConfigError, validate,
                                     KEY_FULL_DAYS, KEY_DECAY_DAYS, KEY_TOP, KEY_FLOOR)
        data = request.get_json(force=True, silent=True) or {}
        cfg = OpacityConfig(db)
        cur = cfg.values()
        # Merge: omitted keys keep the current effective value.
        merged = {
            KEY_FULL_DAYS: data.get(KEY_FULL_DAYS, cur[KEY_FULL_DAYS]),
            KEY_DECAY_DAYS: data.get(KEY_DECAY_DAYS, cur[KEY_DECAY_DAYS]),
            KEY_TOP: data.get(KEY_TOP, cur[KEY_TOP]),
            KEY_FLOOR: data.get(KEY_FLOOR, cur[KEY_FLOOR]),
        }
        try:
            validated = validate(merged[KEY_FULL_DAYS], merged[KEY_DECAY_DAYS],
                                 merged[KEY_TOP], merged[KEY_FLOOR])
        except ConfigError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        for k, val in validated.items():
            db.set_config(k, val)
        # Standard-positions paint toggle (t_5186af76): boolean, default OFF.
        # Stored as "1"/"0" (db.set_config stringifies); only a real bool or
        # 0/1 is accepted — anything else is a 400, never silently coerced.
        if "standard_positions_paint" in data:
            raw = data["standard_positions_paint"]
            if isinstance(raw, bool):
                on = raw
            elif raw in (0, 1):
                on = bool(raw)
            else:
                return jsonify({"ok": False,
                                "error": "standard_positions_paint must be a boolean"}), 400
            db.set_config("standard_positions_paint", 1 if on else 0)
        # Make every in-process reader see the change at once (the DB-layer
        # cache and the hot cache's curve object both invalidate).
        cfg.invalidate()
        _hc = app.config.get("HOT_CACHE")
        if _hc is not None and hasattr(_hc, "_opacity_cfg_obj"):
            _hc._opacity_cfg_obj = None
        coverage._invalidate_replay_cache()
        return jsonify({"ok": True, "config": {**validated,
                        "standard_positions_paint": bool(db.get_config(
                            "standard_positions_paint", 0))},
                        "age_out_days": cfg.age_out_ms() / (24 * 3600 * 1000)})

    @app.get("/api/admin/health")
    def admin_health():
        """Admin-visible snapshot: service version, uptime, counts, origins."""
        if api_key and not hmac.compare_digest(api_key, request.headers.get("X-API-Key", "")):
            return jsonify({"ok": False, "error": "unauthorized"}), 401
        # HANG FIX 2: grid count via the free cached peek, computed OUTSIDE
        # db.conn() (it used to run a full query_cells() — possibly a multi-
        # second rebuild — while holding the DB write lock).
        _hc = app.config.get("HOT_CACHE")
        grid_count = _peek_grid_count(_hc)
        with db.conn() as c:
            counts = {
                "observations": c.execute("SELECT COUNT(*) FROM observations").fetchone()[0],
                "nodes": c.execute("SELECT COUNT(*) FROM nodes").fetchone()[0],
                # Option B: grid_cells retired — derived cell count from cache.
                "grid_cells": grid_count,
                "regions": c.execute("SELECT COUNT(*) FROM regions").fetchone()[0],
                "clients": c.execute("SELECT COUNT(*) FROM app_clients").fetchone()[0],
                "rides": c.execute("SELECT COUNT(*) FROM rides").fetchone()[0],
            }
        return jsonify({
            "ok": True, "version": WARD_VERSION,
            "ingest_mode": ingest_mode, "uptime_s": int(time.time() - _START_TIME),
            "counts": counts, "ts": int(time.time()),
            "traceroute_radio": bool(tracerouters.get("iface")),
        })

    # ── admin page (static) ────────────────────────────────────────────
    # GATED (Gregory 2026-12-08: "take the admin page off the funnel").
    # The funnel and the tailnet-only serve share the same MagicDNS host, so
    # the page cannot be blocked by host at this layer. Instead the page is
    # gated behind the WARD_SECRET: without a valid admin key (sent as
    # X-Admin-Key, or a wardriving_admin cookie set by /api/admin/login) the
    # server returns a minimal login shell instead of the admin UI. On the
    # public funnel — where no one has the secret — the admin interface is
    # effectively gone; on the tailnet Gregory authenticates once and the
    # full UI loads. The admin API endpoints already enforce the same key.
    def _admin_key_ok() -> bool:
        if not api_key:
            return True  # auth disabled entirely
        provided = request.headers.get("X-Admin-Key", "")
        if not provided:
            provided = request.cookies.get("wardriving_admin", "")
        return bool(provided) and hmac.compare_digest(api_key, provided)

    _ADMIN_LOGIN_SHELL = """<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Wardriving Admin</title></head>
<body style="font-family:system-ui,sans-serif;background:#11141a;color:#dfe4ec;display:flex;
align-items:center;justify-content:center;min-height:100vh;margin:0">
<div style="text-align:center;max-width:360px">
<h1 style="font-size:18px">🧭 Wardriving Admin</h1>
<p style="opacity:.7;font-size:14px">This interface requires the admin key and is
not available on the public funnel. Access it from your tailnet.</p>
</div></body></html>"""

    @app.get("/admin/")
    def admin_page():
        if not _admin_key_ok():
            return _ADMIN_LOGIN_SHELL, 200, {"Content-Type": "text/html"}
        return app.send_static_file("admin.html")

    @app.get("/admin/<path:filename>")
    def admin_files(filename):
        if not _admin_key_ok():
            return _ADMIN_LOGIN_SHELL, 200, {"Content-Type": "text/html"}
        return app.send_static_file(filename)

    @app.post("/api/admin/login")
    def admin_login():
        """Validate the admin key and set it as a cookie so the page loads.

        The admin UI stores the key in localStorage and sends it as X-API-Key
        on API calls; this endpoint lets the PAGE itself authenticate once so
        a browser that presents the key gets the full UI (and the cookie
        survives reloads without re-typing).
        """
        # SECURITY 2026-12-15 (SEC-27): the login endpoint is an unauthenticated
        # oracle for WARD_SECRET — unlimited guesses per minute from the public
        # funnel (probe 2026-12-15: 30 wrong keys, all 401, no throttle). Same
        # budget as the write endpoints; an honest admin logs in once per
        # 7-day cookie, so the limiter is invisible in normal use. (XFF-trust
        # caveat: the documented limiter risk — an attacker rotating
        # X-Forwarded-For gets a fresh bucket; WARD_SECRET's entropy remains
        # the real defense.)
        rl = _rate_limited()
        if rl:
            return rl
        data = request.get_json(force=True, silent=True) or {}
        provided = str(data.get("key", ""))
        if not api_key or hmac.compare_digest(api_key, provided):
            resp = jsonify({"ok": True})
            resp.set_cookie("wardriving_admin", provided,
                            httponly=True, samesite="Strict",
                            secure=request.is_secure, max_age=7 * 24 * 3600)
            return resp
        return jsonify({"ok": False, "error": "unauthorized"}), 401

    app.extensions["wardriving"] = {
        "db": db, "hub": hub, "coverage": coverage, "sink": sink,
        "tracerouter": tracerouter, "tracerouters": tracerouters,
        # v2 guid registry (t_db1a19b3): written by internet /api/dots only;
        # the mesh ingest resolves `2|guid` reports through it.
        "guid_registry": guid_registry,
        # The SWR JSON response cache. Exposed so a direct write path that
        # bypasses the cached endpoints (e.g. a test seeding ward_dots, or an
        # admin tool) can clear it — write-then-read correctness (DOT-ONLY,
        # Gregory 2026-12-07). The /api/dots endpoint clears it on every sync.
        "json_cache": cache,
    }
    # Route-planner job queue (/plan/ + /api/route/plan). Collected cells come
    # from the SAME source as the default GET /api/grid (hot dot-served cache,
    # falling back to a full grid replay), so "new" means "not on the served
    # map" by construction. Single worker => at most one plan hits the
    # external routers at a time, server-wide. Tests swap .plan_fn.
    def _default_plan_fn(params, progress=None):
        hc = app.config.get("HOT_CACHE")
        if hc is not None:
            if hc.needs_refresh():
                hc.refresh()
            cells = hc.query_cells()
        else:
            cells = coverage.grid_replay()
        collected = {(int(c["cell_x"]), int(c["cell_y"])) for c in cells}
        return _routeplanner.plan(params["origin"], params["destination"],
                                  budget_pct=params["budget_pct"],
                                  collected=collected, progress=progress)
    app.extensions["wardriving"]["plan_jobs"] = _routeplanner.PlanJobs(_default_plan_fn)
    return app


def _ws_wants_batch(ws) -> bool:
    """True when the client asked for coalesced events (/ws?batch=1).

    Reads the request path defensively: the websockets API moved this between
    `ws.path` and `ws.request.path` across majors, and tests inject fake sockets
    carrying neither — those keep the original per-event behaviour.
    """
    for attr in ("request", "path"):
        try:
            obj = getattr(ws, attr, None)
        except Exception:
            obj = None
        if obj is None:
            continue
        path = getattr(obj, "path", None) if attr == "request" else obj
        if isinstance(path, str) and "batch=1" in path:
            return True
    return False


async def _ws_handler(ws, hub: Hub):
    """One WebSocket connection: drain its queue, send heartbeats, and forward
    live events. Sends an application-level `{"type":"heartbeat"}` every
    HEARTBEAT_S (30s) so clients can detect a silently dead connection even when
    no observations are flowing; the client force-reconnects if it goes quiet
    longer than ~2x that.

    P6: a client that connects to /ws?batch=1 gets its events coalesced into one
    `{"type":"batch","events":[...]}` frame per WARD_WS_BATCH_S tick (default
    0.5s) instead of one frame per event. Requests without the flag keep the
    original per-event behaviour, so open tabs and older clients are unaffected.
    """
    HEARTBEAT_S = 30
    try:
        batch_s = float(os.environ.get("WARD_WS_BATCH_S", "0.5") or 0)
    except ValueError:
        batch_s = 0.5
    batch = batch_s > 0 and _ws_wants_batch(ws)
    last_beat = time.monotonic()
    last_flush = time.monotonic()
    if not hub.add(ws, batch=batch):
        # SECURITY-2026-11-13: connection cap reached — refuse with 1013
        # (Try Again Later) instead of growing fan-out memory.
        with contextlib.suppress(Exception):
            await ws.close(code=1013)
        return
    try:
        while True:
            if batch:
                # Coalesce: at most one frame per tick, however many events.
                if time.monotonic() - last_flush >= batch_s:
                    frame = hub.flush_batch(ws)
                    if frame is not None:
                        await ws.send(frame)
                    last_flush = time.monotonic()
            else:
                # flush pending live events
                payload = hub.drain(ws)
                while payload is not None:
                    await ws.send(payload)
                    payload = hub.drain(ws)
            # heartbeat
            if time.monotonic() - last_beat >= HEARTBEAT_S:
                await ws.send(json.dumps({"type": "heartbeat", "ts": int(time.time())}))
                last_beat = time.monotonic()
            # receive with a short timeout so the heartbeat can fire mid-loop
            try:
                await asyncio.wait_for(ws.recv(), timeout=0.2)
            except TimeoutError:
                continue
            except websockets.exceptions.ConnectionClosed:
                return  # client disconnected normally
            # got a real message (client close or ping) — treat as done
            return
    except websockets.exceptions.ConnectionClosed:
        return
    finally:
        hub.remove(ws)


def start_trace_sweep(ext: dict, stop: threading.Event | None = None) -> object | None:
    """Start the scheduled traceroute sweep (F6) if WARD_TRACE_SWEEP_MINS>0.

    Reads the interval from `ext["sweep_mins"]` (defaults to env
    WARD_TRACE_SWEEP_MINS, 0 = disabled). Uses ext["tracerouter"] so the wiring
    is exercised and unit-testable (no bare name that can NameError at runtime).
    Returns the started TraceSweeper, or None when disabled.
    """
    if "sweep_mins" in ext:
        sweep_mins = float(ext.pop("sweep_mins") or 0)
    else:
        sweep_mins = float(os.environ.get("WARD_TRACE_SWEEP_MINS", "0") or 0)
    if sweep_mins <= 0:
        return None
    from .sweep import TraceSweeper
    stop_evt = stop or threading.Event()
    sweeper = TraceSweeper(
        ext["db"], ext["tracerouter"], stop_event=stop_evt,
        interval_mins=sweep_mins,
        node_online_secs=int(os.environ.get("WARD_NODE_ONLINE_SECS", "7200")),
    )
    sweeper.start()
    ext["sweeper"] = sweeper
    log.info("traceroute sweep enabled (every %.0f min)", sweep_mins)
    return sweeper


def web_app():
    """Gunicorn entrypoint for the P4 web tier: create_app() + request logging.

    Usage: gunicorn -w 3 -b 127.0.0.1:8020 'wardriving.app:web_app'
    Each worker process opens its OWN SQLite connection (WAL: one writer,
    many readers) and its own JsonCache; PRAGMA data_version in
    DB.generation() keeps each worker's cache honest against the data
    process's commits. No ingest, no WS server, no sweeper on this tier.
    """
    from .logging_util import RequestLogMiddleware
    app = create_app()
    app.wsgi_app = RequestLogMiddleware(app.wsgi_app)
    return app


def run():
    """Serve REST (waitress) and WebSocket (`websockets`) together.

    The ingest worker runs in a daemon thread; both servers share the Hub, so
    every observation is pushed live to connected wardriver apps.
    """
    import waitress

    from .logging_util import RequestLogMiddleware, setup_logging

    setup_logging()
    log.info("wardriving started (logging: rotating file + journal)")

    port = int(os.environ.get("WARD_PORT", "8000"))
    ws_port = int(os.environ.get("WARD_WS_PORT", "8001"))
    host = "0.0.0.0"

    app = create_app()
    app.wsgi_app = RequestLogMiddleware(app.wsgi_app)
    ext = app.extensions["wardriving"]

    from .ingest import build_ingest

    stop = threading.Event()
    tracerouters = ext["tracerouters"]

    def expose_iface(iface):
        tracerouters["iface"] = iface
        log.info("traceroute: live radio interface connected (trace routing enabled)")

    if os.environ.get("WARD_ROLE", "all") == "web":
        log.warning("WARD_ROLE=web: run() called directly; the web tier is "
                    "normally served by gunicorn (wardriving.app:web_app). "
                    "Starting single-process web mode WITHOUT ingest/WS.")
        server = waitress.create_server(app, host=host, port=port, threads=8)
        server.run()
        return

    ingest = build_ingest(os.environ.get("WARD_INGEST_MODE", "sim"), ext["sink"],
                          os.environ.get("WARD_INGEST_PORT", "/dev/ttyUSB0"), stop,
                          on_connect=expose_iface, env=os.environ)
    ext["ingest"] = ingest                    # watchdog state for /api/health
    # v2 guid reports resolve through the registry (t_db1a19b3). Attribute-set
    # (not ctor arg) so every ingest flavor stays constructible unchanged.
    try:
        ingest.guid_registry = ext["guid_registry"]
    except Exception:
        pass
    # noise-floor sampler (F2): polls/estimates ambient dBm every 30s
    from .noise import start_noise_sampler
    noise_sampler = start_noise_sampler(ext["db"], os.environ.get("WARD_INGEST_MODE", "sim"),
                                        iface_provider=lambda: tracerouters.get("iface"),
                                        stop_event=stop)
    ext["noise"] = noise_sampler
    ext["sink"].noise_hook = noise_sampler.note_rssi

    # scheduled traceroute sweep (F6) — opt-in via WARD_TRACE_SWEEP_MINS
    start_trace_sweep(ext, stop)
    ingest.start()

    # WebSocket server in its own event-loop thread.
    async def ws_server():
        async with websockets.serve(lambda ws: _ws_handler(ws, ext["hub"]), host, ws_port):
            await asyncio.Future()  # run forever

    def run_ws():
        asyncio.run(ws_server())

    ws_thread = threading.Thread(target=run_ws, daemon=True)
    ws_thread.start()
    log.info("WebSocket live-push on %s:%s/ws", host, ws_port)

    # periodic retention sweep (stale-cell pruning)
    def prune_loop():
        interval = max(10, int(os.environ.get("WARD_PRUNE_INTERVAL_S", "300")))
        while not stop.is_set():
            stop.wait(interval)
            removed = ext["coverage"].prune_stale()
            if removed:
                log.info("coverage prune: removed %d stale grid cell(s)", removed)

    threading.Thread(target=prune_loop, daemon=True).start()

    log.info("Serving wardriving REST on %s:%s (ingest=%s)", host, port, os.environ.get("WARD_INGEST_MODE", "sim"))

    # Graceful shutdown: create the waitress server explicitly so a SIGTERM/
    # SIGINT handler can close it, which unwinds to stop the ingest thread and
    # checkpoint the SQLite WAL (no torn writes, no 'database is locked' races).
    server = waitress.create_server(app, host=host, port=port, threads=8)

    shutting_down = threading.Event()

    def _handle_signal(signum, _frame):
        shutting_down.set()
        # waitress's asyncore loop logs an EBADF ("Bad file descriptor") traceback
        # as it unwinds from close() under select() — benign during shutdown, so
        # quiet the waitress logger to keep the journal readable.
        logging.getLogger("waitress").setLevel(logging.CRITICAL)
        log.info("received signal %s — shutting down gracefully", signum)
        with contextlib.suppress(Exception):
            server.close()

    if threading.current_thread() is threading.main_thread():
        import signal

        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)

    try:
        server.run()
    except OSError:
        # waitress's select() raises EBADF ("Bad file descriptor") when the
        # signal handler closes the listening socket under it. Swallow it ONLY
        # during a real shutdown so a genuine runtime OSError still surfaces.
        if not shutting_down.is_set():
            raise
    finally:
        stop.set()
        # join the ingest worker so it can flush/close cleanly
        for t in (ingest, ws_thread):
            t.join(timeout=5)
        ext["db"].close()   # wal_checkpoint(TRUNCATE) so the .db is self-consistent
        log.info("wardriving stopped cleanly")
