# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Re-delivery guard: one RF reception must never be stored twice.

A Meshtastic radio replays its buffered packets when an API client reconnects
(measured 2026-10-23: an ear disconnected overnight dumped 19 packets in a 2 s
burst, 11 of them already ingested 34 min earlier) and relays deliver a second
copy of the same transmission. Both carry the same
(actor_node, pkt_id, listener_node) — one RF event, one ear.
"""

from wardriving.coverage import DUPLICATE_OBS

BASE = {"ts": 1000, "src": "rf", "lat": 43.07, "lon": -78.88, "rssi": -40,
        "actor_node": 111, "listener_node": 999, "pkt_id": 4242}

# OPTION-B: the Foreign RF gate requires the actor to be a client (ever posted
# src='app') before its rf rows paint a cell. Seed client status for actor 111
# at a DIFFERENT cell so it doesn't inflate the cell under test's sample_count.
CLIENT_SEED = {"ts": 500, "src": "app", "lat": 43.5, "lon": -79.5,
               "actor_node": 111}


def _rows(db):
    with db.conn() as c:
        return c.execute("SELECT COUNT(*) n FROM observations").fetchone()["n"]


def test_replayed_packet_is_stored_once(db, coverage):
    coverage.add_observation(dict(CLIENT_SEED))
    coverage.add_observation(dict(BASE))
    status = coverage.add_observation(dict(BASE, ts=2000))
    assert status is DUPLICATE_OBS
    assert _rows(db) == 2   # client seed + the one rf row
    assert coverage.duplicates_skipped == 1


def test_replay_does_not_inflate_cell_sample_count(db, coverage):
    """DOT-ONLY (Gregory 2026-12-07): the served grid summarizes ward_dots, so
    observations never touch sample_count at all — not even a duplicate RF
    hearing. A duplicate is stored once (the re-delivery guard above), and a
    dot's count is what the cell reflects."""
    from wardriving.dots import DotArchive
    coverage.add_observation(dict(CLIENT_SEED))
    coverage.add_observation(dict(BASE))
    coverage.add_observation(dict(BASE, ts=2000))   # duplicate -> guarded
    cells = coverage.grid_snapshot()
    # No dot synced -> nothing paints (observations are evidence, not cells).
    assert cells == []
    # A single synced dot paints exactly one cell with its own count.
    DotArchive(db).upsert("c-red", [
        {"dot_id": "d1", "kind": "#9aa0a6", "ts": 1000, "lat": 43.07, "lon": -78.88}])
    coverage._invalidate_replay_cache()
    cells = coverage.grid_snapshot()
    assert len(cells) == 1
    assert cells[0]["sample_count"] == 1


def test_same_packet_heard_by_two_ears_is_two_rows(db, coverage):
    coverage.add_observation(dict(CLIENT_SEED))
    coverage.add_observation(dict(BASE))
    status = coverage.add_observation(dict(BASE, listener_node=1000))
    assert status is not DUPLICATE_OBS
    assert _rows(db) == 3   # client seed + two ears


def test_different_packet_id_is_not_a_duplicate(db, coverage):
    coverage.add_observation(dict(BASE))
    coverage.add_observation(dict(BASE, pkt_id=4243))
    assert _rows(db) == 2


def test_different_sender_is_not_a_duplicate(db, coverage):
    """pkt_id spaces are per-sender; two nodes can share a packet id."""
    coverage.add_observation(dict(BASE))
    coverage.add_observation(dict(BASE, actor_node=222))
    assert _rows(db) == 2


def test_client_and_observer_reports_are_never_deduped(db, coverage):
    """Scope guard: the guard is for server-ear RF receptions only.

    Client/observer reports repeat legitimately (corroborating stationarity is
    how a cell climbs to TEAL — tests/test_observer.py G12), and a phone can
    never forge an RF hearing.
    """
    for src in ("app", "obs"):
        first = coverage.add_observation(dict(BASE, src=src))
        again = coverage.add_observation(dict(BASE, src=src, ts=2000))
        assert first is not DUPLICATE_OBS
        assert again is not DUPLICATE_OBS
    assert _rows(db) == 4


def test_observations_without_packet_id_are_all_kept(db, coverage):
    """Synthetic misses / poll timeouts (pkt_id 0 or NULL) repeat meaningfully."""
    for pkt in (0, None, 0):
        coverage.add_observation({k: v for k, v in BASE.items()
                                  if k != "pkt_id"} | {"pkt_id": pkt})
    assert _rows(db) == 3


def test_observation_without_listener_is_never_deduped(db, coverage):
    """No ear identity -> cannot claim it is the same reception."""
    obs = {k: v for k, v in BASE.items() if k != "listener_node"}
    coverage.add_observation(dict(obs))
    coverage.add_observation(dict(obs))
    assert _rows(db) == 2


def test_reconnect_burst_dedupes_against_existing_rows(db, coverage):
    """The real reconnect shape: a batch seen before, replayed after reconnect."""
    burst = [dict(BASE, pkt_id=5000 + i, ts=1000 + i) for i in range(5)]
    for o in burst:
        assert coverage.add_observation(dict(o)) is not DUPLICATE_OBS
    # radio replays the same five on reconnect
    for o in burst:
        assert coverage.add_observation(dict(o, ts=900_000)) is DUPLICATE_OBS
    assert _rows(db) == 5
    assert coverage.duplicates_skipped == 5


def test_sink_does_not_fan_out_duplicates(db, coverage):
    """No duplicate 'heard' event (and thus no duplicate dot) for a replay."""
    from wardriving.app import Hub, RecordingSink

    import json
    import queue

    hub = Hub()
    sink = RecordingSink(db, coverage, hub)
    q = queue.Queue()
    hub.add(("test-ws", q))
    drained = []

    def _drain():
        while True:
            try:
                item = q.get_nowait()
            except queue.Empty:
                return
            evt = json.loads(item) if isinstance(item, str) else item
            if evt.get("type") == "heard":
                drained.append(evt)

    sink.on_observation(dict(BASE))
    _drain()
    sink.on_observation(dict(BASE, ts=2000))   # replay
    _drain()
    assert len(drained) == 1
    with db.conn() as c:
        dots = c.execute("SELECT COUNT(*) n FROM client_dots").fetchone()["n"]
    assert dots <= 2   # one reception's dot(s), never doubled
