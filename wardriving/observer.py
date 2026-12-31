# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Client-observer mode — BENCH-TEST ONLY; easy to switch off / remove (G25).

A wardriving CLIENT can act as an OBSERVER: on hearing another node's wardriving
report on RF it forwards that observation to the server over the internet
(websocket/REST), extending coverage where the server's own RF ear cannot reach.

Everything here is gated by ONE of two env vars and is a no-op when off:
  * ``WARD_OBSERVER``  = on/off (default OFF)
  * ``WARD_OBSERVERS`` = explicit node-id whitelist ("0xdead,12345")

The whole feature can be deleted by dropping this file + tests/test_observer.py
and reverting the ``[observer-mode]`` touch-points. No core path depends on it.
"""
from __future__ import annotations

import math
import os
import threading
import time
from collections import defaultdict, deque

from . import db as _db

# ── master toggle (ENV ONLY; default OFF) ─────────────────────────────
_OFF = {"", "0", "off", "false", "no", "disabled", "disable", "none"}


def _is_off(val: str | None) -> bool:
    return (val or "").strip().lower() in _OFF


def active_nodes() -> frozenset:
    """Node ids explicitly whitelisted via ``WARD_OBSERVERS`` (hex or decimal)."""
    out: set[int] = set()
    for tok in (os.environ.get("WARD_OBSERVERS", "") or "").replace(";", ",").split(","):
        tok = tok.strip()
        if not tok or _is_off(tok):
            continue
        try:
            out.add(int(tok, 0))
        except ValueError:
            continue
    return frozenset(out)


def enabled() -> bool:
    """Observer mode is on iff WARD_OBSERVER is truthy OR WARD_OBSERVERS names a node."""
    return (not _is_off(os.environ.get("WARD_OBSERVER"))) or bool(active_nodes())


# ── server-side stationary inference (drift allowance ~a grid square) ──
STATIONARY_RADIUS_M = 450.0        # ~1.5x a 300 m cell (+ minor GPS drift)
STATIONARY_WINDOW_MS = 900_000     # 15 min look-back
STATIONARY_MIN_FIXES = 3           # fewer than this cannot prove a fixed spot
_EARTH_R = 6371000.0


def _dist_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2.0))
    return _EARTH_R * math.hypot(dlat, dlon)


def is_stationary(positions: list[dict], now_ms: int | None = None,
                  window_ms: int = STATIONARY_WINDOW_MS,
                  radius_m: float = STATIONARY_RADIUS_M,
                  min_fixes: int = STATIONARY_MIN_FIXES) -> bool:
    """True if the observer held one spot (within ``radius_m``) over the window.

    ``positions`` = ``{lat, lon[, ts]}`` oldest→newest. With per-fix ``ts`` the
    set is windowed to ``now_ms``; without it the whole list is used. Fewer than
    ``min_fixes`` fixes cannot establish a fixed location → False (unknown ==
    moving, the conservative default so an unproven observer never earns GREEN).
    """
    pts = [p for p in positions
           if p and p.get("lat") is not None and p.get("lon") is not None]
    if len(pts) < min_fixes:
        return False
    if any(p.get("ts") is not None for p in pts) and now_ms is not None:
        pts = [p for p in pts if now_ms - (p.get("ts") or now_ms) <= window_ms]
        if len(pts) < min_fixes:
            return False
    anchor = pts[0]
    return all(_dist_m(anchor["lat"], anchor["lon"], p["lat"], p["lon"]) <= radius_m
               for p in pts)


# ── tier classification (the colour decision) ─────────────────────────
def classify_tier(*, server_heard: bool = False,
                  observer_stationary: bool = False,
                  observed_stationary: bool = False,
                  relay_node: int | None = None,
                  relay_is_recon: bool = False,
                  relay_stationary: bool = False) -> int:
    """Map confirmation evidence to a coverage status.

    Every wardriver is ALSO an observer, so one observation has TWO parties:
    the observer (who forwarded it) and the observed (who reported it).

      server heard                   -> GREEN  (COV_BIDIR; never demoted)
      EITHER party held a fixed spot -> TEAL   (COV_OBS_TEAL)
      BOTH parties were moving       -> YELLOW (COV_OBS_YELLOW; caution)

    Unknown mobility counts as moving (the conservative default), so a pair
    that cannot be proven fixed paints YELLOW — the transient-encounter case:
    neither node is likely to still be there to relay traffic later.

    HOP LOGIC (user model 2026-10-28): when the recon node heard the ping via
    a relay, the relaying node (``relay_node``, MeshPacket.relay_node) is a
    THIRD observer in the path — proof of an independent observer -> TEAL,
    UNLESS that relaying node is itself a MOVING recon node (a transient
    observer, caution) -> YELLOW. An unknown/stationary relay -> TEAL. The hop
    tier COMBINES with the pair-mobility tier by taking the highest ladder
    rung: a hop can only raise the confidence, never lower it.
    """
    from . import ladder as _ladder
    pair_tier = _db.COV_OBS_YELLOW
    if server_heard:
        return _db.COV_BIDIR
    if observer_stationary or observed_stationary:
        pair_tier = _db.COV_OBS_TEAL
    if relay_node is None or relay_node == 0 or relay_node < 0:
        return pair_tier
    hop_tier = (_db.COV_OBS_YELLOW
                if (relay_is_recon and not relay_stationary)
                else _db.COV_OBS_TEAL)
    return _ladder.best(pair_tier, hop_tier) or pair_tier


# ── glyph authority (server chooses; the client only ever transmits) ───
GLYPH_FIRST = "\u2705"          # ✅ white heavy check — first report greening a cell
GLYPH_REPEAT = "\U0001F44D"     # 👍 thumbs up — subsequent valid report


TIER_COLORS = {
    _db.COV_OBS_TEAL: "#ff8c00",     # BENCH: teal rendered ORANGE so it is easy to
                                     # spot on the map (was "#20c997"); revert for long-term
    _db.COV_OBS_YELLOW: "#fadb14",   # yellow — both parties moving (transient, caution)
}


def tier_color(status: int) -> str:
    return TIER_COLORS.get(status, "#8a8f98")


def choose_glyph(first_in_cell: bool) -> str:
    """The server's ✅/👍 criteria. Observers NEVER choose; they are told."""
    return GLYPH_FIRST if first_in_cell else GLYPH_REPEAT


