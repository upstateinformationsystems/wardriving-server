#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""
Wardriving Server v0.4.0 Migration Script

Adds pkt_id and graded_ts columns to ward_dots table for dot-only grid model.

Usage:
    python migrate_v0.4.0.py [database_path]
    
    Default database_path: ./wardriving.db
"""

import sqlite3
import sys
import os
from datetime import datetime

def migrate(db_path: str) -> bool:
    """Run migration. Returns True on success."""
    
    if not os.path.exists(db_path):
        print(f"Error: Database not found: {db_path}")
        return False
    
    # Backup first
    backup_path = f"{db_path}.backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    print(f"Backing up database to {backup_path}...")
    
    try:
        import shutil
        shutil.copy2(db_path, backup_path)
        print(f"✓ Backup created")
    except Exception as e:
        print(f"Error creating backup: {e}")
        return False
    
    # Connect and migrate
    print(f"\nMigrating {db_path}...")
    
    try:
        conn = sqlite3.connect(db_path)
        c = conn.cursor()
        
        # Check current schema
        c.execute("PRAGMA table_info(ward_dots)")
        columns = [col[1] for col in c.fetchall()]
        
        print(f"Current columns: {', '.join(columns)}")
        
        # Add pkt_id if missing
        if 'pkt_id' not in columns:
            print("Adding pkt_id column...")
            c.execute("ALTER TABLE ward_dots ADD COLUMN pkt_id INTEGER")
            print("✓ pkt_id added")
        else:
            print("✓ pkt_id already exists")
        
        # Add graded_ts if missing
        if 'graded_ts' not in columns:
            print("Adding graded_ts column...")
            c.execute("ALTER TABLE ward_dots ADD COLUMN graded_ts INTEGER")
            print("✓ graded_ts added")
        else:
            print("✓ graded_ts already exists")
        
        # Create indexes
        print("\nCreating indexes...")
        c.execute("CREATE INDEX IF NOT EXISTS idx_ward_dots_pkt ON ward_dots(pkt_id)")
        print("✓ idx_ward_dots_pkt created")
        
        c.execute("CREATE INDEX IF NOT EXISTS idx_ward_dots_graded ON ward_dots(graded_ts)")
        print("✓ idx_ward_dots_graded created")
        
        conn.commit()
        conn.close()
        
        print("\n✓ Migration complete!")
        print(f"Backup saved to: {backup_path}")
        return True
        
    except Exception as e:
        print(f"\n✗ Migration failed: {e}")
        print(f"Database unchanged. Backup at: {backup_path}")
        return False

if __name__ == "__main__":
    db_path = sys.argv[1] if len(sys.argv) > 1 else "./wardriving.db"
    
    print("=" * 60)
    print("Wardriving Server v0.4.0 Migration")
    print("Dot-Only Grid Model - Add pkt_id + graded_ts columns")
    print("=" * 60)
    print()
    
    success = migrate(db_path)
    sys.exit(0 if success else 1)