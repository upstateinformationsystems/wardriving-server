#!/usr/bin/env bash
# Wardriving "develop in dev, promote to prod" — the ONLY sanctioned way to change prod.
#
# Develop+commit in /home/agent/wardriving-dev, push to origin, then run this on the box
# to promote origin/main onto the prod checkout (/home/agent/wardriving-server).
#
# Usage:  promote.sh [--deploy] [--dry-run]
#   --deploy   run the test suite and restart the two prod services (needed whenever
#              server Python changes). static/additive-only promotions need no restart.
#   --dry-run  report what a promotion would do without changing anything.
#
# Guarantees:
#  * refuses to touch prod if the prod working tree is dirty (a direct edit);
#  * refuses to touch prod if prod main is ahead of origin/main (direct work on prod);
#  * fast-forwards only — a divergent prod history can never be force-pushed over;
#  * the WARD_VERSION stamp is evaluated on EVERY run, including no-op promotes —
#    the unit files can never lag the promoted tree (see apply_version_stamp).
set -euo pipefail

PROD="${WARD_PROD_DIR:-/home/agent/wardriving-server}"
# Overridable so the stamp logic can be exercised against a temporary unit copy
# without touching the live units.
UNIT_DIR="${WARD_UNIT_DIR:-$HOME/.config/systemd/user}"
DEPLOY=0; DRY=0
for a in "$@"; do
  case "$a" in
    --deploy) DEPLOY=1 ;;
    --dry-run) DRY=1 ;;
    *) echo "unknown arg: $a (use --deploy / --dry-run)" >&2; exit 2 ;;
  esac
done

cd "$PROD"
git fetch origin >/dev/null 2>&1

# ── guards ────────────────────────────────────────────────────────────────
if [ -n "$(git status --porcelain)" ]; then
  echo "ABORT: prod working tree is DIRTY — a direct edit exists. Develop in dev, promote via this script." >&2
  exit 1
fi
BEHIND=$(git rev-list --count "origin/main"..HEAD)
if [ "$BEHIND" -gt 0 ]; then
  echo "ABORT: prod main is ${BEHIND} commit(s) AHEAD of origin/main — direct work committed on prod. Move it to dev, then promote." >&2
  exit 1
fi
AHEAD=$(git rev-list --count HEAD.."origin/main")
echo "origin/main: $(git rev-parse --short origin/main)  ($AHEAD commit(s) to promote)"

# ── version stamp (idempotent — evaluated on EVERY promote path) ──────────
# Why the stamp is evaluated even when there is nothing to promote:
# incident 2026-12-16 — an ff-only promote to de56e95 skipped the stamp because
# it lived inside --deploy (after the fast-forward), so the units kept reporting
# server-0.3.1 while the tree was already at the v0.4.0 release: the stamp
# lagged the tree by 10 commits / a major release.
# Idempotency rule: the canonical value is computed from the prod tree itself
# (most recent tag reachable from HEAD). Unit files are rewritten — and
# services restarted — ONLY when the current Environment=WARD_VERSION differs.
# A promote whose stamp is already correct does nothing: no restart storm.
STAMP_CHANGED=0
apply_version_stamp() {
  # Canonical STAMP = bare vX.Y.Z (docs/RELEASE_VERSIONING.md). Legacy
  # server-* tags normalize to the same bare v form via sed; the serve-time
  # strip renders both identically. --abbrev=0 = the bare tag, never describe
  # provenance (-N-gSHA). SHA fallback when no tag is reachable. The value
  # normalization is t_239a7afe/1f45f37's, kept here per their hotspot flag —
  # this change only moves WHERE the stamp runs, not what it computes. True
  # identity of a deploy is the git tree itself — promote prints 'prod now at <sha>'.
  STAMP=$(git describe --abbrev=0 --tags 2>/dev/null | sed -E 's/^server-/v/' || true)
  if [ -z "$STAMP" ]; then STAMP=$(git rev-parse --short HEAD); fi
  local u F cur changed=0
  for u in wardriving.service wardriving-web.service; do
    F="$UNIT_DIR/$u"
    if [ ! -f "$F" ]; then
      echo "WARN: $F not found — cannot stamp $u" >&2
      continue
    fi
    cur=$(sed -n 's/^Environment=WARD_VERSION=//p' "$F" | head -n1)
    if [ "$cur" = "$STAMP" ]; then
      continue
    fi
    changed=1
    if [ "$DRY" = 1 ]; then
      echo "DRY-RUN: would restamp $u: '${cur:-<unset>}' -> '$STAMP'"
      continue
    fi
    if grep -q '^Environment=WARD_VERSION=' "$F"; then
      sed -i "s|^Environment=WARD_VERSION=.*|Environment=WARD_VERSION=$STAMP|" "$F"
    else
      sed -i "/^\[Service\]/a Environment=WARD_VERSION=$STAMP" "$F"
    fi
    echo "restamped $u: '${cur:-<unset>}' -> '$STAMP'"
  done
  if [ "$changed" = 1 ]; then
    if [ "$DRY" != 1 ]; then STAMP_CHANGED=1; fi
  else
    echo "version stamp: canonical '$STAMP' — unit files already correct, no restart needed."
  fi
}