# ── position sanity (R1: pre-GPS-lock / implausible outlier pings) ─────
IMPLAUSIBLE_M = 30_000.0        # >~18 mi between own-fix and reported pos


def is_implausible_pair(lat, lon, obs_lat, obs_lon, hops=None,
                        max_m: float = IMPLAUSIBLE_M) -> bool:
    """True when a report is geometrically implausible and must be distrusted.

    No observer own-fix -> implausible. Distance between the sender's reported
    position and the observer's own position beyond ``max_m`` -> implausible.
    Hop count is informational only and never penalises a real multi-hop obs.
    """
    if obs_lat is None or obs_lon is None:
        return True
    if lat is None or lon is None:
        return True
    return _dist_m(lat, lon, obs_lat, obs_lon) > max_m


# ── self-observation exclusion ────────────────────────────────────────
def is_self_observation(actor_node, observer_node) -> bool:
    if actor_node is None or observer_node is None:
        return False
    try:
        return int(actor_node) == int(observer_node)
    except (TypeError, ValueError):
        return False


# ── per-observer trust: rate cap + reliability track record ───────────
def is_recon_node(conn, node, now_ms: int | None = None) -> bool:
    """True when a node is a RECON (observer-mode participant).

    A node is a recon iff it has posted at least one observation as an
    observer (src='obs', or observer_role in recon/observer) — the whitelist
    (WARD_OBSERVERS) or the record itself. A relay node that only ever passes
    packets through (never observes) is NOT a recon: it is an anonymous
    third party — still proof of another observer (TEAL), but its mobility is
    unknown so it can never be the 'moving recon -> YELLOW' case.
    """
    if node is None:
        return False
    row = conn.execute(
        "SELECT 1 FROM observations WHERE (src='obs' OR observer_role IN ('recon','observer')) "
        "AND listener_node=? LIMIT 1", (int(node),)).fetchone()
    return row is not None
def _max_per_min() -> int:
    try:
        return max(1, int(os.environ.get("WARD_OBS_RATE_MAX_PER_MIN", "120")))
    except (TypeError, ValueError):
        return 120


class ObserverTrust:
    """Rate cap (obs/observer/minute) + reliability grading (trust E/F).

    Reliability = agreement with server ground truth on events BOTH heard.
    Below ``min_samples`` overlap the observer is 'unbound' (unknown, neutral);
    then <30% agreement = 'quarantined', <70% = 'downweight', else 'ok'.
    """

    def __init__(self, max_per_min: int | None = None,
                 downweight_below: float = 0.70,
                 quarantine_below: float = 0.30,
                 min_samples: int = 20):
        self.max_per_min = int(max_per_min) if max_per_min else _max_per_min()
        self.downweight_below = downweight_below
        self.quarantine_below = quarantine_below
        self.min_samples = int(min_samples)
        self._lock = threading.Lock()
        self._hits: dict[object, deque] = defaultdict(deque)
        self._agree: dict[object, list[int]] = defaultdict(lambda: [0, 0])

    def accept(self, node_id, ts_ms: int, window_ms: int = 60_000) -> bool:
        with self._lock:
            dq = self._hits[node_id]
            cutoff = ts_ms - window_ms
            while dq and dq[0] < cutoff:
                dq.popleft()
            if len(dq) >= self.max_per_min:
                return False
            dq.append(ts_ms)
            return True

    def grade(self, node_id, ok: bool) -> None:
        with self._lock:
            a = self._agree[node_id]
            a[1] += 1
            if ok:
                a[0] += 1

    def status(self, node_id) -> str:
        with self._lock:
            ok, total = self._agree.get(node_id, [0, 0])
        if total < self.min_samples:
            return "unbound"
        rate = ok / total
        if rate < self.quarantine_below:
            return "quarantined"
        if rate < self.downweight_below:
            return "downweight"
        return "ok"

    def weight(self, node_id) -> float:
        """Trust multiplier applied to an observer's claims at ingest."""
        return {"ok": 1.0, "unbound": 0.5, "downweight": 0.5, "quarantined": 0.0
                }.get(self.status(node_id), 0.0)


# process-wide trust ledger (in-memory; bench-test scope)
TRUST = ObserverTrust()


def note(node_num=None, ok: bool | None = None, ts_ms: int | None = None) -> bool:
    """Rate-limit an observation (optionally grade it). True = admitted."""
    ts = int(ts_ms if ts_ms is not None else time.time() * 1000)
    admitted = TRUST.accept(node_num, ts)
    if admitted and ok is not None:
        TRUST.grade(node_num, ok)
    return admitted
