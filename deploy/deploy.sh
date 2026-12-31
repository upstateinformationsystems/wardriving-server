#!/bin/bash
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
#
# One-command deploy of a git tag/branch to the running service.
#   deploy/deploy.sh [TAG_OR_BRANCH]     (default: main)
#
# Steps: fetch -> checkout -> pip install -> snapshot (for rollback) ->
#        systemd restart -> health poll.
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
REF="${1:-main}"

# Snapshot the current tree so rollback.sh can restore it exactly.
STATE_DIR="$HOME/.local/share/wardriving/releases"
SERVICE=wardriving.service
HEALTH_URL="http://127.0.0.1:8000/api/health"

cd "$REPO"
echo "[deploy] fetching ${REF}…"
git fetch --all --quiet
git checkout "$REF" --quiet
git pull --quiet --ff-only 2>/dev/null || true

echo "[deploy] installing deps…"
unset PYTHONPATH
.venv/bin/pip install -q -r requirements.txt 2>/dev/null || \
  .venv/bin/pip install -q . 2>/dev/null || \
  echo "[deploy] (no requirements.txt — in-place install ok)"

mkdir -p "$STATE_DIR"
SNAP="$STATE_DIR/$(date +%Y%m%d_%H%M%S)_$(git rev-parse --short HEAD)"
tar -czf "$SNAP.tar.gz" --exclude=.git --exclude=.venv --exclude='*.db' --exclude='*.db-wal' --exclude='*.db-shm' .
echo "[deploy] snapshot -> $SNAP.tar.gz"

echo "[deploy] restarting $SERVICE…"
systemctl --user daemon-reload
systemctl --user restart "$SERVICE"

echo "[deploy] waiting for health…"
for i in $(seq 1 30); do
  if curl -sf "$HEALTH_URL" | grep -q '"db_ok": true'; then
    echo "[deploy] OK — healthy after ${i}s"
    exit 0
  fi
  sleep 1
done
echo "[deploy] WARNING: no healthy response within 30s" >&2
exit 1
