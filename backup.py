#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Daily SQLite backup via sqlite3's online backup API (safe under WAL).

The source DB is configurable so the same script serves both layouts:

* systemd / in-tree:  <repo>/wardriving.db (default — unchanged behaviour)
* container:          /data/wardriving.db inside a Docker volume, run as
                      `docker run --rm -v <volume>:/data -v <dest>:/backup
                         wardriving:latest python /app/backup.py
                         --db /data/wardriving.db --dest /backup`
                      (the image ships backup.py; see Dockerfile). The
                      volume must be mounted read-WRITE: a WAL db opened
                      mode=ro still needs a writable -shm file.

Resolution order for the source DB: --db > $WARD_BACKUP_DB > $WARD_DB >
in-tree wardriving.db next to this script. Destination: --dest >
$WARD_BACKUP_DEST > ~/wardriving-backups. Retains the last KEEP_DAYS
snapshots in the destination.

Run manually:
    ~/wardriving-server/backup.sh            (wrapper)
Or directly:  ~/wardriving-server/.venv/bin/python ~/wardriving-server/backup.py
"""
import argparse
import os
import sqlite3
import sys
import time
from pathlib import Path

KEEP_DAYS = 14


def resolve_db(cli_db: str | None = None) -> Path:
    """Source DB: explicit arg > WARD_BACKUP_DB > WARD_DB > in-tree default."""
    for value in (cli_db, os.environ.get("WARD_BACKUP_DB"), os.environ.get("WARD_DB")):
        if value:
            return Path(value)
    return Path(__file__).resolve().parent / "wardriving.db"


def resolve_dest(cli_dest: str | None = None) -> Path:
    for value in (cli_dest, os.environ.get("WARD_BACKUP_DEST")):
        if value:
            return Path(value)
    return Path.home() / "wardriving-backups"


def run_backup(db: Path, dest: Path, keep_days: int = KEEP_DAYS) -> int:
    if not db.exists():
        print(f"no database at {db} — nothing to back up", flush=True)
        return 0
    dest.mkdir(parents=True, exist_ok=True)
    ts = time.strftime("%Y%m%d_%H%M")
    out = dest / f"wardriving_{ts}.db"
    tmp = dest / f"wardriving_{ts}.tmp"

    # sqlite3.Connection.backup() = official online backup API; the destination
    # is a consistent snapshot even while the live WAL db is being written.
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()

    # Verify the snapshot is intact before promoting it.
    check = sqlite3.connect(tmp).execute("PRAGMA integrity_check;").fetchone()[0]
    if check != "ok":
        tmp.unlink(missing_ok=True)
        print(f"backup integrity check FAILED: {check}", flush=True)
        return 1
    tmp.rename(out)
    # The destination connection may leave -shm/-wal sidecars behind.
    for sidecar in (Path(str(tmp) + "-shm"), Path(str(tmp) + "-wal")):
        sidecar.unlink(missing_ok=True)
    print(f"backup ok: {out}", flush=True)

    # Retain only the last KEEP_DAYS snapshots.
    now = time.time()
    for f in dest.glob("wardriving_*.db"):
        try:
            if now - f.stat().st_mtime > keep_days * 86400:
                f.unlink()
        except OSError:
            pass
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SQLite online backup (WAL-safe).")
    parser.add_argument("--db", help="source DB path (default: $WARD_BACKUP_DB, $WARD_DB, in-tree wardriving.db)")
    parser.add_argument("--dest", help="snapshot dir (default: $WARD_BACKUP_DEST, ~/wardriving-backups)")
    args = parser.parse_args(argv)
    return run_backup(resolve_db(args.db), resolve_dest(args.dest))


if __name__ == "__main__":
    sys.exit(main())
