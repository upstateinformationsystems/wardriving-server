#!/usr/bin/env bash
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Sandboxed Docker/Compose test: validate the compose config, build the image,
# bring it up via `docker compose` in SIM mode (no radio) on HIGH host ports,
# then assert:
#   1. /api/health answers 200 via the mapped HOST port,
#   2. /api/health answers 200 INSIDE the container,
#   3. the mapped WebSocket port completes a WS handshake (HTTP 101),
#   4. sim ingest is producing observations (counts.observations >= 1),
# and tear everything down (container + volume). Touches no real service and no
# radio — prod uses :8000/:8764 and dev :8010/:8774; this uses 8300/8301 and an
# isolated compose project (wardriving-selftest) with its own volume.
#
# Prints one result line: DOCKER-OK health=<code> ws=<code> obs=<n>
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO_ROOT"
DOCKER="docker"
if ! docker info >/dev/null 2>&1; then DOCKER="sudo docker"; fi

PROJ="wardriving-selftest"     # isolated compose project → own named volume
NAME="wardriving-selftest"     # container name (via WARD_CONTAINER_NAME)
HPORT=8300
WSPORT=8301

cleanup() {
  WARD_CONTAINER_NAME="$NAME" $DOCKER compose -p "$PROJ" down -v --remove-orphans >/dev/null 2>&1 || true
  $DOCKER rm -f "$NAME" >/dev/null 2>&1 || true
}
trap cleanup EXIT

echo "[docker-test] validating compose config"
$DOCKER compose -p "$PROJ" config -q

echo "[docker-test] building image (context: $REPO_ROOT)"
$DOCKER compose -p "$PROJ" build >/dev/null

secret="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
echo "[docker-test] starting container on host ports ${HPORT}/${WSPORT} (sim mode, no radio)"
WARD_CONTAINER_NAME="$NAME" WARD_HTTP_PORT="$HPORT" WARD_WS_HOST_PORT="$WSPORT" \
WARD_INGEST_MODE=sim WARD_SECRET="***" \
  $DOCKER compose -p "$PROJ" up -d >/dev/null

# 1. health via the mapped host port
code=""
for _ in $(seq 1 40); do
  code="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${HPORT}/api/health" 2>/dev/null || true)"
  [ "$code" = 200 ] && break
  sleep 1
done
if [ "$code" != 200 ]; then
  echo "[docker-test] FAIL: host health=$code" >&2
  $DOCKER logs "$NAME" 2>&1 | tail -30 >&2
  exit 1
fi

# 2. health INSIDE the container (slim image: stdlib probe, same as HEALTHCHECK)
inner=""
for _ in $(seq 1 10); do
  inner="$($DOCKER exec "$NAME" python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4).status)" 2>/dev/null || true)"
  [ "$inner" = 200 ] && break
  sleep 1
done
if [ "$inner" != 200 ]; then
  echo "[docker-test] FAIL: inner health probe ($inner)" >&2
  $DOCKER logs "$NAME" 2>&1 | tail -30 >&2
  exit 1
fi

# 3. WebSocket handshake on the mapped WS port (stdlib-only probe, no deps)
ws=""
for _ in $(seq 1 10); do
  ws="$(python3 -c '
import base64, os, socket, sys
port = int(sys.argv[1])
s = socket.create_connection(("127.0.0.1", port), timeout=6)
k = base64.b64encode(os.urandom(16)).decode()
s.sendall(("GET /ws HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (port, k)).encode())
line = s.recv(4096).decode("latin-1").splitlines()[0]
s.close()
print(line.split()[1])
' "$WSPORT" 2>/dev/null || true)"
  [ "$ws" = 101 ] && break
  sleep 1
done
if [ "$ws" != 101 ]; then
  echo "[docker-test] FAIL: ws handshake=$ws" >&2
  exit 1
fi

# 4. sim observations flowing (SimIngest emits every ~2 s)
obs=0
for _ in $(seq 1 25); do
  obs="$(curl -s "http://127.0.0.1:${HPORT}/api/health" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("counts",{}).get("observations",0))' 2>/dev/null || echo 0)"
  [ "${obs:-0}" -ge 1 ] && break
  sleep 1
done
if [ "${obs:-0}" -lt 1 ]; then
  echo "[docker-test] FAIL: obs=$obs (no sim observations)" >&2
  exit 1
fi

echo "DOCKER-OK health=$code ws=$ws obs=$obs"
