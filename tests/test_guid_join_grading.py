# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-only
"""GUID-join grading tests (2026-12-08).

A v2 survey ping rides `2|<guid>` on air; the mesh assigns the packet id at
transmit and the client never learns it, so v2 dots can NOT carry pkt_id. The
guid IS the join key between the ear's retained hearing and the client's dot.
These tests prove the reconciliation in both orders:

  * heard-first  — ear retains the hearing (observations.survey_guid), the dot
    syncs later and grades green at sync time (/api/dots path).
  * dot-first    — dot already stored, the ear hears the ping and grades it
    green at ingest (RF-ear path).

Plus monotonicity (never demote a graded dot) and the no-false-positive rules.
"""
from __future__ import annotations

import pytest

from wardriving.dot_cells import (
    GRADE_GREEN, grade_dot_by_guid, guid_is_heard,
)

GUID = "abcdef1234567890"          # 16 hex chars — realistic client guid
GUID2 = "0123456789abcdef"


def _store_dot(db, dot_id, kind="#9aa0a6", guid=None, lat=42.97, lon=-78.79):
    """Direct ward_dots insert (bypassing upsert) for grading tests."""
    with db.conn() as c:
        c.execute(
            "INSERT INTO ward_dots "
            "(client_id, dot_id, ts, lat, lon, kind, count, first_ts, last_ts, "
            " arrival_ts, survey_guid) "
            "VALUES ('testclient',?,?,?,?,?,?,?,?,'',?)",
            (dot_id, 1700000000000, lat, lon, kind, 1,
             1700000000000, 1700000001000, guid))


def _store_hearing(db, guid, pkt_id=1001, lat=42.97, lon=-78.79):
    """A retained RF hearing carrying the guid (the ear's side of the join)."""
    with db.conn() as c:
        c.execute(
            "INSERT INTO observations "
            "(ts, src, app_id, actor_node, listener_node, lat, lon, rssi, snr, "
            " hops, portnum, observer_role, client_heard, survey_guid, "
            " survey_contract, survey_paired) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (1700000000000, 'rf', 'ward', '3162868602', '2216030517',
             lat, lon, -35.0, 10.0, 0, 'TEXT_MESSAGE_APP', 'server', 1,
             guid, '2', 1))


