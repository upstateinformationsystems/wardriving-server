# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""P6 — WebSocket fan-out batching.

Contract under test:
  * a client that opts in (`/ws?batch=1`) gets ONE frame per flush holding every
    buffered event, in publish order, with no loss;
  * a client that does not opt in keeps the original one-payload-per-event queue,
    so open tabs / older clients are untouched;
  * the batch frame is valid JSON and its events are the same objects that were
    published (joined, not re-serialised);
  * removing a socket releases its buffer, and an idle flush returns nothing.
"""
import json

from wardriving.app import Hub, _ws_wants_batch


class FakePath:
    def __init__(self, path):
        self.path = path


class FakeWs:
    def __init__(self, path=None):
        if path is not None:
            self.request = FakePath(path)


def test_batch_frame_coalesces_every_event():
    hub = Hub()
    ws = FakeWs("/ws?batch=1")
    hub.add(ws, batch=True)
    for i in range(10):
        hub.publish({"type": "heard", "n": i})
    frame = hub.flush_batch(ws)
    assert frame is not None
    ev = json.loads(frame)
    assert ev["type"] == "batch"
    assert [e["n"] for e in ev["events"]] == list(range(10))
    assert hub.flush_batch(ws) is None          # buffer cleared, nothing to send


def test_batch_is_one_frame_not_one_per_event():
    hub = Hub()
    ws = FakeWs("/ws?batch=1")
    hub.add(ws, batch=True)
    for i in range(500):
        hub.publish({"type": "obs", "i": i})
    sent = []
    while True:
        f = hub.flush_batch(ws)
        if f is None:
            break
        sent.append(f)
    assert len(sent) == 1                       # 500 events -> 1 frame
    assert len(json.loads(sent[0])["events"]) == 500


def test_legacy_client_unchanged():
    hub = Hub()
    ws = object()
    hub.add(ws)                                 # no batch flag
    hub.publish({"type": "heard", "n": 1})
    assert json.loads(hub.drain(ws))["n"] == 1
    assert hub.drain(ws) is None
    assert hub.flush_batch(ws) is None


def test_mixed_clients_both_receive():
    hub = Hub()
    legacy, batched = object(), FakeWs("/ws?batch=1")
    hub.add(legacy)
    hub.add(batched, batch=True)
    hub.publish({"type": "heard", "n": 7})
    assert json.loads(hub.drain(legacy))["n"] == 7
    assert json.loads(hub.flush_batch(batched))["events"][0]["n"] == 7


def test_remove_releases_the_buffer():
    hub = Hub()
    ws = FakeWs("/ws?batch=1")
    hub.add(ws, batch=True)
    hub.publish({"type": "heard"})
    hub.remove(ws)
    assert hub.flush_batch(ws) is None
    assert hub._batches == {}


def test_wants_batch_reads_request_path():
    assert _ws_wants_batch(FakeWs("/ws?batch=1")) is True
    assert _ws_wants_batch(FakeWs("/ws")) is False
    assert _ws_wants_batch(object()) is False    # fake sockets keep legacy mode


def test_batch_survives_a_full_tick_without_events():
    """Idle tick must not emit an empty batch frame."""
    hub = Hub()
    ws = FakeWs("/ws?batch=1")
    hub.add(ws, batch=True)
    assert hub.flush_batch(ws) is None
