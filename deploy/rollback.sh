#!/bin/bash
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
#
# Roll back to the last-good snapshot taken by deploy.sh.
#   deploy/rollback.sh           -> restore the most recent release snapshot
#   deploy/rollback.sh <file>    -> restore a specific snapshot tarball
#
# Restores code only; the SQLite DB and venv are left untouched (backups live
# in ~/wardriving-backups via the systemd timer).
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
STATE_DIR="$HOME/.local/share/wardriving/releases"
SERVICE=wardriving.service
HEALTH_URL="http://127.0.0.1:8000/api/health"

mkdir -p "$STATE_DIR"
if [ $# -ge 1 ]; then
  SNAP="$1"
else
  SNAP="$(ls -t "$STATE_DIR"/*.tar.gz 2>/dev/null | head -1 || true)"
fi
if [ -z "$SNAP" ] || [ ! -f "$SNAP" ]; then
  echo "[rollback] no snapshot found in $STATE_DIR (run deploy.sh first)" >&2
  exit 1
fi

echo "[rollback] restoring $SNAP over $REPO…"
# Back up the *current* tree first so a rollback is itself reversible.
PRE="$STATE_DIR/pre-rollback_$(date +%Y%m%d_%H%M%S).tar.gz"
tar -czf "$PRE" --exclude=.git --exclude=.venv --exclude='*.db' --exclude='*.db-wal' --exclude='*.db-shm' -C "$REPO" .
echo "[rollback] pre-rollback snapshot -> $PRE"

# Extract the snapshot over the repo (tar preserves dirs; newer files overwrite).
tar -xzf "$SNAP" -C "$REPO"

echo "[rollback] restarting $SERVICE…"
unset PYTHONPATH
systemctl --user restart "$SERVICE"

echo "[rollback] waiting for health…"
for i in $(seq 1 30); do
  if curl -sf "$HEALTH_URL" | grep -q '"db_ok": true'; then
    echo "[rollback] OK — healthy after ${i}s"
    exit 0
  fi
  sleep 1
done
echo "[rollback] WARNING: no healthy response within 30s" >&2
exit 1
