# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Configurable coverage-ladder order (single source of truth).

The map's coverage ladder, low rung -> high rung, is normally::

    DROP < DEAD/TX/DISC/TRACE < RX < YELLOW < TEAL < GREEN

For BENCH TESTING the observer tier can be swapped to the TOP so a cell that has
already reached GREEN can still be pushed higher (to TEAL) by an observer
observation. That lets the same cell be cycled through the whole ladder many
times with only a config change — no clearing of grid data between runs.

Selection is the ``WARD_LADDER`` env var:

    green_top  (default, shipping)  ... YELLOW < TEAL < GREEN    (GREEN on top)
    teal_top   (bench)              ... RX < YELLOW < GREEN < TEAL   (TEAL on top)

Only the RELATIVE ORDER of the observer tiers vs the server-heard tiers changes;
every status keeps its own colour, and the ladder is monotone (a cell only ever
climbs — nothing here demotes a cell).
"""

import os

from . import db as _db

GREEN_TOP = "green_top"
TEAL_TOP = "teal_top"

# status -> rung (higher == further up the ladder)
_RANKS = {
    GREEN_TOP: {
        _db.COV_DROP: 0,
        _db.COV_CO_TRAVEL: 0,          # RETIRED 2026-11-28: never served; a
                                       # stale cached 10 can never win a cell
        _db.COV_DEAD: 1, _db.COV_TX: 1, _db.COV_DISC: 1, _db.COV_TRACE: 1,
        _db.COV_RX: 2,
        _db.COV_OBS_YELLOW: 3,
        _db.COV_OBS_TEAL: 4,
        _db.COV_BIDIR: 5,
    },
    TEAL_TOP: {
        _db.COV_DROP: 0,
        _db.COV_CO_TRAVEL: 0,          # RETIRED 2026-11-28: never served; a
                                       # stale cached 10 can never win a cell
        _db.COV_DEAD: 1, _db.COV_TX: 1, _db.COV_DISC: 1, _db.COV_TRACE: 1,
        _db.COV_RX: 2,
        _db.COV_OBS_YELLOW: 3,
        _db.COV_BIDIR: 4,
        _db.COV_OBS_TEAL: 5,
    },
}

# statuses that count as "covered" (green) for the smart-ping skip decision.
# Shipped order: RX(cyan) is NOT proven — only TEAL (observer-confirmed) and
# BIDIR/GREEN (server-heard) let the pinger rest (user 2026-10-11: "teal =
# proven for skip"; cyan means only 'heard', keep probing). Bench teal_top
# keeps the same covered set (TEAL is the top there, always covered).
_GREEN_SET = {
    GREEN_TOP: {_db.COV_BIDIR, _db.COV_OBS_TEAL},
    TEAL_TOP: {_db.COV_BIDIR, _db.COV_OBS_TEAL},
}


def order_name() -> str:
    """Active order name from WARD_LADDER (unknown/blank -> default)."""
    v = (os.environ.get("WARD_LADDER") or "").strip().lower()
    return v if v in _RANKS else GREEN_TOP


def _ranks() -> dict:
    return _RANKS[order_name()]


def order() -> list:
    """Statuses from the lowest rung to the highest, for the active order."""
    r = _ranks()
    return sorted(r.keys(), key=lambda s: r[s])


def rank(status) -> int:
    """Ladder rung of a status (unknown statuses sort below DROP)."""
    r = _ranks()
    return r.get(status, -1)


def top():
    """The highest rung's status for the active order."""
    r = _ranks()
    return max(r.keys(), key=lambda s: r[s])


def is_top(status) -> bool:
    return status == top()


def green_set() -> set:
    """Statuses that count as 'covered' for the active order."""
    return set(_GREEN_SET[order_name()])


def best(*statuses):
    """Highest-ranked status among the arguments (None-tolerant).

    This is the order-aware promotion primitive: a cell's next status is
    ``best(previous, candidate)`` so it climbs and never demotes.
    """
    cand = [s for s in statuses if s is not None]
    if not cand:
        return None
    return max(cand, key=lambda s: rank(s))


def as_payload() -> dict:
    """Serialisable description for the client (GET /api/ladder)."""
    return {"name": order_name(), "order": order(), "green_set": sorted(green_set())}
