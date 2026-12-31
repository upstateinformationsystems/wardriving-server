#!/usr/bin/env bash
# G10 — DEV deploy verification for the PRIMARY-LEAK fix (v153).
# Proves: both listeners up on the SAME pid, health ok, banner + version served.
set -uo pipefail
P1=$(ss -ltnp 2>/dev/null | grep ':8010 ' | grep -oP 'pid=\K[0-9]+' | head -1)
P2=$(ss -ltnp 2>/dev/null | grep ':8774 ' | grep -oP 'pid=\K[0-9]+' | head -1)
if [ -z "$P1" ] || [ -z "$P2" ] || [ "$P1" != "$P2" ]; then
  echo "FAIL: ports not on same new pid (8010=${P1:-none} 8774=${P2:-none})"; exit 1
fi
curl -sf localhost:8010/api/health | grep -q '"ok":true' || { echo "FAIL: /api/health"; exit 1; }
curl -sf localhost:8010/client/version.js | grep -q '"153"' || { echo "FAIL: served version not 153"; exit 1; }
curl -sf localhost:8010/client/ | grep -q 'channelBlockBanner' || { echo "FAIL: banner not served"; exit 1; }
curl -sf localhost:8010/client/radio.js | grep -q 'locationSendDecision' || { echo "FAIL: guard not in served radio.js"; exit 1; }
curl -sf localhost:8010/client/app.js | grep -q 'poll-block' || { echo "FAIL: app guard not served"; exit 1; }
echo "G10 OK (pid=$P1, v153, banner+guard served)"
