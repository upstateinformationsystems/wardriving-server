# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the WARD_HEARD_DELAY_MS test knob (dot lifecycle demo).

The knob holds ONLY the RF server-confirm ("heard") WebSocket push for
observations with src=="rf" — the signal the client uses to turn a dot green.
Non-RF observations (e.g. the client's own src=="app" report echo) and a
delay of 0 must push immediately.
"""
import time

from wardriving.app import RecordingSink


class FakeHub:
    def __init__(self):
        self.events = []

    def publish(self, evt):
        self.events.append(evt)


class FakeCoverage:
    def add_observation(self, obs, record_only=False):
        return {"cov": "ok"}


def test_zero_delay_pushes_rf_immediately():
    hub = FakeHub()
    sink = RecordingSink(None, FakeCoverage(), hub, heard_delay_ms=0)
    sink.on_observation({"src": "rf", "rssi": -80})
    assert len(hub.events) == 1 and hub.events[0]["type"] == "heard"


def test_non_rf_is_never_delayed():
    hub = FakeHub()
    sink = RecordingSink(None, FakeCoverage(), hub, heard_delay_ms=1000)
    sink.on_observation({"src": "app"})
    assert len(hub.events) == 1  # app echo pushed at once, not held


def test_rf_push_is_deferred_by_the_delay():
    hub = FakeHub()
    sink = RecordingSink(None, FakeCoverage(), hub, heard_delay_ms=300)
    sink.on_observation({"src": "rf", "rssi": -80})
    assert hub.events == []            # held — not yet pushed
    time.sleep(0.6)
    assert len(hub.events) == 1        # released after the delay
    assert hub.events[0]["obs"]["src"] == "rf"


def test_record_only_never_pushes():
    hub = FakeHub()
    sink = RecordingSink(None, FakeCoverage(), hub, heard_delay_ms=0)
    sink.on_observation({"src": "rf"}, record_only=True)
    assert hub.events == []
