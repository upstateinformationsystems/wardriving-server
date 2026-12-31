# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Internet-pairing gate (Gregory 2026-12-01).

Rule: "No mesh traffic makes it to the map unless it comes with a matching v1
location or v2 guid sent by the client over the internet. If someone simulates
the legacy location but it never arrives over the client app web socket, that
also does not update the cells on the map."

The v2 `2|<guid>` contract satisfies this BY CONSTRUCTION: its coordinates
exist only in the internet-registered ward_guids store, so a resolved v2 mesh
report is internet-backed the moment it paints. The legacy v0/v1 `0|lat|lon`
contract carries coordinates ON AIR — anyone holding the channel key can
paint cells by radio alone. That hole closes here: a mesh survey report paints
ONLY when the same event was also reported by the client over the internet.

Pairing model (the mesh packet carries no client identity — guids.py: "the
mesh packet carries only `from`" — so v1 pairs by SPACE+TIME, not identity):
a mesh report (src='rf', survey_contract='0') pairs when a src='app' row
exists within |Δt| <= window and distance <= radius, from the same actor OR
from none (rows the phone posted before its node linked to a client account).
The window is generous (2 min: the client's ping->report hop + clock skew);
the radius is half a 300 m cell (the phone's GPS fix and its mesh reply share
one position; 150 m ≪ 300 m can never leak a paint across a cell border).

The truth lives in observations.survey_paired (one-way stamp):

    NULL -> pre-feature row. Replay applies the WINDOW rule (a match must
            exist NOW, by space+time). Historically-paired traffic keeps
            painting legitimately; lone simulated air never had the app-side
            half and fails the rule — no backfill pass was needed and no
            existing grid row had to be touched.
    0    -> observed, never paired        (record-only, forever)
    1    -> paired by a matching internet report (paints)

Symmetric repair: whichever leg arrives SECOND stamps its partner 0 -> 1
(never 1 -> 0). A paint may therefore trigger on either arrival:
  * mesh first, then the internet report repairs the CELL the mesh row
    claims — the ping's origin cell; the client's own report may already
    have painted it, and repair can only ever paint a cell the client chose;
  * internet first, mesh second: the sink pairs before writing and paints.
Because replay skips unpaired mesh rows and repair only re-adds the rf row
to its own cell, every store→repair ordering paints each cell at most once
(correlation windows inside add_observation see the row exactly once).
"""
from __future__ import annotations

import os

DEFAULT_WINDOW_S = 120.0
DEFAULT_RADIUS_M = 150.0
_MAX_CACHE = 512
_PER_ACTOR = 64


def window_s() -> float:
    """Pairing window in seconds. 0 disables the gate entirely — the revisit
    knob: WARD_PAIR_WINDOW_S=0 restores the pre-gate paint-on-air behavior
    without a code change."""
    try:
        v = float(os.environ.get("WARD_PAIR_WINDOW_S", DEFAULT_WINDOW_S))
    except ValueError:
        v = DEFAULT_WINDOW_S
    return max(0.0, v)


def radius_m() -> float:
    try:
        v = float(os.environ.get("WARD_PAIR_RADIUS_M", DEFAULT_RADIUS_M))
    except ValueError:
        v = DEFAULT_RADIUS_M
    return max(0.0, v)


def _dist_m(lat1, lon1, lat2, lon2) -> float:
    # equirectangular — plenty exact at pairing distances (<= a cell) and
    # ~100x cheaper than haversine on this hot path. 0.7314 = cos(43 deg).
    x = (lon1 - lon2) * 111320.0 * 0.7314
    y = (lat1 - lat2) * 110540.0
    return (x * x + y * y) ** 0.5


class PairCache:
    """Recent internet reports (src='app') for O(1) live pairing, with the
    symmetric 0 -> 1 repair that lets the paint fire whenever the second leg
    lands, in either order."""

    def __init__(self, db, window: float | None = None, radius: float | None = None):
        self._db = db
        self._window = window_s() if window is None else window
        self._radius = radius_m() if radius is None else radius
        self._entries: dict[int, list[tuple[int, float, float]]] = {}

    def enabled(self) -> bool:
        return self._window > 0

    # ── internet leg ────────────────────────────────────────────────────
    def note_app(self, actor, ts: int, lat: float, lon: float):
        """Record an internet report; also REPAIRS a stored unpaired mesh row.

        Returns the repaired rf row's dict when a stored mesh-first survey
        report was just paired (the sink must then paint the repaired row's
        cell), else None. The repair query walks one actor's ±window rows via
        idx_obs_actor — cheap on the client's already-throttled report push."""
        if not self.enabled() or lat is None or lon is None:
            return None
        ts = int(ts)
        if actor is not None:
            lst = self._entries.setdefault(int(actor), [])
            lst.append((ts, float(lat), float(lon)))
            if len(lst) > _PER_ACTOR:
                del lst[:-_PER_ACTOR]
            if len(self._entries) > _MAX_CACHE:
                for k in sorted(self._entries)[: len(self._entries) // 2]:
                    self._entries.pop(k, None)
        return self._repair(actor, ts, float(lat), float(lon))

    def _repair(self, actor, ts: int, lat: float, lon: float):
        lo, hi = ts - int(self._window * 1000), ts + int(self._window * 1000)
        try:
            with self._db.conn() as c:
                if actor is not None:
                    rows = c.execute(
                        "SELECT * FROM observations WHERE src='rf' AND survey_paired=0"
                        " AND survey_contract='0' AND actor_node=?"
                        " AND ts BETWEEN ? AND ? ORDER BY ts DESC LIMIT 24",
                        (int(actor), lo, hi)).fetchall()
                else:
                    rows = c.execute(
                        "SELECT * FROM observations WHERE src='rf' AND survey_paired=0"
                        " AND survey_contract='0' AND ts BETWEEN ? AND ?"
                        " ORDER BY ts DESC LIMIT 24", (lo, hi)).fetchall()
                for r in rows:
                    if self._dist_ok(lat, lon, r["lat"], r["lon"]):
                        c.execute("UPDATE observations SET survey_paired=1 WHERE id=?",
                                  (r["id"],))
                        return dict(r)
        except Exception:
            return None
        return None

    # ── mesh leg ────────────────────────────────────────────────────────
    def paired(self, actor, ts: int, lat, lon) -> bool:
        """True when an internet report matches this mesh survey event.

        Hot cache first (the normal case: the client's internet report lands
        within seconds of the ping); DB as the cold path (server restarted
        between legs, or mesh arrives inside the window but after the
        cache expired). Actor-NULL app rows count too (pre-link phones)."""
        if not self.enabled():
            return True
        if lat is None or lon is None:
            return False
        ts = int(ts)
        lo_s, hi_s = ts - int(self._window * 1000), ts + int(self._window * 1000)
        if actor is not None:
            for e in self._entries.get(int(actor), ()):
                if lo_s <= e[0] <= hi_s and self._dist_ok(lat, lon, e[1], e[2]):
                    return True
        try:
            with self._db.conn() as c:
                if actor is not None:
                    rows = c.execute(
                        "SELECT lat, lon FROM observations WHERE src='app'"
                        " AND lat IS NOT NULL AND lon IS NOT NULL"
                        " AND (actor_node=? OR actor_node IS NULL) AND ts BETWEEN ? AND ?"
                        " ORDER BY ts DESC LIMIT 32", (int(actor), lo_s, hi_s)).fetchall()
                else:
                    rows = c.execute(
                        "SELECT lat, lon FROM observations WHERE src='app'"
                        " AND lat IS NOT NULL AND lon IS NOT NULL AND ts BETWEEN ? AND ?"
                        " ORDER BY ts DESC LIMIT 32", (lo_s, hi_s)).fetchall()
                return any(self._dist_ok(lat, lon, r["lat"], r["lon"]) for r in rows)
        except Exception:
            return False

    def _dist_ok(self, lat1, lon1, lat2, lon2) -> bool:
        if lat2 is None or lon2 is None:
            return False
        return _dist_m(lat1, lon1, lat2, lon2) <= self._radius

    def clear(self) -> None:
        self._entries.clear()
