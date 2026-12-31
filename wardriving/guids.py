# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-only
"""GUID survey registry — the v2 `2|<guid>` on-air contract (Gregory 2026-11-28).

Motivation (board t_db1a19b3): the v0/v1 mesh contract broadcasts `0|lat|lon`
per survey dot, so ANY mesher holding the Wardriving channel key reads live
positions off the air. The v2 contract replaces the coordinates with an opaque,
client-generated per-dot GUID; the coordinates themselves travel ONLY over the
internet (the existing /api/report + /api/dots paths), and only the server ever
joins a guid to a position.

This module owns that join:

* ``register(client_id, guid, lat, lon)`` — internet-side, idempotent per
  ``(client_id, guid)``. Later reports refine the position (last-writer-wins).
* ``resolve(guid)`` — the mesh-side read: returns the coords a guid stands for,
  or ``None`` when the server has never been told (offline server, or a spoofed
  guid) — callers must then treat the packet as position-less (no cell, no
  tapback).

Guid format is validated at BOTH edges: 8–64 chars of ``[A-Za-z0-9_-]`` — no
``|`` (it would corrupt the wire format), no dots, no whitespace. A guid that
fails validation is rejected at registration and never parsed from air.

Privacy notes (deliberate limitations, logged to the board):
* The server admin CAN still see guid->coords — hiding awards from the admin is
  a separate investigation item on the board, not solved here.
* The REGISTRATION ORDER (internet report just after a ping) is a metadata
  channel an on-air observer can correlate in practice; the payload privacy
  property is about the wire bytes, which carry no coordinates at all.

Additive only: api/report, api/grid, api/nodes, api/dots, sessions untouched.
"""
from __future__ import annotations

import re

#: Wire shape v2: version token `2` then the client-generated guid.
GUID_BODY_PREFIX = "2|"

#: Strict guid grammar shared by every edge (client exports the same shape).
GUID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

_GUID_BODY_RE = re.compile(r"^\s*2\|([A-Za-z0-9_-]{8,64})\s*$")


def parse_guid_body(text: str | bytes | None) -> str | None:
    """Return the guid carried by a v2 survey body, or None if not v2.

    Accepts ``str`` or ``bytes`` (the decoded payload arrives as either).
    Never raises; a malformed body simply is not a v2 report.
    """
    if text is None:
        return None
    if isinstance(text, (bytes, bytearray)):
        try:
            text = bytes(text).decode("utf-8", "replace")
        except Exception:
            return None
    m = _GUID_BODY_RE.match(str(text))
    return m[1] if m else None


def is_guid(value) -> bool:
    return isinstance(value, str) and bool(GUID_RE.fullmatch(value))


class GuidRegistry:
    """Server-side guid -> position store (SQLite, additive table).

    One row per ``(client_id, guid)``: the guid is minted client-side per survey
    dot; the coords are the position the client reported over the internet when
    the ping fired. Resolve is guid-keyed (no client_id on the mesh side): the
    mesh packet carries only ``from`` (node num), while the client_id is an
    internet-session identity — cross-client guid collision is structurally
    prevented by the client minting a random uuid4 per dot.
    """

    SCHEMA = """
    CREATE TABLE IF NOT EXISTS ward_guids (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        client_id   TEXT NOT NULL,
        guid        TEXT NOT NULL,
        lat         REAL NOT NULL,
        lon         REAL NOT NULL,
        first_ts    INTEGER NOT NULL,
        last_ts     INTEGER NOT NULL,
        UNIQUE(client_id, guid)
    );
    CREATE INDEX IF NOT EXISTS idx_ward_guids_guid ON ward_guids(guid);
    """

    def __init__(self, db):
        self.db = db
        with db.conn() as c:
            c.executescript(self.SCHEMA)

    def register(self, client_id: str, guid: str, lat, lon, ts: int | None = None) -> bool:
        """Store/refine guid -> (lat, lon). Returns False on bad input only."""
        if not isinstance(client_id, str) or not client_id or not is_guid(guid):
            return False
        try:
            lat = float(lat); lon = float(lon)
        except (TypeError, ValueError, OverflowError):
            # SECURITY 2026-12-08: float(10**400) raises OverflowError — it used
            # to escape this guard and 500 the whole /api/dots request.
            return False
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return False
        import time as _t
        now = int(ts if ts is not None else _t.time() * 1000)
        with self.db.conn() as c:
            c.execute(
                "INSERT INTO ward_guids(client_id, guid, lat, lon, first_ts, last_ts) "
                "VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(client_id, guid) DO UPDATE SET lat=excluded.lat, "
                "lon=excluded.lon, last_ts=excluded.last_ts",
                (client_id, guid, lat, lon, now, now),
            )
        return True

    def resolve(self, guid: str) -> tuple[float, float] | None:
        if not is_guid(guid):
            return None
        with self.db.conn() as c:
            row = c.execute(
                "SELECT lat, lon FROM ward_guids WHERE guid=? "
                "ORDER BY last_ts DESC LIMIT 1", (guid,)
            ).fetchone()
        return (row[0], row[1]) if row else None
