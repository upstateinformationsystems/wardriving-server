# Wardriving Server v0.4.0 - Dot-Only Grid Model

**Release Date:** 2026-12-08  
**Previous Version:** 0.3.1  
**Breaking Change:** Yes

## Summary

Major architectural change: coverage grid is now summarized from `ward_dots` ONLY. Server observations are retained for node pills, co-travel history, and WS-sync-delay reconciliation, but have NO paint path of their own.

## What Changed

### Data Model (Breaking)
- **New columns in `ward_dots`:**
  - `pkt_id INTEGER` — mesh packet ID (join key for dot grading)
  - `graded_ts INTEGER` — grade watermark for hot-cache incremental mirror
- **New table:** `ward_guids` — GUID registry for v2 survey contract

### Server Architecture
- **Dot-only grid model:** `/api/grid` now served from `ward_dots` via `compute_dot_cells()`
- **Dot grading:** Server RF ear grades client dots via exact `pkt_id` join
- **Monotone grading:** Never demote a graded dot (confirmed-never-demoted)
- **Hot cache:** Mirrors `ward_dots` (not observations) with grade watermark

### Wire Contract (Breaking for Clients)
- **Dots must send `pkt_id`** as a wire field (not just encoded in `dot_id`)
- **Dots must send `kind` as hex color** (not enum name)
- **Server grades dots** when RF ear hears the packet with matching `pkt_id`

### Files Changed
- `wardriving/dot_cells.py` (NEW) — dot grading logic
- `wardriving/dots.py` — updated schema with `pkt_id` + `graded_ts`
- `wardriving/db.py` — migration for new columns
- `wardriving/coverage.py` — delegates to `compute_dot_cells()`
- `wardriving/hot_cache.py` — mirrors `ward_dots` instead of observations
- `wardriving/ingest.py` — grades dots green via `pkt_id` join
- `wardriving/app.py` — `/api/dots` clears SWR cache; admin reset clears `ward_dots`

## Migration

### For Existing Databases

Run the migration script:
```bash
# Backup first
cp wardriving.db wardriving.db.backup-$(date +%Y%m%d-%H%M%S)

# Run migration (automatic on server start via db._migrate())
# Or manually:
sqlite3 wardriving.db <<EOF
ALTER TABLE ward_dots ADD COLUMN pkt_id INTEGER;
ALTER TABLE ward_dots ADD COLUMN graded_ts INTEGER;
CREATE INDEX IF NOT EXISTS idx_ward_dots_pkt ON ward_dots(pkt_id);
CREATE INDEX IF NOT EXISTS idx_ward_dots_graded ON ward_dots(graded_ts);
EOF
```

### For New Databases

No migration needed — schema is created with new columns automatically.

## Client Requirements

### iOS/Android
- **Version 1.6.18+** required for wire-contract compatibility
- Clients must send `pkt_id` field in `/api/dots` POST
- Clients must send `kind` as hex color (e.g., `#1e7e34`) not enum name

### Web
- No changes required — web client already sends hex colors
- Web will benefit from server-side grading (no client-side green promotion needed)

## Version Handshake

Server reports version in `/api/health`:
```json
{
  "version": "0.4.0",
  "dot_grading": true,
  "requires_pkt_id": true
}
```

Clients should check `dot_grading` before relying on server-side grading.

## Testing

- **726 tests passed** (33 skipped)
- **30 test files** migrated from observation-seeding to dot-seeding
- **New test fixtures:** `seed_dot`, `grade_dot`

## Rollback

If needed, rollback to 0.3.1:
1. Restore database from backup
2. Revert server code to 0.3.1
3. Clients will fall back to client-side grading (no server-side green promotion)

## Known Issues

1. **iOS build 28** (1.6.17) does NOT have wire-contract fix active
   - Need to rebuild with fresh shared framework
   - Expected fix: iOS 1.6.18 (build 29)

2. **Android vc68** (1.6.17) HAS the fix and is working
   - Tested on Moto G with manual ping
   - Server grading confirmed working

## Future Work

- [ ] Add version check to client startup
- [ ] Add migration status endpoint
- [ ] Document wire-contract version negotiation
- [ ] Add telemetry for grading success rate

## Credits

- **Architecture:** Gregory's rule (2026-12-07): "Cells represent summarized dots. If it isn't a dot, it doesn't belong in a cell."
- **Implementation:** Hermes Agent
- **Testing:** Gregory (field testing), automated test suite

---

**Note:** This release was made without proper version bumping initially. Version 0.4.0 is being retroactively applied to maintain release discipline and help clients understand compatibility requirements.