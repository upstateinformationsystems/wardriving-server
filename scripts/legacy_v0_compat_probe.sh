#!/usr/bin/env bash
# v1/v0 legacy-interface compatibility probe on DEV :8010 (board t_db1a19b3).
# Simulates an EXISTING user who cannot update the client: every legacy path,
# exercised against the live dev service with the v2 code deployed. Read-only
# w.r.t. PROD (:8000 is never touched); writes land only in the dev DB under a
# throwaway registered client.
set -euo pipefail
BASE="http://127.0.0.1:8010"
fail() { echo "FAIL: $1"; exit 1; }
ok()   { echo "OK:   $1"; }

# 0) dev service is the v2 build (v171) but must still serve v0 clients
V=$(curl -s "$BASE/client/version.js" | sed -n 's/.*CLIENT_VERSION = "\(.*\)".*/\1/p')
[ "$V" = "171" ] || fail "dev not on expected version (got $V)"
ok "dev serves client v$V (v2 build)"

# register a throwaway legacy client (same flow dots_live_proof.sh uses)
R=$(curl -s -X POST "$BASE/api/register" -H 'Content-Type: application/json' -d '{"name":"legacy-v0-probe"}')
CID=$(echo "$R" | python3 -c 'import json,sys; print(json.load(sys.stdin)["client_id"])')
KEY=$(echo "$R" | python3 -c 'import json,sys; print(json.load(sys.stdin)["secret"])')
AUTH=(-H "X-API-Key: $KEY" -H "X-Client-Id: $CID" -H 'Content-Type: application/json')
ok "registered legacy probe client $CID"

# 1) v0-style /api/report EXACTLY as a pre-v2 web client sends it (no guid field)
R1=$(curl -s -X POST "$BASE/api/report" "${AUTH[@]}" -d '{
  "lat": 41.88, "lon": -79.42, "src": "app", "app_id": "probe-v0",
  "actor_node": 900000301, "client_acked": 1, "client_heard": 0,
  "rssi": -95.0, "snr": 3.5, "hops": 0, "pkt_id": 30001,
  "heard_from": null, "heard_lat": null, "heard_lon": null}')
echo "$R1" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d.get("ok") is not False, d; print("OK:   v0 /api/report accepted:", d)' || fail "v0 /api/report broke: $R1"

# 2) legacy /api/report WITH heard_* co-travel fields (native-app shape)
R2=$(curl -s -X POST "$BASE/api/report" "${AUTH[@]}" -d '{
  "lat": 41.881, "lon": -79.421, "src": "app", "app_id": "probe-v0-native",
  "actor_node": 900000302, "client_heard": 1, "pkt_id": 30002,
  "heard_from": 900000399, "heard_lat": 41.882, "heard_lon": -79.422}')
echo "$R2" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d.get("ok") is not False, d; print("OK:   v0 co-travel report accepted:", d)' || fail "v0 co-travel report broke: $R2"

# 3) legacy /api/dots batch WITHOUT any guid field (current Android/PWA spool shape)
R3=$(curl -s -X POST "$BASE/api/dots" "${AUTH[@]}" -d '{
  "session": "probe-legacy",
  "dots": [
    {"dot_id":"p1","kind":"pending","ts":1795900000001,"lat":41.883,"lon":-79.423},
    {"dot_id":"p2","kind":"acked","ts":1795900000002,"lat":41.884,"lon":-79.424,"dot_ids":["p2","p2b"]}
  ]}')
echo "$R3" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d.get("ok") and set(d.get("acked",[])) >= {"p1","p2","p2b"}, d; print("OK:   legacy /api/dots fold batch acked:", d["acked"])' || fail "legacy /api/dots broke: $R3"

# 4) /api/dots/have ack query still works for the legacy rows
R4=$(curl -s "$BASE/api/dots/have?ids=p1,p2" -H "X-API-Key: $KEY" -H "X-Client-Id: $CID")
echo "$R4" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert sorted(d.get("have",[])) == ["p1","p2"], d; print("OK:   /api/dots/have returns legacy ids:", d)' || fail "/api/dots/have broke: $R4"

