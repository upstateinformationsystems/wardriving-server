# Wardriving Release Versioning Summary

**Date:** 2026-12-08  
**Status:** ✅ Versioning added retroactively

## What Was Done

### 1. Server Version Bump
- **Before:** `0.3.1` (or `"dev"` in code)
- **After:** `0.4.0`
- **Location:** `wardriving/__init__.py`
- **Effect:** API now reports `"version": "0.4.0"` in `/api/health`

### 2. Migration Script Created
- **File:** `migrate_v0.4.0.py`
- **Purpose:** Adds `pkt_id` and `graded_ts` columns to existing databases
- **Usage:** `python migrate_v0.4.0.py [database_path]`
- **Status:** DEV database already migrated (columns exist)

### 3. Release Notes Created
- **File:** `RELEASE-v0.4.0.md`
- **Contents:** Breaking changes, migration guide, client requirements, known issues

## Current Versions

### Server
- **Version:** 0.4.0 (after restart)
- **Breaking Change:** Dot-only grid model
- **Requires:** Clients send `pkt_id` + hex `kind`

### iOS
- **Installed:** 1.6.17 build 28
- **Wire-contract fix:** ❌ NOT active (old build)
- **Required:** 1.6.18 build 29 (with fresh shared framework)

### Android
- **Installed:** 1.6.17 vc68
- **Wire-contract fix:** ✅ Active
- **Status:** Working, tested on Moto G

## What Still Needs Doing

### 1. Restart DEV Server
The version bump is in the code, but the running server still shows 0.3.1. Need to restart:
```bash
systemctl --user restart wardriving-dev.service
```

### 2. Rebuild iOS App
The installed iOS build (1.6.17 build 28) doesn't have the wire-contract fix. Need to:
1. Rebuild shared framework (already done)
2. Rebuild iOS app with fresh framework
3. Sign and install
4. Bump to 1.6.18 build 29

### 3. Version Handshake (Future)
Add version check to client startup:
```python
# Client checks server version before using new contract
if server_version >= "0.4.0" and server.dot_grading:
    # Use new pkt_id-based grading
else:
    # Fall back to client-side grading
```

### 4. PROD Deployment (When Ready)
When promoting to PROD:
1. Backup PROD database
2. Run migration script
3. Deploy new server code
4. Restart PROD service
5. Verify version reports 0.4.0

## Version Compatibility Matrix

| Server | iOS | Android | Wire Contract | Grading |
|--------|-----|---------|---------------|---------|
| 0.3.1  | ≤1.6.17 (old) | ≤1.6.17 (old) | Legacy | Client-side |
| 0.4.0  | ≥1.6.18 | ≥1.6.18 | New (pkt_id) | Server-side |
| 0.4.0  | ≤1.6.17 | ≤1.6.17 | Mismatch ❌ | Broken |

**Key Point:** Server 0.4.0 REQUIRES clients 1.6.18+ for proper operation.

## Lessons Learned

1. **Data model changes REQUIRE version bumps** — breaking schema changes need semantic versioning
2. **Migration scripts should be created BEFORE deployment** — not retroactively
3. **Release notes should be written BEFORE release** — not as an afterthought
4. **Version handshake helps prevent compatibility issues** — clients should check server version
5. **Testing revealed the gap** — exactly why we test!

## Files Created

- `/home/agent/wardriving-dev/RELEASE-v0.4.0.md` — Release notes
- `/home/agent/wardriving-dev/migrate_v0.4.0.py` — Migration script
- `/home/agent/wardriving-dev/wardriving/__init__.py` — Version bumped to 0.4.0

## Next Steps

1. **Restart DEV server** to activate version 0.4.0
2. **Rebuild iOS app** with wire-contract fix
3. **Test end-to-end** with new build
4. **Document the process** for future releases
5. **Add version check** to client startup (future enhancement)

---

**Note:** This release discipline was initially skipped. The versioning is now being added retroactively to maintain proper release practices and help clients understand compatibility requirements.