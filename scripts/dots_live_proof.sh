#!/usr/bin/env bash
# Live proof for gate S5: dot archive end-to-end on the DEV instance.
set -euo pipefail
BASE=http://127.0.0.1:8010
R=$(curl -s -X POST "$BASE/api/register" -H 'Content-Type: application/json' -d '{"name":"dots-live-proof"}')
CID=$(echo "$R" | python3 -c 'import json,sys; print(json.load(sys.stdin)["client_id"])')
KEY=$(echo "$R" | python3 -c 'import json,sys; print(json.load(sys.stdin)["secret"])')
echo "client=$CID"
AUTH=(-H "X-API-Key: $KEY" -H "X-Client-Id: $CID" -H 'Content-Type: application/json')
# one raw dot + one coalesced (count=3)
curl -s -X POST "$BASE/api/dots" "${AUTH[@]}" -d '{"session":"live-1","dots":[
 {"dot_id":"p1","ts":1,"lat":42.9,"lon":-78.8,"kind":"acked"},
 {"dot_id":"c12_34_heard","ts":2,"lat":42.91,"lon":-78.81,"kind":"heard","count":3,"cell_x":12,"cell_y":34,"tier":9}]}' | tee /tmp/dots-post.json
echo
# ack query
HAVE=$(curl -s "$BASE/api/dots/have?ids=p1,ghost" "${AUTH[@]}")
echo "$HAVE"
# repost same p1 with changed payload -> still acked, exactly one stored row
curl -s -X POST "$BASE/api/dots" "${AUTH[@]}" -d '{"session":"live-1","dots":[{"dot_id":"p1","ts":9,"lat":0,"lon":0,"kind":"drop"}]}' > /tmp/dots-post2.json
N=$(python3 - "$CID" <<'PY'
import sqlite3, sys
c = sqlite3.connect('/home/agent/wardriving-dev/wardriving-dev.db')
n = c.execute("SELECT COUNT(*) FROM ward_dots WHERE client_id=? AND dot_id='p1'", (sys.argv[1],)).fetchone()[0]
kind = c.execute("SELECT kind, lat FROM ward_dots WHERE client_id=? AND dot_id='p1'", (sys.argv[1],)).fetchone()
print(n, kind)
PY
)
echo "stored p1 rows: $N"
if [[ "$HAVE" == *'"have": ["p1"]'* || "$HAVE" == *'"have":["p1"]'* ]] \
   && grep -q '"acked": \["p1", "c12_34_heard"\]\|"acked":\["p1","c12_34_heard"\]' /tmp/dots-post.json \
   && [[ "$N" == 1* ]]; then
  echo PROOF-OK
else
  echo PROOF-FAIL; exit 1
fi