class TestGuidJoinGrading:
    def test_grade_dot_by_guid_flips_gray_to_green(self, db):
        """The core join: a dot carrying the guid grades green."""
        _store_dot(db, "guid:abc", guid=GUID)
        assert grade_dot_by_guid(db, GUID, GRADE_GREEN) is True
        with db.conn() as c:
            row = c.execute(
                "SELECT kind, graded_ts FROM ward_dots WHERE dot_id='guid:abc'"
            ).fetchone()
        assert row["kind"] == "#1e7e34"
        assert row["graded_ts"] is not None

    def test_grade_by_dot_id_convention_without_column(self, db):
        """The `guid:<guid>` dot_id alone is enough (column NULL)."""
        _store_dot(db, f"guid:{GUID}", guid=None)
        assert grade_dot_by_guid(db, GUID, GRADE_GREEN) is True
        with db.conn() as c:
            row = c.execute(
                "SELECT kind FROM ward_dots WHERE dot_id=?", (f"guid:{GUID}",)
            ).fetchone()
        assert row["kind"] == "#1e7e34"

    def test_never_demotes_a_graded_dot(self, db):
        """Monotone: a dot already green stays green."""
        _store_dot(db, "guid:abc", kind="#1e7e34", guid=GUID)
        with db.conn() as c:
            before = c.execute(
                "SELECT graded_ts FROM ward_dots WHERE dot_id='guid:abc'"
            ).fetchone()["graded_ts"]
        # Grading again with a WEAKER rung must not demote.
        assert grade_dot_by_guid(db, GUID, "bidir") is False
        with db.conn() as c:
            after = c.execute(
                "SELECT kind FROM ward_dots WHERE dot_id='guid:abc'"
            ).fetchone()["kind"]
        assert after == "#1e7e34"

    def test_unknown_guid_is_noop(self, db):
        """A guid with no matching dot changes nothing."""
        _store_dot(db, "other-dot", guid="ffffffffffffffff")
        assert grade_dot_by_guid(db, GUID, GRADE_GREEN) is False

    def test_empty_guid_is_noop(self, db):
        assert grade_dot_by_guid(db, "", GRADE_GREEN) is False
        assert grade_dot_by_guid(db, None, GRADE_GREEN) is False

    def test_guid_is_heard_detects_retained_hearing(self, db):
        """The held-hearing check: dot arrives after the ear heard it."""
        _store_hearing(db, GUID)
        assert guid_is_heard(db, GUID) is True
        assert guid_is_heard(db, GUID2) is False
        assert guid_is_heard(db, "") is False

    def test_heard_first_dot_sync_grades_green(self, db):
        """End-to-end heard-first: hearing retained, dot syncs, grades green.

        Mirrors the /api/dots path: store the dot with the guid, check the
        retained hearing, grade.
        """
        _store_hearing(db, GUID)
        _store_dot(db, f"guid:{GUID}", guid=GUID)
        assert guid_is_heard(db, GUID) is True
        assert grade_dot_by_guid(db, GUID, GRADE_GREEN) is True
        with db.conn() as c:
            row = c.execute(
                "SELECT kind FROM ward_dots WHERE dot_id=?", (f"guid:{GUID}",)
            ).fetchone()
        assert row["kind"] == "#1e7e34"

    def test_dot_first_ingest_hearing_grades_green(self, db):
        """End-to-end dot-first: dot stored, ear hears, grades green."""
        _store_dot(db, f"guid:{GUID}", guid=GUID)
        # Ear hears the ping (ingest persists the hearing + grades).
        _store_hearing(db, GUID)
        assert grade_dot_by_guid(db, GUID, GRADE_GREEN) is True
        with db.conn() as c:
            row = c.execute(
                "SELECT kind FROM ward_dots WHERE dot_id=?", (f"guid:{GUID}",)
            ).fetchone()
        assert row["kind"] == "#1e7e34"

    def test_on_change_callback_fires(self, db):
        """The cache-invalidation callback runs when a dot grades."""
        calls = []
        _store_dot(db, "guid:abc", guid=GUID)
        grade_dot_by_guid(db, GUID, GRADE_GREEN, on_change=lambda: calls.append(1))
        assert calls == [1]

    def test_on_change_not_called_on_noop(self, db):
        calls = []
        grade_dot_by_guid(db, GUID, GRADE_GREEN, on_change=lambda: calls.append(1))
        assert calls == []


class TestObservationGuidPersistence:
    def test_add_observation_persists_guid(self, db, coverage):
        """The hearing side: add_observation stores survey_guid."""
        obs = {
            "ts": 1700000000000, "src": "rf", "app_id": "ward",
            "actor_node": "3162868602", "listener_node": "2216030517",
            "lat": 42.97, "lon": -78.79, "rssi": -35.0, "snr": 10.0,
            "hops": 0, "portnum": "TEXT_MESSAGE_APP",
            "observer_role": "server", "client_heard": 1,
            "survey_contract": "2", "survey_paired": 1, "survey_guid": GUID,
        }
        oid = coverage.add_observation(obs)
        assert oid is not None
        with db.conn() as c:
            row = c.execute(
                "SELECT survey_guid FROM observations WHERE id=?", (oid,)
            ).fetchone()
        assert row["survey_guid"] == GUID

    def test_add_observation_without_guid_is_null(self, db, coverage):
        obs = {
            "ts": 1700000000000, "src": "rf", "app_id": "ward",
            "actor_node": "n1", "listener_node": "n2",
            "lat": 42.97, "lon": -78.79, "rssi": -35.0, "snr": 10.0,
            "hops": 0, "portnum": "TEXT_MESSAGE_APP",
            "observer_role": "server", "client_heard": 1,
        }
        oid = coverage.add_observation(obs)
        with db.conn() as c:
            row = c.execute(
                "SELECT survey_guid FROM observations WHERE id=?", (oid,)
            ).fetchone()
        assert row["survey_guid"] is None