#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""One-time migration (t_fe41818e): normalize observations.hops to CONSUMED hops.

Before this change the `hops` column meant different things per writer:
  * ingest.py (src='rf') stored hopStart — the packet's INITIAL hop budget
    (default 3 or 7), not the relays actually consumed.
  * web app reports (src='app') wrote a fabricated `hops: 1`.
  * web/native recon forwards (src='obs') already wrote hopStart - hopLimit
    (0 = direct) — these are correct and stay untouched.

The column now means ONLY consumed hops (0 = direct, NULL = unknown), so the
legacy rows must be NULLed rather than left lying: a max_hops filter would
otherwise read a 3/7 budget as "7 hops consumed" and hide all server-ear
evidence. True consumed values are unknowable after the fact — NULL (honest
"Unknown", MeshMonitor parity) is the correct answer.

Safety: WAL-checkpointed JSON backup first (labelled, beside the DB), then a
dry-run summary, then the UPDATE. Re-run is a no-op for already-correct rows.
"""

import json
import os
import shutil
import sqlite3
import sys
import time

DB = "/home/agent/wardriving-server/wardriving.db"


def main():
    db_path = os.environ.get("WARD_DB_FOR_HOPS_MIGRATION", DB)
    if not os.path.exists(db_path):
        print(f"DB not found: {db_path}")
        sys.exit(1)

    apply = "--apply" in sys.argv
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    # ── 1. backup (WAL checkpoint so the .db file is complete) ──────────────
    # Dry-run does NOT write a backup: it only counts what --apply would touch.
    if not apply:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        stamp = time.strftime("%Y%m%d-%H%M%S")
        bak = db_path + f".bak-hops-{stamp}.json"
        n_all = conn.execute("SELECT COUNT(*) c FROM observations").fetchone()["c"]
        with open(bak, "w") as f:
            for r in conn.execute("SELECT * FROM observations"):
                f.write(json.dumps(dict(r)) + "\n")
        print(f"backup: {bak} ({n_all} rows)")

    # ── 2. target rows ──────────────────────────────────────────────────────
    # rf rows whose stored value can't be a consumed count: 0 (old sentinel) or
    # > 2 are almost certainly hopStart budgets (default 3/7). A 1-carrying rf
    # row could be genuine direct-or-one-relay, but under the old writer it was
    # also indistinguishable from a budget — NULL is the only honest value.
    # app rows: the fabricated `hops: 1` from the web client (src='app').
    rows = conn.execute(
        "SELECT id, src, hops, actor_node, ts FROM observations "
        "WHERE (src='rf' AND (hops IS NULL OR hops = 0 OR hops > 1)) "
        "   OR  (src='app' AND hops IS NOT NULL)"
    ).fetchall()
    print(f"target rows to NULL: {len(rows)}")
    for r in rows[:5]:
        print(f"  # {r['id']} src={r['src']} hops={r['hops']} actor={r['actor_node']}")
    if len(rows) > 5:
        print(f"  … and {len(rows) - 5} more")

    if not apply:
        print("dry-run: not applied. Re-run with --apply")
        sys.exit(0)

    # ── 3. apply ────────────────────────────────────────────────────────────
    with conn:
        conn.execute(
            "UPDATE observations SET hops = NULL "
            "WHERE (src='rf' AND (hops IS NULL OR hops = 0 OR hops > 1)) "
            "   OR  (src='app' AND hops IS NOT NULL)"
        )
    left = conn.execute(
        "SELECT src, hops, COUNT(*) c FROM observations "
        "WHERE hops IS NOT NULL GROUP BY src, hops ORDER BY src, hops"
    ).fetchall()
    print("remaining non-NULL hops (should be src='obs' only):")
    for r in left:
        print(f"  src={r['src']} hops={r['hops']} count={r['c']}")
    nulls = conn.execute("SELECT COUNT(*) c FROM observations WHERE hops IS NULL").fetchone()["c"]
    print(f"NULL hops rows: {nulls}")
    conn.commit()
    print("done")


if __name__ == "__main__":
    main()
