# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""backup.py: configurable source DB, in-tree fallback, WAL-safe capture."""
import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("backup_mod", ROOT / "backup.py")
assert spec is not None and spec.loader is not None
backup_mod = importlib.util.module_from_spec(spec)
sys.modules["backup_mod"] = backup_mod
spec.loader.exec_module(backup_mod)


def make_wal_db(path: Path, marker: str) -> None:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("CREATE TABLE markers (name TEXT)")
    conn.execute("INSERT INTO markers VALUES (?)", (marker,))
    conn.commit()
    conn.close()


def test_in_tree_fallback_resolution(monkeypatch):
    monkeypatch.delenv("WARD_BACKUP_DB", raising=False)
    monkeypatch.delenv("WARD_DB", raising=False)
    assert backup_mod.resolve_db() == ROOT / "wardriving.db"


def test_env_override_resolution(monkeypatch):
    monkeypatch.setenv("WARD_DB", "/data/wardriving.db")
    monkeypatch.delenv("WARD_BACKUP_DB", raising=False)
    assert backup_mod.resolve_db() == Path("/data/wardriving.db")
    # WARD_BACKUP_DB wins over WARD_DB
    monkeypatch.setenv("WARD_BACKUP_DB", "/custom/vol.db")
    assert backup_mod.resolve_db() == Path("/custom/vol.db")


def test_cli_arg_wins(monkeypatch):
    monkeypatch.setenv("WARD_BACKUP_DB", "/env.db")
    assert backup_mod.resolve_db("/cli.db") == Path("/cli.db")


def test_backup_captures_wal_marker(tmp_path):
    src = tmp_path / "wardriving.db"
    make_wal_db(src, "volume-marker-123")
    # sanity: source is really in WAL mode
    assert sqlite3.connect(src).execute("PRAGMA journal_mode;").fetchone()[0] == "wal"
    dest = tmp_path / "backups"
    assert backup_mod.run_backup(src, dest) == 0
    snaps = list(dest.glob("wardriving_*.db"))
    assert len(snaps) == 1
    rows = sqlite3.connect(snaps[0]).execute("SELECT name FROM markers").fetchall()
    assert rows == [("volume-marker-123",)]
    assert sqlite3.connect(snaps[0]).execute("PRAGMA integrity_check;").fetchone()[0] == "ok"


def test_missing_db_is_noop(tmp_path):
    assert backup_mod.run_backup(tmp_path / "nope.db", tmp_path / "out") == 0
