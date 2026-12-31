# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Dot/cell refactor: migrate observations -> dots fact table.

Gregory's model (2026-12-04):
1. Record all initial tx/rx observations as DOTS (the fact table).
2. Record additional observations (acks, recon, ear) tied to those dots.
3. Views apply ladder logic: dot_top1 (per-dot), cell_summary (per-cell).
4. Playback = views with timestamp filters.

This script backfills the dots table from existing observations.
"""
import sqlite3
import sys
import time
from pathlib import Path

CELL_SIZE = 300.0


def latlon_to_cell(lat: float, lon: float, size: float = CELL_SIZE) -> tuple[int, int]:
    """Convert lat/lon to cell coordinates (matches wardriving.coverage)."""
    import math
    # Meters per degree longitude at reference latitude 43°N (Buffalo)
    m_per_deg_lon = math.pi * 6371000.0 / 180.0 * math.cos(math.radians(43.0))
    m_per_deg_lat = math.pi * 6371000.0 / 180.0
    
    # Cell coordinates (floor division)
    cell_x = math.floor((lon + 180) * m_per_deg_lon / size)
    cell_y = math.floor(lat * m_per_deg_lat / size)
    return (cell_x, cell_y)


def migrate(db_path: str, dry_run: bool = False):
    """Backfill dots table from observations."""
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    
    # Create dots table if it doesn't exist
    con.execute("""
        CREATE TABLE IF NOT EXISTS dots (
            dot_id INTEGER PRIMARY KEY,
            obs_id INTEGER NOT NULL UNIQUE,
            ts INTEGER NOT NULL,
            src TEXT NOT NULL,
            actor_node INTEGER,
            listener_node INTEGER,
            lat REAL,
            lon REAL,
            rssi REAL,
            snr REAL,
            hops INTEGER,
            client_acked INTEGER,
            client_heard INTEGER,
            pkt_id INTEGER,
            cell_x INTEGER,
            cell_y INTEGER,
            FOREIGN KEY (obs_id) REFERENCES observations(id)
        )
    """)
    con.execute("CREATE INDEX IF NOT EXISTS idx_dots_cell ON dots(cell_x, cell_y)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_dots_ts ON dots(ts)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_dots_actor ON dots(actor_node)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_dots_cell_ts ON dots(cell_x, cell_y, ts)")
    
    # Count existing
    obs_count = con.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
    dots_count = con.execute("SELECT COUNT(*) FROM dots").fetchone()[0]
    print(f"Observations: {obs_count}")
    print(f"Dots (existing): {dots_count}")
    
    if dots_count > 0:
        print(f"WARNING: dots table already has {dots_count} rows. Skipping backfill.")
        print("Use --force to rebuild from scratch.")
        if not dry_run:
            return
    
    # Backfill
    print(f"\nBackfilling dots from observations...")
    t0 = time.time()
    
    cursor = con.execute("""
        SELECT id, ts, src, actor_node, listener_node, lat, lon, 
               rssi, snr, hops, client_acked, client_heard, pkt_id
        FROM observations
        WHERE lat IS NOT NULL AND lon IS NOT NULL
    """)
    
    inserted = 0
    for row in cursor:
        cell_x, cell_y = latlon_to_cell(row['lat'], row['lon'])
        con.execute("""
            INSERT INTO dots (dot_id, obs_id, ts, src, actor_node, listener_node,
                            lat, lon, rssi, snr, hops, client_acked, client_heard,
                            pkt_id, cell_x, cell_y)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            row['id'],  # dot_id = obs_id for now (1:1 mapping)
            row['id'],
            row['ts'],
            row['src'],
            row['actor_node'],
            row['listener_node'],
            row['lat'],
            row['lon'],
            row['rssi'],
            row['snr'],
            row['hops'],
            row['client_acked'],
            row['client_heard'],
            row['pkt_id'],
            cell_x,
            cell_y,
        ))
        inserted += 1
        if inserted % 10000 == 0:
            print(f"  Inserted {inserted} rows...")
    
    con.commit()
    t1 = time.time()
    
    final_count = con.execute("SELECT COUNT(*) FROM dots").fetchone()[0]
    print(f"\nBackfill complete: {inserted} rows inserted in {t1-t0:.1f}s")
    print(f"Dots table now has {final_count} rows")
    
    # Verify
    print(f"\nVerification:")
    print(f"  Observations: {obs_count}")
    print(f"  Dots: {final_count}")
    print(f"  Match: {'YES' if obs_count == final_count else 'NO'}")
    
    # Sample query
    print(f"\nSample cell_summary query:")
    result = con.execute("""
        SELECT cell_x, cell_y, COUNT(*) as n,
               MAX(CASE WHEN src = 'rf' AND rssi > -128 AND rssi < 0 THEN 1 ELSE 0 END) as has_rf,
               MAX(client_acked) as acked,
               MAX(client_heard) as heard
        FROM dots
        GROUP BY cell_x, cell_y
        LIMIT 5
    """).fetchall()
    for row in result:
        print(f"  ({row['cell_x']},{row['cell_y']}): {row['n']} obs, rf={row['has_rf']}, acked={row['acked']}, heard={row['heard']}")


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default="wardriving.db", help="SQLite database path")
    ap.add_argument("--dry-run", action="store_true", help="Show what would be done")
    ap.add_argument("--force", action="store_true", help="Rebuild dots table from scratch")
    args = ap.parse_args()
    
    if args.force:
        con = sqlite3.connect(args.db)
        con.execute("DROP TABLE IF EXISTS dots")
        con.commit()
        print("Dropped existing dots table.")
    
    migrate(args.db, args.dry_run)