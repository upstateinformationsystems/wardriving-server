# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Community stats (F5): first-mapped leaderboard + contribution dashboards.

"First-mapped" credit: the earliest observation that landed in a cell gets
the mapper credit ("First-Mapped Grid Squares" concept). Computed
from raw observations at 300 m so historical data works without backfill.
"""
from __future__ import annotations

import time
from collections import defaultdict

from .coverage import DEFAULT_CELL_SIZE_M, latlon_to_cell


def _mapper_key(row) -> tuple[str, str | None]:
    """Attribution key for an observation row."""
    if row["src"] == "rf":
        return ("server", None)
    if row["app_id"]:
        return ("client", row["app_id"])
    return ("anon", None)


def compute_leaderboard(db, cell_size: float = DEFAULT_CELL_SIZE_M,
                        limit: int = 50) -> dict:
    """Leaderboard rows + total distinct first-mapped cells."""
    with db.conn() as c:
        rows = c.execute(
            "SELECT src, app_id, actor_node, lat, lon, MIN(ts) first_seen "
            "FROM observations WHERE lat IS NOT NULL AND lon IS NOT NULL "
            "GROUP BY cell_hint" if False else
            "SELECT src, app_id, actor_node, lat, lon, ts FROM observations "
            "WHERE lat IS NOT NULL AND lon IS NOT NULL ORDER BY ts ASC"
        ).fetchall()

    # cell -> earliest mapper
    first: dict[tuple[int, int], tuple[str, str | None]] = {}
    stats: dict[tuple[str, str | None], dict] = defaultdict(
        lambda: {"observations": 0, "cells_touched": set(),
                 "first_mapped": 0, "last_ts": 0})
    for r in rows:
        key = _mapper_key(r)
        cx, cy = latlon_to_cell(r["lat"], r["lon"], cell_size)
        s = stats[key]
        s["observations"] += 1
        s["cells_touched"].add((cx, cy))
        s["last_ts"] = max(s["last_ts"], r["ts"])
        if (cx, cy) not in first:
            first[(cx, cy)] = key
            s["first_mapped"] += 1

    board = []
    for key, s in stats.items():
        kind, name = key
        board.append({
            "kind": kind,
            "name": name or kind,
            "observations": s["observations"],
            "cells_touched": len(s["cells_touched"]),
            "first_mapped_cells": s["first_mapped"],
            "last_ts": s["last_ts"],
        })
    board.sort(key=lambda d: (-d["first_mapped_cells"], -d["observations"]))
    return {
        "ok": True,
        "cell_size": cell_size,
        "total_first_mapped": len(first),
        "leaderboard": board[:limit],
    }


def compute_contributions(db, client_name: str,
                          cell_size: float = DEFAULT_CELL_SIZE_M) -> dict:
    """Per-client dashboard: their own numbers vs the whole map."""
    board = compute_leaderboard(db, cell_size=cell_size, limit=10_000)
    mine = next((r for r in board["leaderboard"] if r["name"] == client_name), None)
    return {
        "ok": True,
        "client": client_name,
        "mine": mine or {"observations": 0, "cells_touched": 0,
                         "first_mapped_cells": 0},
        "map_totals": {
            "first_mapped_cells": board["total_first_mapped"],
            "mappers": len(board["leaderboard"]),
        },
        "rank": (board["leaderboard"].index(mine) + 1) if mine else None,
    }


def collect_nodes(db) -> dict[int, dict]:
    """All nodes with a position, by nodenum (for topology links)."""
    out = {}
    for r in db.nodes(limit=500):
        d = dict(r)
        if d.get("last_lat") is None or d.get("last_lon") is None:
            continue
        out[r["node_num"]] = d
    return out


def compute_topology(db, node: int | None = None,
                     cell_size: float = DEFAULT_CELL_SIZE_M) -> dict:
    """Mesh topology: node-to-node heard links + a node's coverage footprint.

    A "heard link" A→B exists when observations record B (actor_node) as heard
    by A (listener_node). We return one edge per distinct (listener, actor) pair
    with sample count + strength, plus each node's position for drawing.

    If `node` is given, also return the set of grid cells that node's
    transmissions were heard in (its "repeater coverage" footprint).
    """
    nodes = collect_nodes(db)
    with db.conn() as c:
        rows = c.execute(
            "SELECT listener_node, actor_node, lat, lon, rssi, ts "
            "FROM observations "
            "WHERE listener_node IS NOT NULL AND actor_node IS NOT NULL "
            "AND listener_node != actor_node"
        ).fetchall()

    links: dict[tuple[int, int], dict] = {}
    for r in rows:
        ln, an = r["listener_node"], r["actor_node"]
        if ln not in nodes or an not in nodes:
            continue          # both ends need a position to draw a line
        key = (ln, an)
        e = links.setdefault(key, {"count": 0, "last_ts": 0, "best_rssi": None})
        e["count"] += 1
        e["last_ts"] = max(e["last_ts"], r["ts"] or 0)
        if r["rssi"] is not None:
            e["best_rssi"] = r["rssi"] if e["best_rssi"] is None \
                else max(e["best_rssi"], r["rssi"])

    links_out = []
    for (ln, an), e in links.items():
        links_out.append({
            "from": ln, "to": an, "count": e["count"],
            "last_ts": e["last_ts"], "best_rssi": e["best_rssi"],
        })
    links_out.sort(key=lambda x: -x["count"])

    out = {
        "ok": True,
        "node": node,
        "nodes": [
            {"node_num": n["node_num"], "lat": n["last_lat"], "lon": n["last_lon"],
             "long_name": n.get("long_name"), "short_name": n.get("short_name")}
            for n in nodes.values()
        ],
        "links": links_out,
    }

    if node is not None:
        # Repeater coverage = cells that node's transmissions were heard in.
        with db.conn() as c:
            obs = c.execute(
                "SELECT lat, lon, rssi, ts FROM observations "
                "WHERE actor_node=? AND lat IS NOT NULL AND lon IS NOT NULL",
                (node,),
            ).fetchall()
        cells: dict[tuple[int, int], dict] = {}
        for o in obs:
            cx, cy = latlon_to_cell(o["lat"], o["lon"], cell_size)
            cc = cells.setdefault((cx, cy), {"sample_count": 0, "last_ts": 0,
                                             "best_rssi": None})
            cc["sample_count"] += 1
            cc["last_ts"] = max(cc["last_ts"], o["ts"] or 0)
            if o["rssi"] is not None:
                cc["best_rssi"] = o["rssi"] if cc["best_rssi"] is None \
                    else max(cc["best_rssi"], o["rssi"])
        out["coverage_cells"] = [
            {"cell_x": cx, "cell_y": cy, "cell_size": cell_size,
             "sample_count": c["sample_count"], "last_ts": c["last_ts"],
             "best_rssi": c["best_rssi"]}
            for (cx, cy), c in cells.items()
        ]
    return out


# ── Metric leaderboards (explored / confirmed / recon) ──────────────────────
# Per-node ranks computed from raw observations. See PLAN.leaderboard.md.
# Extension point: add compute_*_board(db, ...) returning {metric,title,unit,
# value_by_node} and register it in BOARDS; new keys (season, conquest_<region>)
# append to the `boards` dict without breaking clients.

def _node_labels(db) -> dict[int, str]:
    labels: dict[int, str] = {}
    with db.conn() as c:
        for r in c.execute("SELECT node_num, short_name, long_name FROM nodes").fetchall():
            nm = (r["short_name"] or "").strip() or (r["long_name"] or "").strip()
            if not nm:
                nm = "!%08X" % (r["node_num"] & 0xFFFFFFFF)
            labels[r["node_num"]] = nm
    return labels


def _label(labels: dict[int, str], node: int) -> str:
    return labels.get(node) or "!%08X" % (node & 0xFFFFFFFF)


def _ranked(value_by_node: dict[int, int], labels: dict[int, str]) -> list[dict]:
    ranked = sorted(value_by_node.items(), key=lambda kv: (-kv[1], kv[0]))
    return [{"rank": i + 1, "node": n, "name": _label(labels, n), "value": v}
            for i, (n, v) in enumerate(ranked)]


def _board(metric: str, title: str, unit: str, value_by_node: dict[int, int],
           labels: dict[int, str], me, top: int = 5) -> dict:
    """Rows already encode the top-4+you / top-5 rule so clients render identically."""
    ranked = _ranked(value_by_node, labels)
    total = len(ranked)
    you = {"present": False, "rank": None, "value": 0, "name": None, "node": None}
    if me is not None:
        idx = next((i for i, d in enumerate(ranked) if d["node"] == me), None)
        if idx is not None:
            you = {"present": True, "rank": ranked[idx]["rank"],
                   "value": ranked[idx]["value"], "name": ranked[idx]["name"], "node": me}
        else:
            you = {"present": True, "rank": None,
                   "value": int(value_by_node.get(me, 0)),
                   "name": _label(labels, me), "node": me}
    if me is None:
        rows = [dict(d, you=False) for d in ranked[:5]]
    elif you["rank"] is not None and you["rank"] <= 5:
        rows = [dict(d, you=(d["node"] == me)) for d in ranked[:5]]
    else:
        rows = [dict(d, you=False) for d in ranked[:4]]
        rows.append({"rank": you["rank"], "node": me,
                     "name": you["name"], "value": you["value"], "you": True})
    return {"metric": metric, "title": title, "unit": unit,
            "total_participants": total, "you": you, "rows": rows}


def compute_metric_boards(db, me=None, cell_size: float = DEFAULT_CELL_SIZE_M,
                          top: int = 5, boards: list[str] | None = None) -> dict:
    """Rank every node on explored / confirmed / recon from raw observations.

    explored  = distinct cells the node appeared in (actor_node, has position).
    confirmed = distinct cells where the node was confirmed by the SERVER
                (src='rf') or an OBSERVER (observer_role recon/observer).
    recon     = recon/observer observations the node FORWARDED (listener_node=N).
    """
    me_i = None
    if me not in (None, "", "null"):
        try:
            me_i = int(me, 0) if isinstance(me, str) else int(me)
        except (TypeError, ValueError):
            me_i = None
    # `me` may instead be an authenticated client_id (apps know their client id
    # more readily than their meshtastic node number) -> resolve to the node
    # that client reports for most.
    if me_i is None and isinstance(me, str) and me:
        with db.conn() as c:
            r = c.execute(
                "SELECT actor_node FROM observations WHERE client_id=? "
                "AND actor_node IS NOT NULL GROUP BY actor_node "
                "ORDER BY COUNT(*) DESC LIMIT 1", (me,)).fetchone()
        if r:
            me_i = r["actor_node"]
    labels = _node_labels(db)
    explored: dict[int, set] = {}
    confirmed: dict[int, set] = {}
    recon: dict[int, int] = {}
    want = boards or list(BOARDS)
    with db.conn() as c:
        for r in c.execute(
            "SELECT src, actor_node, listener_node, observer_role, lat, lon "
            "FROM observations "
            "WHERE actor_node IS NOT NULL OR listener_node IS NOT NULL"
        ).fetchall():
            src, actor, ln, role = r["src"], r["actor_node"], r["listener_node"], r["observer_role"]
            lat, lon = r["lat"], r["lon"]
            cell = latlon_to_cell(lat, lon, cell_size) if (lat is not None and lon is not None) else None
            if "explored" in want and actor is not None and cell is not None:
                explored.setdefault(actor, set()).add(cell)
            if "confirmed" in want and actor is not None and cell is not None \
                    and (src == "rf" or role in ("recon", "observer")):
                confirmed.setdefault(actor, set()).add(cell)
            if "recon" in want and src == "obs" and role in ("recon", "observer") and ln is not None:
                recon[ln] = recon.get(ln, 0) + 1
    out = {}
    if "explored" in want:
        out["explored"] = _board("explored", "Explored cells", "cells",
                                 {k: len(v) for k, v in explored.items()}, labels, me_i, top)
    if "confirmed" in want:
        out["confirmed"] = _board("confirmed", "Confirmed cells", "cells",
                                  {k: len(v) for k, v in confirmed.items()}, labels, me_i, top)
    if "recon" in want:
        out["recon"] = _board("recon", "Recon forwarded", "reports",
                              dict(recon), labels, me_i, top)
    return {"ok": True, "cell_size": cell_size, "asof_ms": int(time.time() * 1000),
            "me": me_i, "boards": out}


# Registry of built-in boards; future seasons/conquest append here.
BOARDS = ["explored", "confirmed", "recon"]
