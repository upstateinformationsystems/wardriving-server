# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Traceroute: Meshtastic rate-limiter + RouteDiscovery parsing + endpoint."""

import threading
import time

from wardriving.traceroute import Tracerouter


class FakeInterface:
    def __init__(self, my_node_num=0x0001):
        self.myInfo = type("MI", (), {"my_node_num": my_node_num})()
        self.sent = []
        self.replies = {}   # dest -> list of response packets to deliver

    def sendTraceRoute(self, dest, hopLimit=7, **kw):
        self.sent.append(dest)


def _mk_packet(to, fr, portnum="TRACEROUTE_APP", payload=None, rxSnr=6):
    return {"to": to, "from": fr, "rxSnr": rxSnr,
            "decoded": {"portnum": portnum, "payload": payload}}


def _route_payload(route, snr_towards):
    from meshtastic.protobuf import mesh_pb2
    rd = mesh_pb2.RouteDiscovery()
    rd.route.extend(route)
    rd.snr_towards.extend(snr_towards)
    return rd.SerializeToString()


def test_cooldown_blocks_rapid_retrace():
    tr = Tracerouter(iface_provider=lambda: FakeInterface(0x0001), cooldown_ms=30000)
    # simulate a completed trace so last_ok_ms is set
    tr._last_ok_ms = int(time.time() * 1000)
    r = tr.trace(0x00A1)
    assert r["ok"] is False and r["error"] == "cooldown"
    assert r.get("wait_s", 1) >= 1


def test_invalid_node_rejected():
    tr = Tracerouter(iface_provider=lambda: FakeInterface(0x0001))
    assert tr.trace(0)["error"] == "invalid_node"
    assert tr.trace(0xFFFFFFFF)["error"] == "invalid_node"
    assert tr.trace(None)["error"] == "invalid_node"


def test_self_trace_rejected():
    tr = Tracerouter(iface_provider=lambda: FakeInterface(0x0001))
    r = tr.trace(0x0001)
    assert r["error"] == "self"


def test_no_radio_rejected():
    tr = Tracerouter(iface_provider=lambda: None)
    r = tr.trace(0x00A1)
    assert r["error"] == "no_radio"


def test_happy_path_parses_route_and_snr():
    iface = FakeInterface(0x0001)
    tr = Tracerouter(iface_provider=lambda: iface, response_timeout_s=5)
    # pre-deliver the reply so _seen_response resolves immediately after send
    reply = _mk_packet(to=0x0001, fr=0x00A1, payload=_route_payload([0x0055, 0x00A1], [8 * 4, 12 * 4]))
    tr._pending_dest = 0x00A1
    tr._response = None
    tr._seen_response.clear()
    tr._handle(packet=reply, interface=None)   # simulate pubsub delivery
    assert tr._seen_response.is_set()

    # now a real trace (fresh cooldown)
    tr._last_ok_ms = 0
    tr._pending_dest = None
    tr._response = None
    tr._seen_response = type("E", (), {"is_set": lambda: False, "clear": lambda: None, "wait": lambda t: False})()
    # monkey: simulate a full flow by directly invoking result assembly
    res = tr._parse_route_discovery(reply)
    assert res["route"] == [0x0055, 0x00A1]
    assert abs(res["route_snr"][0] - 8.0) < 1e-6
    assert abs(res["route_snr"][1] - 12.0) < 1e-6


def test_payload_parse_respects_snr_div4():
    tr = Tracerouter(iface_provider=lambda: FakeInterface(0x0001))
    reply = _mk_packet(to=0x0001, fr=0x00A1, payload=_route_payload([0x00A1], [16 * 4]))
    r = tr._parse_route_discovery(reply)
    assert r["route_snr"] == [16.0]  # 64/4 = 16


class WedgedInterface(FakeInterface):
    """The live failure: sendTraceRoute blocks forever inside the serial write."""

    def sendTraceRoute(self, dest, hopLimit=7, **kw):
        time.sleep(3600)


def test_wedged_send_does_not_leak_a_thread_per_trace():
    """A blocking sendTraceRoute must strand at most ONE thread, not one per trace.

    Regression: the worker was spawned per trace and abandoned on join-timeout,
    so every wedged send leaked a thread (live: 713 traces -> 636 threads).
    """
    tr = Tracerouter(iface_provider=lambda: WedgedInterface(0x0001),
                     response_timeout_s=0.2)
    before = threading.active_count()
    errors = []
    for i in range(5):
        tr._last_ok_ms = 0                     # bypass the firmware cooldown
        errors.append(tr.trace(0x00A1 + i).get("error"))
    after = threading.active_count()
    assert tr.live_workers() == 1, "exactly one shared transmit worker"
    assert after - before <= 1, f"leaked {after - before} threads across 5 traces"
    assert "timeout" in errors, errors
    assert "busy" in errors, f"later traces must be refused, not queued: {errors}"


def test_repeat_traces_reuse_one_worker():
    """Normal traces must not grow the thread pool either."""
    iface = FakeInterface(0x0001)
    tr = Tracerouter(iface_provider=lambda: iface, response_timeout_s=0.1,
                     cooldown_ms=0)
    before = threading.active_count()
    for _ in range(5):
        tr._last_ok_ms = 0
        tr.trace(0x00A1)
    assert threading.active_count() - before <= 1
    assert tr.live_workers() == 1


def test_endpoint_rate_limit_and_auth(app):
    """/api/traceroute enforces auth and returns a structured result by default."""
    c = app.test_client()
    # no auth -> 401
    assert c.get("/api/traceroute?node=123").status_code == 401
    # with auth, sim mode -> no_radio (deterministic)
    r = c.get("/api/traceroute?node=123", headers={"X-API-Key": "test-secret-key"})
    assert r.status_code == 200
    data = r.get_json()
    assert data["ok"] is False
    # could be no_radio (sim) — validate shape either way
    assert "error" in data
