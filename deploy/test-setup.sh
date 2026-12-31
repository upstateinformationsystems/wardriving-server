#!/usr/bin/env bash
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# SPDX-License-Identifier: GPL-3.0-or-later
#
# End-to-end sandbox test for deploy/setup.sh.
#
# Installs into a throwaway directory on high ports in SIM mode (no radio, no
# systemd unit), starts the server from the generated env file, asserts health,
# a real (non-placeholder) 48-hex secret, and that a second run is idempotent.
# It never touches the real services or the default paths.
#
# Prints a single result line: SETUP-OK secret_len=.. second_run_ok health=..
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REPO_URL="${WD_TEST_REPO:-$(git -C "$REPO_ROOT" remote get-url origin 2>/dev/null || echo "$REPO_ROOT")}"

SBOX="$(mktemp -d)"
PORT=8210
WS_PORT=8211
ENV_FILE="$SBOX/src/.wardriving.env"
APP_PID=""

cleanup() {
  if [ -n "$APP_PID" ]; then
    kill "$APP_PID" 2>/dev/null || true
    for _ in $(seq 1 10); do kill -0 "$APP_PID" 2>/dev/null || break; sleep 0.5; done
    kill -9 "$APP_PID" 2>/dev/null || true
  fi
  rm -rf "$SBOX"
}
trap cleanup EXIT

echo "[test] sandbox: $SBOX"

# 1. install (exercises the clone path)
"$REPO_ROOT/deploy/setup.sh" --dir "$SBOX/src" --repo "$REPO_URL" \
  --port "$PORT" --ws-port "$WS_PORT" --ingest-mode sim --no-service >/dev/null

# 2. secret must be a fresh 48-hex value, not a placeholder
secret="$(grep -E '^WARD_SECRET=' "$ENV_FILE" | cut -d= -f2-)"
secret_len="${#secret}"
if [ "$secret_len" != 48 ] || ! printf '%s' "$secret" | grep -qE '^[0-9a-f]{48}$'; then
  echo "[test] FAIL: bad secret (len=$secret_len)"; exit 1
fi

# 3. run the server from the generated env and poll health
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a
( cd "$SBOX/src" && "$SBOX/src/.venv/bin/python" -m wardriving ) >"$SBOX/app.log" 2>&1 &
APP_PID=$!

health=""
for _ in $(seq 1 45); do
  health="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/api/health" 2>/dev/null || true)"
  [ "$health" = 200 ] && break
  sleep 1
done
if [ "$health" != 200 ]; then
  echo "[test] FAIL: health=$health"; tail -20 "$SBOX/app.log" >&2; exit 1
fi
kill "$APP_PID" 2>/dev/null || true
for _ in $(seq 1 10); do kill -0 "$APP_PID" 2>/dev/null || break; sleep 0.5; done
kill -9 "$APP_PID" 2>/dev/null || true
wait "$APP_PID" 2>/dev/null || true
APP_PID=""

# 4. second run must be idempotent and keep the same secret
"$REPO_ROOT/deploy/setup.sh" --dir "$SBOX/src" --repo "$REPO_URL" \
  --port "$PORT" --ws-port "$WS_PORT" --ingest-mode sim --no-service >/dev/null
secret2="$(grep -E '^WARD_SECRET=' "$ENV_FILE" | cut -d= -f2-)"
if [ "$secret2" != "$secret" ]; then
  echo "[test] FAIL: secret changed on re-run"; exit 1
fi

echo "SETUP-OK secret_len=$secret_len second_run_ok health=$health"
