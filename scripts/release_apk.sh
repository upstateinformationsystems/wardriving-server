#!/usr/bin/env bash
# Build the Android app from the NATIVE repo, stage the APK + version manifest into the
# SERVER **DEV** checkout, commit+push there — then promote to prod with scripts/promote.sh.
#
# This script NEVER writes into the PROD checkout: prod changes only via promote.sh
# (dev->origin->ff-only->prod). Static client assets are disk-served, so a static
# promotion needs NO service restart.
#
# Native dev/prod convention:
#   * develop + commit + push + tag in /home/agent/wardriving-native
#   * a release REQUIRES a clean, pushed, tagged native HEAD (guards below)
#   * this script stages the artifact into server DEV; promote.sh makes it live in prod
#
# Usage: scripts/release_apk.sh ["one-line release notes"]
set -euo pipefail

REPO="${WARD_APP_REPO:-/home/agent/wardriving-native}"
DEV="${WARD_DEV:-/home/agent/wardriving-dev}"
PROD="${WARD_PROD:-/home/agent/wardriving-server}"
CLIENT="$DEV/wardriving/static/client"
NOTES="${1:-}"
MIN_CODE="${WARD_MIN_VERSION_CODE:-0}"

export ANDROID_HOME="${ANDROID_HOME:-/home/agent/android-sdk}"
export JAVA_HOME="${JAVA_HOME:-/usr/lib/jvm/java-21-openjdk-amd64}"

# ── guards: native must be clean, pushed, and tagged before it can be released ──
if [ -n "$(git -C "$REPO" status --porcelain)" ]; then
  echo "ABORT: native tree is DIRTY — commit + push before releasing." >&2; exit 1
fi
git -C "$REPO" fetch origin >/dev/null 2>&1 || true
if [ "$(git -C "$REPO" rev-parse HEAD)" != "$(git -C "$REPO" rev-parse origin/main 2>/dev/null)" ]; then
  echo "ABORT: native HEAD is not pushed to origin/main — push before releasing." >&2; exit 1
fi
if ! git -C "$REPO" describe --tags --exact-match HEAD >/dev/null 2>&1; then
  echo "ABORT: native HEAD is not tagged — tag the release commit before shipping." >&2; exit 1
fi

cd "$REPO"
./gradlew --no-daemon -p android assembleDebug

CODE=$(sed -n 's/.*versionCode *= *\([0-9]\+\).*/\1/p' android/build.gradle.kts | head -1)
NAME=$(sed -n 's/.*versionName *= *"\([^"]*\)".*/\1/p' android/build.gradle.kts | head -1)
[ -n "$CODE" ] && [ -n "$NAME" ] || { echo "could not read version from build.gradle.kts" >&2; exit 1; }

OUT="$CLIENT/wardriving-native-v$NAME.apk"
cp android/build/outputs/apk/debug/android-debug.apk "$OUT"
SHA=$(sha256sum "$OUT" | cut -d' ' -f1)

python3 - "$CLIENT" "$CODE" "$NAME" "$SHA" "$NOTES" "$MIN_CODE" <<'PY'
import json, sys, pathlib
client, code, name, sha, notes, min_code = sys.argv[1:7]
manifest = {
    "versionCode": int(code),
    "versionName": name,
    "url": f"/client/wardriving-native-v{name}.apk",
    "sha256": sha,
    "sizeBytes": pathlib.Path(f"{client}/wardriving-native-v{name}.apk").stat().st_size,
    "notes": notes,
    "minVersionCode": int(min_code),
    "generated": __import__("datetime").datetime.now().astimezone().isoformat(timespec="seconds"),
}
pathlib.Path(f"{client}/version.json").write_text(json.dumps(manifest, indent=2) + "\n")
print(f"manifest: v{name} (code {code}) sha256={sha[:12]}…")
PY

# Stable alias for updaters that track ONE url (Obtainium / any direct-APK watcher).
cp "$OUT" "$CLIENT/wardriving-native-latest.apk"

# ── commit the artifact into SERVER DEV, push, then promote ────────────────────
cd "$DEV"
git add "wardriving/static/client/wardriving-native-v$NAME.apk" \
        "wardriving/static/client/wardriving-native-latest.apk" \
        "wardriving/static/client/version.json"
if git diff --cached --quiet; then
  echo "no artifact change to commit"
else
  git -c user.name=Hermes -c user.email=hermes@localhost \
      commit -m "release: native v$NAME (versionCode $CODE)${NOTES:+ — $NOTES}"
  git push origin main
fi

echo "staged in DEV: wardriving/static/client/wardriving-native-v$NAME.apk"
echo "alias:         wardriving/static/client/wardriving-native-latest.apk"
echo "next:          (cd $PROD && scripts/promote.sh)   # static-only; no restart needed"