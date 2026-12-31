# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Link watchdog: a dead serial link must reconnect, not idle forever.

Observed 2026-10-22/23: the ear's USB-serial link died with "device reports
readiness to read but returned no data (disconnected or multiple access)";
meshtastic-python's reader thread exited while `iface.nodes` still looked
populated, so the old liveness probe (nodes is None?) never fired and ingest
sat dead for 11.5 hours until a manual restart.
"""

import threading
import time

from wardriving.ingest import SerialIngest


class _FakeIface:
    def __init__(self, alive: bool):
        self.nodes = {1: {}}                     # looks healthy, as in the field
        release = threading.Event() if alive else None
        t = threading.Thread(target=(release.wait if alive else (lambda: None)),
                             daemon=True)
        t.start()
        if not alive:
            t.join()                             # exited reader thread
        self._release = release                  # keeps a 'live' thread alive
        self._rxThread = t
        self.closed = False

    def close(self):
        self.closed = True


def _ing(tmp_path, **kw):
    return SerialIngest(sink=None, stop_event=threading.Event(),
                        port=str(tmp_path / "port"), **kw)


def test_dead_reader_thread_is_detected(tmp_path):
    ing = _ing(tmp_path)
    ing.iface = _FakeIface(alive=False)
    assert ing._link_dead() == "reader thread exited"


def test_healthy_link_is_not_flagged(tmp_path):
    ing = _ing(tmp_path)
    ing.iface = _FakeIface(alive=True)
    assert ing._link_dead() is None


def test_no_interface_is_detected(tmp_path):
    ing = _ing(tmp_path)
    ing.iface = None
    assert ing._link_dead() == "no interface"


def test_listen_returns_when_device_disappears(tmp_path, monkeypatch):
    """Unplugged ear: the loop must return (so run() reconnects), not spin."""
    ing = _ing(tmp_path)
    ing._device_present = lambda: False          # device gone
    ing.iface = _FakeIface(alive=True)
    ing._sync_nodes = lambda: None
    start = time.monotonic()
    ing._listen_until_down()
    assert time.monotonic() - start < 5          # returned on the first probe
    assert ing.iface is None                     # iface torn down for reconnect


def test_listen_reconnects_on_dead_reader(tmp_path):
    ing = _ing(tmp_path)
    ing._device_present = lambda: True
    fake = _FakeIface(alive=False)
    ing.iface = fake
    ing._sync_nodes = lambda: None
    ing._listen_until_down()
    assert fake.closed is True                   # torn down
    assert ing.iface is None
    assert ing.reconnects == 1


def test_run_loop_reconnects_after_link_loss(tmp_path):
    """End to end: run() reconnects (does not exit) once the link dies."""
    stop = threading.Event()
    ing = SerialIngest(sink=None, stop_event=stop, port=str(tmp_path / "port"),
                       backoff_base_s=0.01, backoff_cap_s=0.02)
    connects = {"n": 0}

    def fake_connect():
        connects["n"] += 1
        ing.iface = _FakeIface(alive=connects["n"] > 1)   # 1st dies, 2nd lives
        return True

    ing._connect_once = fake_connect
    ing._device_present = lambda: True
    ing._sync_nodes = lambda: None

    real_listen = ing._listen_until_down

    def fake_listen():
        if ing.reconnects == 0:
            real_listen()                        # detects the dead reader
        else:
            stop.set()                           # reconnected -> end test

    ing._listen_until_down = fake_listen
    ing.run()
    assert connects["n"] == 2                    # retried after the loss
    assert ing.reconnects == 1


# ── hardened watchdog (2026-10-24): stale-fd probe + RF-silence tripwire ──

class _FakeSerial:
    """Stands in for pyserial: a dead fd makes the FIONREAD ioctl raise."""

    def __init__(self, stale: bool):
        self.stale = stale

    @property
    def in_waiting(self):
        if self.stale:
            raise OSError("ENXIO: stale tty fd")
        return 0


def test_silence_trip_decision_boundaries():
    d = SerialIngest.silence_trip_decision
    assert d(10.0, 100.0, 0, 3) == "listen"          # under the wire
    assert d(99.9, 100.0, 0, 3) == "listen"
    assert d(100.0, 100.0, 0, 3) == "reconnect"      # at/over the wire
    assert d(300.0, 100.0, 2, 3) == "reconnect"      # trips left
    assert d(300.0, 100.0, 3, 3) == "park"           # trips exhausted
    assert d(300.0, 100.0, 99, 3) == "park"          # parked stays parked


def test_serial_fd_probe_detects_stale_fd(tmp_path):
    """The 2026-10-24 wedge: node exists + reader alive, but the fd is dead.
    The ioctl probe must catch what node/thread checks cannot."""
    ing = _ing(tmp_path)
    ing.iface = _FakeIface(alive=True)               # reader thread 'alive'
    ing.iface.serial = _FakeSerial(stale=True)
    assert ing._link_dead() == "serial fd probe failed (OSError)"


def test_serial_fd_probe_healthy_is_not_flagged(tmp_path):
    ing = _ing(tmp_path)
    ing.iface = _FakeIface(alive=True)
    ing.iface.serial = _FakeSerial(stale=False)
    assert ing._link_dead() is None


def test_listen_reconnects_after_rx_silence(tmp_path):
    """No packet at all for the whole tripwire window → link presumed stale;
    tear down so run() reconnects with a fresh fd."""
    ing = _ing(tmp_path)
    ing._device_present = lambda: True
    fake = _FakeIface(alive=True)
    ing.iface = fake
    ing._sync_nodes = lambda: None
    ing.silence_tripwire_s = 0.01
    ing.silence_trip_max = 3
    ing._last_liveness = time.monotonic() - 10        # first probe runs now
    ing._last_rx_mono = time.monotonic() - 60         # deeply silent
    ing._listen_until_down()
    assert fake.closed is True
    assert ing.iface is None
    assert ing.reconnects == 1
    assert ing._silence_trips == 1


def test_listen_parks_after_max_silence_trips(tmp_path):
    """A genuinely quiet mesh must not churn reconnects: after the max trips
    the loop parks (keeps listening, logs CRITICAL) instead of tearing down."""
    ing = _ing(tmp_path)
    ing._device_present = lambda: True
    fake = _FakeIface(alive=True)
    ing.iface = fake
    ing._sync_nodes = lambda: None
    ing.silence_tripwire_s = 0.01
    ing.silence_trip_max = 2
    ing._silence_trips = 2                            # already exhausted
    ing._last_liveness = time.monotonic() - 10
    ing._last_rx_mono = time.monotonic() - 60
    ing._last_silence_crit = time.monotonic() - 7200  # CRITICAL may log once
    t = threading.Thread(target=ing._listen_until_down, daemon=True)
    t.start()
    time.sleep(1.2)                                   # a few poll cycles
    assert not fake.closed                            # parked: NOT torn down
    assert ing.reconnects == 0
    assert ing._silence_trips >= 3
    ing.stop.set()
    t.join(timeout=2)
    assert not t.is_alive()


def test_packet_stamps_liveness_and_resets_trips(tmp_path):
    ing = _ing(tmp_path)
    ing._silence_trips = 2                            # accumulated silence
    ing._note_rx()
    assert ing.rx_pkts == 1
    assert ing.last_rx_ts is not None
    assert ing._silence_trips == 0                    # any packet clears trips
    assert time.monotonic() - ing._last_rx_mono < 1.0


def test_watchdog_snapshot_fields(tmp_path):
    ing = _ing(tmp_path)
    ing.iface = None
    ing._silence_trips = 2
    ing.reconnects = 4
    s = ing.watchdog_snapshot()
    assert {"connected", "device_present", "rx_pkts", "last_rx_ts",
            "last_rx_ago_s", "silence_trips", "reconnects",
            "silence_tripwire_s", "silence_trip_max"} <= set(s)
    assert s["connected"] is False
    assert s["silence_trips"] == 2
    assert s["reconnects"] == 4


def test_run_rescans_serial_target_after_connect_failure(tmp_path):
    """Radio re-attached to a new minor must be found by re-resolve, not by
    staring at the old path until a human restarts the service."""
    stop = threading.Event()
    ing0 = SerialIngest(sink=None, stop_event=stop, port="/dev/nowhere",
                        backoff_base_s=0.01, backoff_cap_s=0.01)
    ing0._connect_once = lambda: False                # keep failing
    scans = {"n": 0}

    def fake_rescan():
        scans["n"] += 1

    ing0._rescan_target = fake_rescan

    def fake_wait(t):
        stop.set()                                     # end the loop now

    ing0.stop.wait = fake_wait
    ing0.run()
    assert scans["n"] == 1