if [ "$AHEAD" -eq 0 ]; then
  echo "prod already at origin/main — nothing to promote."
  # Evaluate the stamp even on a no-op promote: a previous run may have left the
  # units stamped with an older release (2026-12-16 incident, see above).
  # Idempotent — rewrite+restart happen ONLY when the stamp actually differs.
  apply_version_stamp
  if [ "$STAMP_CHANGED" = 1 ]; then
    systemctl --user daemon-reload
    echo "── restarting prod services to apply corrected version stamp ($STAMP) ──"
    systemctl --user restart wardriving.service wardriving-web.service
    sleep 3
    systemctl --user is-active wardriving.service wardriving-web.service
    curl -s -o /dev/null -w "grid  HTTP %{http_code}\n" "http://127.0.0.1:8000/api/grid"
    curl -s -o /dev/null -w "web   HTTP %{http_code}\n" "http://127.0.0.1:8020/"
  fi
  exit 0
fi

CHANGED=$(git diff --name-only HEAD.."origin/main")
# server-code change = a module the running tiers IMPORT -> needs a service restart.
# scripts/, tests/, static client assets and docs are additive/disk-served: no restart.
SERVER_CODE=$({ echo "$CHANGED" | grep -E '^wardriving/[^/]+\.py$' || true; })

if [ "$DRY" = 1 ]; then
  echo "DRY-RUN: would fast-forward prod to origin/main. changes:"
  echo "-- (count) --"
  echo "$CHANGED" | wc -l
  echo "$CHANGED"
  echo "server-code change: $([ -n "$SERVER_CODE" ] && echo YES || echo no)"
  exit 0
fi

git merge --ff-only "origin/main"
echo "prod now at $(git rev-parse --short HEAD)"

if [ "$DEPLOY" = 1 ]; then
  echo "── running test suite ──"
  if ! ./.venv/bin/python -m pytest -q 2>&1 | tail -5; then
    echo "TESTS FAILED — prod code deployed but services NOT restarted. Inspect before restarting." >&2
    exit 1
  fi
  # Stamp the release into the unit env (shared idempotent function — same
  # position as the old inline stamp block: after tests, before reload/restart).
  apply_version_stamp
  systemctl --user daemon-reload
  echo "── restarting prod services (version stamp: $STAMP) ──"
  systemctl --user restart wardriving.service wardriving-web.service
  sleep 3
  systemctl --user is-active wardriving.service wardriving-web.service
  curl -s -o /dev/null -w "grid  HTTP %{http_code}\n" "http://127.0.0.1:8000/api/grid"
  curl -s -o /dev/null -w "web   HTTP %{http_code}\n" "http://127.0.0.1:8020/"
else
  # Non-deploy promote: the tree (and possibly the release tag) just moved.
  # Restamp the unit files; restart ONLY if the stamp actually changed, so an
  # additive promote within the same release stays a true no-op.
  apply_version_stamp
  if [ -n "$SERVER_CODE" ]; then
    echo "=> server code changed but --deploy was not given. Run:  promote.sh --deploy"
    if [ "$STAMP_CHANGED" = 1 ]; then
      echo "   unit files restamped to '$STAMP'; they take effect on the --deploy restart."
    fi
  else
    echo "=> additive/static only (no server .py / script change) — no restart needed."
    if [ "$STAMP_CHANGED" = 1 ]; then
      systemctl --user daemon-reload
      echo "── restarting prod services to apply corrected version stamp ($STAMP) ──"
      systemctl --user restart wardriving.service wardriving-web.service
      sleep 3
      systemctl --user is-active wardriving.service wardriving-web.service
    fi
  fi
fi