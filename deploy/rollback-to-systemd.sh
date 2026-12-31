#!/usr/bin/env bash
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# SPDX-License-Identifier: GPL-3.0-or-later
#
# One-command rollback: container -> systemd service (t_52f503a4).
# Stops the compose project (removes its containers; the named volume is
# KEPT unless --volumes is given — the container DB stays recoverable),
# starts the systemd user service, and waits for /api/health.
#
#   deploy/rollback-to-systemd.sh --project wardriving-dev-ctr \
#       --service wardriving-dev.service --health http://127.0.0.1:8010/api/health
#   deploy/rollback-to-systemd.sh --project wardriving --service wardriving.service \
#       --health http://127.0.0.1:8000/api/health      # prod cutover rollback
#
# The systemd service uses its own in-tree DB (WARD_DB in the unit), so the
# container's volume DB is not read by it — back up first if you need the
# container's data (backup.py --db /data/wardriving.db, see DEPLOYMENT.md).
set -euo pipefail

PROJECT=""; SERVICE=""; HEALTH=""; VOLUMES=0
while [ $# -gt 0 ]; do
  case "$1" in
    --project) PROJECT="$2"; shift 2 ;;
    --service) SERVICE="$2"; shift 2 ;;
    --health) HEALTH="$2"; shift 2 ;;
    --volumes) VOLUMES=1; shift ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done
[ -n "$PROJECT" ] && [ -n "$SERVICE" ] && [ -n "$HEALTH" ] || {
  echo "usage: rollback-to-systemd.sh --project <compose-project> --service <unit> --health <url> [--volumes]" >&2; exit 2; }

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"
DOCKER="docker"
if ! docker info >/dev/null 2>&1; then DOCKER="sudo docker"; fi

echo "[rollback] stopping compose project '$PROJECT' (volume kept)"
if [ "$VOLUMES" = 1 ]; then
  $DOCKER compose -p "$PROJECT" down -v --remove-orphans || true
else
  $DOCKER compose -p "$PROJECT" down --remove-orphans || true
fi

echo "[rollback] starting $SERVICE"
systemctl --user start "$SERVICE"

echo "[rollback] waiting for health at $HEALTH"
for i in $(seq 1 30); do
  if curl -sf --max-time 3 "$HEALTH" 2>/dev/null | python3 -c 'import sys,json; d=json.load(sys.stdin); sys.exit(0 if d.get("ok") else 1)' 2>/dev/null; then
    echo "ROLLBACK-OK $SERVICE healthy after ${i}s"
    exit 0
  fi
  sleep 1
done
echo "[rollback] WARNING: $SERVICE not healthy after 30s" >&2
systemctl --user status "$SERVICE" --no-pager >&2 || true
exit 1
