#!/usr/bin/env bash
# Gate S4 (t_54c99f51): while writes continuously bump the DB generation,
# EVERY /api/grid reply must land under 1500 ms (pre-SWR: 10.1-17.6 s inline
# rebuilds on the same churn pattern). Requires $WARD_PROBE_SECRET (the
# target's WARD_SECRET) — never committed; obtain via:
#   WARD_PROBE_SECRET=$(sed -n 's/.*WARD_SECRET=\([0-9a-f]*\).*/\1/p' \
#     ~/.config/systemd/user/wardriving-dev.service)
# Exits 0 and prints "p100=<ms>ms OK" only when: max latency < 1500 ms AND at
# least one STALE reply proved the SWR path served under churn.
set -u
URL=${WARD_URL:-http://127.0.0.1:8010}
: "${WARD_PROBE_SECRET:?set WARD_PROBE_SECRET (target WARD_SECRET)}"

LAT=$(mktemp) HDR=$(mktemp)
END=$(( $(date +%s) + 24 ))

# generation churn: a sliding set of reports (admin key — same write path as
# real client reports, which is what bumped generation in prod).
( i=0
  while [ "$(date +%s)" -lt "$END" ]; do
    i=$((i+1))
    TS=$(( $(date +%s%3N) - 60000 ))                    # minute-old fix, sliding
    LATI=$(awk "BEGIN{printf \"%.4f\", 42.886 + ($i % 17) * 0.001}")
    LON=$(awk "BEGIN{printf \"%.4f\", -78.878 - ($i % 13) * 0.001}")
    curl -s -o /dev/null -m 8 -X POST "$URL/api/report" \
      -H "Content-Type: application/json" -H "X-API-Key: $WARD_PROBE_SECRET" \
      -d "{\"msg\":\"0|${LATI}|${LON}|0|wardriving-probe\",\"to\":\"broadcast\"}"
    sleep 0.4
  done ) &
WRITER=$!
trap 'kill $WRITER 2>/dev/null; rm -f "$LAT" "$HDR"' EXIT

sleep 0.8
curl -s -o /dev/null -m 60 "$URL/api/grid?size=300"     # warm the cold cache
while [ "$(date +%s)" -lt "$END" ]; do
  T=$(curl -s -D "$HDR" -o /dev/null -m 60 -w '%{time_total}' "$URL/api/grid?size=300")
  S=$(grep -ci '^X-Cache: STALE' "$HDR" || true)
  echo "$T $S" >> "$LAT"
  sleep 0.6
done
kill $WRITER 2>/dev/null; wait $WRITER 2>/dev/null

STALE_N=$(awk '{s+=$2} END{print s+0}' "$LAT")
P100=$(awk 'BEGIN{m=0} {t=$1*1000; if(t>m) m=t} END{printf "%d", m}' "$LAT")
echo "samples=$(wc -l < "$LAT" | tr -d ' ') stale=$STALE_N p100=${P100}ms"
if [ "${P100:-999999}" -lt 1500 ] && [ "${STALE_N:-0}" -ge 1 ]; then
  echo "p100=${P100}ms OK"
  exit 0
fi
echo "p100=${P100}ms FAIL (limit 1500ms, stale>=1 required)"
exit 1
