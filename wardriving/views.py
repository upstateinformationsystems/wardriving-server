# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Coverage ladder views: dot_top1 + cell_summary.

Gregory's model (2026-12-04):
- dot_top1: per-dot ladder state (MAX rung per dot_id)
- cell_summary: per-cell aggregate (MAX rung per cell_x, cell_y)
- Foreign RF gate: only client actors (src='app') can paint cells

Ladder (low -> high):
  DROP(0) < DISC(6) < RX(5) < TEAL(8) < BIDIR(1)

Usage:
  from wardriving.views import create_views
  create_views(conn)  # creates dot_top1 + cell_summary views
"""
import sqlite3

# Coverage status vocabulary (from db.py)
COV_DROP = 0
COV_RX = 5
COV_BIDIR = 1
COV_DISC = 6
COV_TEAL = 8
COV_YELLOW = 9

# Ladder ranks (higher = further up)
LADDER_RANK = {
    COV_DROP: 0,
    COV_DISC: 1,
    COV_RX: 2,
    COV_YELLOW: 3,
    COV_TEAL: 4,
    COV_BIDIR: 5,
}


def create_views(conn: sqlite3.Connection):
    """Create dot_top1 + cell_summary views."""
    
    # View 1: dot_top1 — per-dot ladder state
    # Each dot gets a status based on its evidence:
    # - If src='rf' with usable rssi (-128 < rssi < 0): BIDIR (green)
    # - If client_acked: RX (cyan)
    # - If client_heard: DISC (purple)
    # - Otherwise: DROP (red)
    conn.execute("""
        CREATE VIEW IF NOT EXISTS dot_top1 AS
        SELECT 
            dot_id,
            ts,
            src,
            actor_node,
            lat,
            lon,
            cell_x,
            cell_y,
            rssi,
            snr,
            hops,
            client_acked,
            client_heard,
            pkt_id,
            CASE 
                WHEN src = 'rf' AND rssi > -128 AND rssi < 0 THEN 1  -- BIDIR
                WHEN client_acked = 1 THEN 5  -- RX
                WHEN client_heard = 1 THEN 6  -- DISC
                ELSE 0  -- DROP
            END as status
        FROM dots
    """)
    
    # View 2: cell_summary — per-cell aggregate
    # Foreign RF gate: only client actors (src='app') can paint cells
    # Cell status = MAX ladder rank of all dots in the cell
    conn.execute("""
        CREATE VIEW IF NOT EXISTS cell_summary AS
        SELECT 
            cell_x,
            cell_y,
            COUNT(*) as sample_count,
            MAX(CASE 
                WHEN src = 'rf' AND rssi > -128 AND rssi < 0 THEN 1
                WHEN client_acked = 1 THEN 5
                WHEN client_heard = 1 THEN 6
                ELSE 0
            END) as status,
            MAX(CASE WHEN src = 'rf' AND rssi > -128 AND rssi < 0 THEN rssi END) as max_rssi,
            MAX(client_acked) as acked,
            MAX(client_heard) as heard,
            MIN(ts) as first_ts,
            MAX(ts) as last_ts
        FROM dots
        WHERE actor_node IN (
            SELECT DISTINCT actor_node 
            FROM dots 
            WHERE src = 'app'
        )
        GROUP BY cell_x, cell_y
    """)
    
    conn.commit()


def drop_views(conn: sqlite3.Connection):
    """Drop the views (for migration/testing)."""
    conn.execute("DROP VIEW IF EXISTS cell_summary")
    conn.execute("DROP VIEW IF EXISTS dot_top1")
    conn.commit()


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default="wardriving.db", help="SQLite database path")
    ap.add_argument("--drop", action="store_true", help="Drop views instead of creating")
    args = ap.parse_args()
    
    con = sqlite3.connect(args.db)
    if args.drop:
        drop_views(con)
        print("Dropped views: dot_top1, cell_summary")
    else:
        create_views(con)
        print("Created views: dot_top1, cell_summary")
        
        # Quick test
        result = con.execute("SELECT COUNT(*) FROM cell_summary").fetchone()
        print(f"cell_summary: {result[0]} cells")
        
        result = con.execute("SELECT COUNT(*) FROM dot_top1").fetchone()
        print(f"dot_top1: {result[0]} dots")