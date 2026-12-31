# Release versioning & tag namespace

**Decision (2026-12-18, kanban t_239a7afe): server-release tags are bare
`vX.Y.Z`. The `server-*` namespace (through `server-0.3.1`) is legacy.**

## Why bare `v*`

`promote.sh` stamps whatever `git describe --tags --abbrev=0` resolves to, so
the stamp is only as canonical as the newest tag; the newest release commit
(`e762514`, "dot-only grid model", 2026-12-08) is already tagged `v0.4.0` in
the dev tree, and dev serves `0.4.0` live. The serve-time strip in
`wardriving/app.py` reduces both `vX.Y.Z` and `server-X.Y.Z` — plus raw
describe provenance (`-N-gSHA[-dirty]`) — to the same bare release, so
client-facing output is identical whichever namespace the tag uses; the choice
only affects git bookkeeping. Adopting bare `v*` therefore costs nothing,
matches what dev reports and what promote already stamps, and avoids retagging
the current release. `server-0.3.x` stays parseable forever as history.

## Rules

1. **Tag releases `vX.Y.Z`** — bare, no component prefix. Annotated tags are
   preferred for releases; lightweight is acceptable. Do not create new
   `server-*` / `web-*` / `client-*` tags for the server repo.
2. **Push the tag with the release**: `git push origin v<X.Y.Z>` alongside the
   commits. Tags do NOT propagate with a normal `git push` — a tag that never
   reaches `origin` is invisible to prod. (Root cause of the 2026-12-18 stale
   stamp: `v0.4.0` lived only in the dev tree for 10 days while prod reported
   `server-0.3.1` straight through a major release.)
3. **promote.sh stamps canonically**: the unit env `WARD_VERSION` gets the
   newest reachable tag of the prod tree in bare `v*` form; a legacy
   `server-X.Y.Z` tag normalizes to `vX.Y.Z` (serve-time output identical).
4. **Version source of truth**: *the live `git describe` of the prod tree
   beats any env constant.* `WARD_VERSION` in the systemd units is a
   serve-time cache written by promote. If health output disagrees with
   `git -C /home/agent/wardriving-server describe --tags --abbrev=0`, the
   tree is right — restamp the units (or drop the env override entirely and
   let prod read git live, as dev does). Never fix a version mismatch by
   editing a constant.
5. **Executable probe**: `scripts/version_truth.sh` checks the live surfaces
   against these rules (tag-is-version with no hardcoded constants, hello ==
   stripped health release, prod never ahead of dev, no process running code
   older than its tree). Run it after any promote or restamp.

## Where the version string lives

| Surface | Form | Example |
|---|---|---|
| git tag (canonical) | bare `vX.Y.Z` | `v0.4.0` |
| promote stamp → `Environment=WARD_VERSION` | bare tag, legacy normalized | `v0.4.0` |
| `WARD_VERSION` in app.py (env, else live describe) | tag or describe provenance | `v0.4.0-10-gde56e95` |
| `SERVER_RELEASE` (serve-time strip) | bare release | `0.4.0` |
| `/api/health`, hello, client "srv" chips | `SERVER_RELEASE` | `0.4.0` |

## Legacy namespace

- `server-0.3.1` (= `fd7f287`, 2026-11-30) and earlier `server-0.3.x`:
  legacy. Still parses — the strip regex in `wardriving/app.py` handles
  `server-`, `web-`, `client-`, `android-`, `ios-` prefixes and
  `-N-gSHA[-dirty]` noise — but never retagged, never extended.
- `prod-pre-promote-*`: operational snapshot tags taken before a promote;
  not releases, local to the box, never pushed.