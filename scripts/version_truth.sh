#!/usr/bin/env bash
# Version-truth probe. One truth source per declared value; universal rules:
#  1. THE TAG IS THE VERSION — never a hardcoded constant (grep-checked).
#  2. hello (client release) == stripped release of health (ops stamp).
#  3. PROD never ahead of DEV: prod's release must be <= dev's, and if the
#     trees are at the same release, both must REPORT the same release.
#  4. No listener runs code older than its tree's HEAD.
fail=0
rel() { sed 's/-[0-9]*-g[0-9a-f]*\(-dirty\)\?$//; s/^v//; s/-[0-9]*-g[0-9a-f]*$//; s/^\(WARD-\|wardriving-\)\?\(server-\|web-\|client-\|android-\|ios-\)//'; }
semver() { grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -1; }
api() { curl -s --max-time 5 "$1" | python3 -c "import json,sys;print(json.load(sys.stdin).get('version',''))" 2>/dev/null; }
# Since 2026-11-30 health serves the CLIENT release string (bare '0.3.1'), the
# same value hello serves — the 'srv …' chip on iOS/Android/PWA renders health
# verbatim (Gregory: 'srv 0.3.1', not 'srv server-0.3.1-4-g79b3699'). The full
# ops provenance stamp (WARD_VERSION) lives on the admin endpoints only.
PV=$(api http://127.0.0.1:8000/api/health); PH=$(api http://127.0.0.1:8000/api/hello)
DV=$(api http://127.0.0.1:8010/api/health); DH=$(api http://127.0.0.1:8010/api/hello)
[ -n "$PV" ] || { echo "FAIL prod /api/health unreachable"; fail=1; }
# no hardcoded version constants may reappear
if grep -nE '^WARD_VERSION_DEFAULT|^__version__ = "[0-9]' wardriving/app.py wardriving/__init__.py 2>/dev/null; then
  echo "FAIL hardcoded version constant reintroduced"; fail=1; fi
# hello == stripped release of health, on each surface
for pair in "prod|$PV|$PH" "dev|$DV|$DH"; do
  IFS='|' read -r name hv hp <<<"$pair"
  [ -z "$hv" ] || [ "$name$hp" = "unknown" ] && continue
  want=$(printf '%s' "$hv" | rel)
  [ -n "$hp" ] && [ "$hp" != "$want" ] && { echo "DRIFT $name hello '$hp' != release-of-health '$want'"; fail=1; }
done
# PROD never ahead of DEV / same release => same report
P_REL=$(printf '%s' "$PV" | rel); D_REL=$(printf '%s' "$DV" | rel)
P_SV=$(printf '%s' "$P_REL" | semver); D_SV=$(printf '%s' "$D_REL" | semver)
if [ -n "$P_SV" ] && [ -n "$D_SV" ]; then
  newer=$(printf '%s\n%s\n' "$D_SV" "$P_SV" | sort -V | tail -1)
  [ "$newer" = "$P_SV" ] && [ "$P_SV" != "$D_SV" ] && { echo "DRIFT PROD release $P_SV is ahead of DEV release $D_SV"; fail=1; }
  [ "$P_SV" = "$D_SV" ] && [ "$PH" != "$DH" ] && { echo "DRIFT same release but prod hello $PH != dev hello $DH"; fail=1; }
fi
# stale processes
for p in 8000 8010 8020; do
  pid=$(ss -tlnp 2>/dev/null | grep -m1 ":$p " | grep -oP 'pid=\K[0-9]+' | head -1)
  [ -z "$pid" ] && continue
  cwd=$(readlink /proc/$pid/cwd 2>/dev/null)
  head_time=$(git -C "$cwd" log -1 --format=%ct HEAD 2>/dev/null)
  start=$(ps -o lstart= -p "$pid" >/dev/null 2>&1 && date -d "$(ps -o lstart= -p $pid)" +%s 2>/dev/null)
  if [ -n "$head_time" ] && [ -n "$start" ] && [ "$start" -lt "$head_time" ]; then
    echo "DRIFT :$p (pid $pid, $cwd) started BEFORE its HEAD commit — running stale code; restart its unit"; fail=1
  fi
done
[ "$fail" = 0 ] && echo "version-truth OK (prod $P_REL | dev $D_REL; hello: $PH/$DH)"
exit $fail
