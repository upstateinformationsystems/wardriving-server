#!/usr/bin/env bash
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# SPDX-License-Identifier: GPL-3.0-or-later
#
# DEV rollback drill (t_52f503a4, G07): stop the DEV systemd service, run the
# container on the DEV ports :8010/:8774 (sim, isolated project + volume),
# verify health, then roll back with deploy/rollback-to-systemd.sh and verify
# the systemd service is back (health, ingest_mode=tcp via the mesh bridge,
# WAL intact on wardriving-dev.db). The drill restores the DEV service on
# every exit path. Prod is never touched.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"
DOCKER="docker"
if ! docker info >/dev/null 2>&1; then DOCKER="sudo docker"; fi
PROJ="wardriving-rollbacktest"
NAME="wardriving-rollbacktest"
HEALTH="http://127.0.0.1:8010/api/health"

restore() {
  $DOCKER compose -p "$PROJ" down -v --remove-orphans >/dev/null 2>&1 || true
  $DOCKER rm -f "$NAME" >/dev/null 2>&1 || true
  systemctl --user start wardriving-dev.service >/dev/null 2>&1 || true
}
trap restore EXIT

echo "[rollback-test] stopping wardriving-dev.service"
systemctl --user stop wardriving-dev.service
sleep 1
if curl -sf --max-time 2 "$HEALTH" >/dev/null 2>&1; then
  echo "FAIL: :8010 still answering after stop" >&2; exit 1
fi

echo "[rollback-test] building image"
$DOCKER compose -p "$PROJ" build >/dev/null

echo "[rollback-test] container up on :8010/:8774 (sim, isolated volume)"
WARD_CONTAINER_NAME="$NAME" WARD_HTTP_PORT=8010 WARD_WS_HOST_PORT=8774 \
WARD_INGEST_MODE=sim WARD_SECRET=rollback-drill-secret \
  $DOCKER compose -p "$PROJ" up -d >/dev/null
for _ in $(seq 1 40); do
  curl -sf --max-time 3 "$HEALTH" >/dev/null 2>&1 && break
  sleep 1
done
curl -sf --max-time 3 "$HEALTH" | python3 -c 'import sys,json; d=json.load(sys.stdin); assert d["ok"], d' || { echo "FAIL: container health" >&2; $DOCKER logs "$NAME" | tail -20 >&2; exit 1; }
echo "[rollback-test] container healthy on :8010"

echo "[rollback-test] rolling back to systemd"
deploy/rollback-to-systemd.sh --project "$PROJ" --service wardriving-dev.service --health "$HEALTH"

H="$(curl -sf "$HEALTH")"
echo "$H" | python3 -c 'import sys,json; d=json.load(sys.stdin); assert d["ok"] and d["db_ok"]; print("systemd health:", d["ingest_mode"], "db", d["db"])'
MODE="$(echo "$H" | python3 -c 'import sys,json; print(json.load(sys.stdin)["ingest_mode"])')"
[ "$MODE" = "tcp" ] || { echo "FAIL: expected ingest_mode=tcp after restore, got $MODE" >&2; exit 1; }
JM="$(python3 -c "import sqlite3; print(sqlite3.connect('/home/agent/wardriving-dev/wardriving-dev.db').execute('PRAGMA journal_mode;').fetchone()[0])")"
echo "[rollback-test] wardriving-dev.db journal_mode=$JM"
[ "$JM" = "wal" ] || { echo "FAIL: journal_mode=$JM (expected wal)" >&2; exit 1; }
# No container may be left running on the DEV ports.
if $DOCKER ps --format '{{.Names}}' | grep -qx "$NAME"; then
  echo "FAIL: container $NAME still running" >&2; exit 1
fi
trap - EXIT
echo "ROLLBACK-OK ingest=tcp journal_mode=wal"
