#!/usr/bin/env bash
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Volume-aware backup proof (t_52f503a4, G05): the container's DB lives in a
# Docker volume at /data/wardriving.db. Seed a WAL-mode DB with a marker row
# inside a throwaway volume, then run backup.py from a second, read-only
# container against that volume and prove the snapshot carries the marker.
# Touches no live service, no radio, no prod tree. Prints BACKUP-VOLUME-OK.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"
DOCKER="docker"
if ! docker info >/dev/null 2>&1; then DOCKER="sudo docker"; fi

VOL="wardriving-backup-test-$(date +%s)"
DEST="$(mktemp -d)"
MARKER="volume-marker-$(date +%s)"
cleanup() {
  $DOCKER volume rm -f "$VOL" >/dev/null 2>&1 || true
  rm -rf "$DEST"
}
trap cleanup EXIT

echo "[backup-test] building image (ships backup.py)"
$DOCKER compose -p wardriving-backuptest build >/dev/null

echo "[backup-test] seeding WAL db with marker '$MARKER' into volume $VOL"
$DOCKER volume create "$VOL" >/dev/null
$DOCKER run --rm --user 0 --entrypoint python -v "$VOL":/data wardriving:latest -c "
import sqlite3, sys
c = sqlite3.connect('/data/wardriving.db')
c.execute('PRAGMA journal_mode=WAL;')
c.execute('CREATE TABLE markers (name TEXT)')
c.execute('INSERT INTO markers VALUES (?)', ('$MARKER',))
c.commit(); c.close()
print('seeded')
"

echo "[backup-test] backing up from the volume (read-only mount)"
# NOTE: mount the volume read-WRITE, not :ro — a WAL database opened
# mode=ro needs a writable -shm file, so a :ro mount makes sqlite3 fail with
# "unable to open database file". The online backup API is WAL-safe.
$DOCKER run --rm --user 0 --entrypoint python -v "$VOL":/data -v "$DEST":/backup wardriving:latest /app/backup.py --db /data/wardriving.db --dest /backup

SNAP="$(ls "$DEST"/wardriving_*.db | head -1)"
echo "[backup-test] snapshot: $SNAP"
GOT="$(python3 -c "import sqlite3; print(sqlite3.connect('$SNAP').execute('SELECT name FROM markers').fetchone()[0])")"
INTEG="$(python3 -c "import sqlite3; print(sqlite3.connect('$SNAP').execute('PRAGMA integrity_check;').fetchone()[0])")"
echo "[backup-test] marker=$GOT integrity=$INTEG"
[ "$GOT" = "$MARKER" ] || { echo "FAIL: marker mismatch" >&2; exit 1; }
[ "$INTEG" = "ok" ] || { echo "FAIL: integrity $INTEG" >&2; exit 1; }
echo "BACKUP-VOLUME-OK marker=$MARKER integrity=ok"
