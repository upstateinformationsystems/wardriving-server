#!/usr/bin/env bash
# Live monitor for wardriving client↔server position messages (v104+).
# Run as the agent user. Shows, in real time, the exact signals that answer
# "is my client sending readable positions, and is the server hearing them?"
#
#   ./scripts/tail-position.sh [--since 'N hours ago' | --since 180]
#
# Signals it greps from the wardriving.service journal:
#   send-text-pos      client BUILT the readable `0|lat|lon` message and wrote it to BLE
#   send-text-pos-err  BLE/GATT transmit FAILED (radio link down) — nothing went over RF
#   TEXT_MESSAGE_APP   the server ear parsed a readable position into an RF observation
#   on_observation/obs the RF observation landed (src=rf) — this is what greens a dot
#   client-debug       the client is reaching the server at all
set -euo pipefail

SINCE="${1:---since '20 minutes ago'}"
case "$SINCE" in
  -s) SINCE="--since '$2'"; shift 2 ;;
esac

echo "▶ Tail wardriving.service journal $SINCE"
echo "  look for: send-text-pos (client sent) / send-text-pos-err (BLE failed)"
echo "            TEXT_MESSAGE_APP + rf (server heard → green dot)"
echo "  Ctrl-C to stop."
echo

# shellcheck disable=SC2086
journalctl --user -u wardriving.service -f $SINCE 2>/dev/null \
  | grep --line-buffered -iE \
      'send-text-pos|send-ack-pos|send-text-pos-err|TEXT_MESSAGE_APP|src="rf"|src=.rf.|on_observation|heard|my-info|rssi=|client-debug.*(send|err)|WebSocket|ingest' \
  || echo "(journalctl ended — service stopped?)"