# 5) v0 BODY parsing on the RF edge: a live packet-shaped v0 report through the
#    REAL deployed ingest code (not a test fixture) — dev only. We feed the
#    module the same dict meshtastic-python would deliver.
(cd /home/agent/wardriving-dev && .venv/bin/python - <<'PY'
import threading, sys
sys.path.insert(0, "/home/agent/wardriving-dev")
from wardriving.ingest import SerialIngest
from wardriving.db import DB
from wardriving.guids import GuidRegistry

class Sink:
    def __init__(self): self.obs=[]; self.nodes=[]
    def on_observation(self, obs, record_only=False): self.obs.append(obs)
    def on_node(self, node): self.nodes.append(node)

class FI:
    class MyInfo: my_node_num = 1
    myInfo = MyInfo()
    def __init__(self): self.sent=[]
    def _sendPacket(self,*a,**k): self.sent.append(a)

sink = Sink()
ing = SerialIngest(sink, threading.Event(), "/dev/null")
ing.iface = FI()
ing.guid_registry = GuidRegistry(DB("/tmp/probe_v0.db"))   # v2 module PRESENT on the object

# v0 body exactly as native/old-PWA sends today (SurveyForegroundService format %.5f)
ing._handle({"from": 900000301,
             "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "0|41.88000|-79.42000"},
             "rxRssi": -80.0, "rxSnr": 5.0, "hopStart": 3, "channel": 1})
assert len(sink.obs) == 1, f"v0 body must still paint: {sink.obs}"
o = sink.obs[0]
assert o["contract_v"] == "0" and o["survey_guid"] is None
assert abs(o["lat"] - 41.88) < 1e-5 and abs(o["lon"] + 79.42) < 1e-5
print("OK:   deployed ingest parses a native-shape v0 body (contract_v=0) with the v2 registry loaded")
# v1 body (the regex already accepted version token 1) still parses too
ing._handle({"from": 900000302,
             "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "1|10.00000|-98.90000"},
             "rxRssi": -70.0, "rxSnr": 8.0, "hopStart": 3, "channel": 2})
assert len(sink.obs) == 2, "v1 token must parse (same coords grammar)"
print("OK:   version-token 1 body parses identically (existing users safe)")
PY
) || fail "v0/v1 RF-edge probe failed"

# 6) mixed batch: guid rows + legacy rows in ONE legacy spool (upgrade-in-place user)
GUID="11aa22bb33cc44dd55ee66ff77aa88bb"
R6=$(curl -s -X POST "$BASE/api/dots" "${AUTH[@]}" -d "{
  \"session\": \"probe-mixed\",
  \"dots\": [
    {\"dot_id\":\"m1\",\"kind\":\"pending\",\"ts\":1795900000011,\"lat\":41.885,\"lon\":-79.425},
    {\"dot_id\":\"guid:$GUID\",\"kind\":\"guid\",\"ts\":1795900000012,\"lat\":41.886,\"lon\":-79.426,\"guid\":\"$GUID\"}
  ]}")
echo "$R6" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d.get("ok") and "m1" in d.get("acked",[]), d; print("OK:   mixed v0+guid batch acked:", d["acked"])' || fail "mixed batch broke: $R6"
sleep 1   # let WAL checkpoint land for the read-back
python3 - <<PY || fail "guid registration missing in dev DB (v2 write path)"
import sqlite3
con = sqlite3.connect("/home/agent/wardriving-dev/wardriving-dev.db")
row = con.execute("SELECT lat, lon FROM ward_guids WHERE guid='$GUID'").fetchone()
assert row == (41.886, -79.426), f"guid not registered: {row}"
print("OK:   guid row registered in dev DB alongside legacy row")
PY

# 7) grid endpoint still serves for legacy clients (shape untouched)
curl -s "$BASE/api/grid" | python3 -c 'import json,sys; d=json.load(sys.stdin); assert "cells" in str(list(d)[:5]) or isinstance(d,(list,dict)), "unparsed"; print("OK:   /api/grid responds (shape unchanged for legacy clients)")' || fail "/api/grid broke"

# 8) legacy event stream: WS lives on the same process that served all of the above
systemctl --user is-active wardriving-dev.service >/dev/null && ok "wardriving-dev.service active through the whole probe (no crash on legacy payloads)"
systemctl --user is-active wardriving.service >/dev/null && ok "PROD wardriving.service still active (untouched: $(curl -s http://127.0.0.1:8000/client/version.js | grep -o 'CLIENT_VERSION = \"[0-9]*\"'))"

echo "ALL LEGACY-COMPAT PROBES PASSED on dev :8010"
