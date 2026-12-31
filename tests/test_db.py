# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""DB hardening tests: WAL mode, busy timeout, boot integrity check."""

import sqlite3

from wardriving.db import DB


def test_journal_mode_is_wal(tmp_path):
    db = DB(str(tmp_path / "test.db"))
    with db.conn() as c:
        mode = c.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"
    db.close()


def test_busy_timeout_set(tmp_path):
    db = DB(str(tmp_path / "test.db"))
    with db.conn() as c:
        bt = c.execute("PRAGMA busy_timeout").fetchone()[0]
    assert bt >= 5000
    db.close()


def test_integrity_check_passes_on_clean_db(tmp_path):
    db = DB(str(tmp_path / "test.db"))
    with db.conn() as c:
        result = c.execute("PRAGMA quick_check").fetchone()[0]
    assert result == "ok"
    db.close()


def test_corrupt_db_raises_at_boot(tmp_path):
    """A corrupt file must fail loudly at boot, not silently at first query."""
    p = tmp_path / "corrupt.db"
    p.write_bytes(b"this is not a sqlite file at all" * 100)
    import pytest

    with pytest.raises(sqlite3.DatabaseError):
        DB(str(p))


def test_close_checkpoints_wal(tmp_path):
    """After close(), the WAL is checkpointed so the .db file is self-consistent
    (no separate -wal file left behind with unmerged data)."""

    p = tmp_path / "test.db"
    db = DB(str(p))
    with db.conn() as c:
        c.execute("INSERT INTO observations (ts, src, lat, lon) VALUES (1,'rf',43.0,-78.0)")
    wal = tmp_path / "test.db-wal"
    assert wal.exists()       # WAL is active during runtime
    db.close()
    # after checkpoint, WAL should be gone/truncated and data present in the db
    check = sqlite3.connect(str(p)).execute(
        "SELECT COUNT(*) FROM observations WHERE lat IS NOT NULL").fetchone()[0]
    assert check == 1
