# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""SerialIngest reliability: exponential backoff + reconnect-on-device-absence."""

import threading

from wardriving.ingest import SerialIngest


def test_backoff_increases_exp():
    assert SerialIngest.next_backoff(1, 2, 60) == 2.0
    assert SerialIngest.next_backoff(2, 2, 60) == 4.0
    assert SerialIngest.next_backoff(3, 2, 60) == 8.0
    assert SerialIngest.next_backoff(4, 2, 60) == 16.0


def test_backoff_caps():
    # caps at 60 regardless of attempt count
    assert SerialIngest.next_backoff(6, 2, 60) == 60.0
    assert SerialIngest.next_backoff(100, 2, 5) == 5.0


def test_backoff_never_overflows():
    # huge attempt counter (device unplugged for days) must not OverflowError
    from wardriving.ingest import SerialIngest
    assert SerialIngest.next_backoff(10_000, 2, 60) == 60.0
    assert SerialIngest.next_backoff(10**9, 2, 60) == 60.0


def test_resolve_prefers_configured_when_present(tmp_path, monkeypatch):
    from wardriving.ingest import resolve_serial_port
    dev = tmp_path / "ttyACM0"
    dev.write_bytes(b"")
    # configured port exists -> keep it
    assert resolve_serial_port(str(dev)) == str(dev)


def test_resolve_auto_detects_when_configured_absent(tmp_path, monkeypatch):
    import glob as _glob
    import os as _os

    from wardriving.ingest import resolve_serial_port
    acm = tmp_path / "ttyACM0"
    acm.write_bytes(b"")
    monkeypatch.setattr(_glob, "glob", lambda p: [str(acm)] if "ttyACM" in p else [])
    monkeypatch.setattr(_os.path, "exists", lambda p: p == str(acm))
    assert resolve_serial_port(str(tmp_path / "ttyUSB0")) == str(acm)


def test_resolve_falls_back_to_configured_when_none(tmp_path, monkeypatch):
    import glob as _glob
    import os as _os

    from wardriving.ingest import resolve_serial_port
    monkeypatch.setattr(_glob, "glob", lambda p: [])
    monkeypatch.setattr(_os.path, "exists", lambda p: False)
    missing = str(tmp_path / "ttyUSB0")
    assert resolve_serial_port(missing) == missing


def test_device_present_detects_path(tmp_path, monkeypatch):
    ing = SerialIngest(sink=None, stop_event=threading.Event(), port=str(tmp_path / "port"))
    # nonexistent -> False
    assert ing._device_present() is False
    # exists -> True
    p = tmp_path / "port"
    p.write_bytes(b"")
    assert ing._device_present() is True


def test_connect_once_retries_when_device_absent(tmp_path, monkeypatch):
    """Without a device node, _connect_once returns False (caller backs off)."""
    ing = SerialIngest(sink=None, stop_event=threading.Event(), port=str(tmp_path / "missing"))
    assert ing._connect_once() is False


def test_reconnect_loop_waits_with_backoff(tmp_path, monkeypatch):
    """run() retries with increasing delays while the device is absent."""
    import glob as glob_mod

    # keep resolve_serial_port out of the REAL host /dev (auto-detect would
    # otherwise pick an attached board and block in a 10s protocol handshake —
    # host-dependent test; exposed by the 2026-11-12 lock-skip guard)
    monkeypatch.setattr(glob_mod, "glob", lambda pat: [])

    waits = []
    stop = threading.Event()

    # monkeypatch stop.wait to capture delays (and stop after 3 attempts)
    orig_wait = stop.wait

    def fake_wait(delay):
        waits.append(delay)
        if len(waits) >= 3:
            stop.set()
        orig_wait(delay)

    stop.wait = fake_wait
    ing = SerialIngest(sink=None, stop_event=stop, port=str(tmp_path / "missing"),
                       backoff_base_s=0.05, backoff_cap_s=0.5)
    ing.run()
    # observed backoff delays: roughly base, base*2, base*4 (capped at 0.5)
    assert len(waits) >= 2
    assert waits[0] <= waits[1]


# ── 2026-11-12: resolver must home to the CONFIGURED port, never latch onto an
# auto-detected one (the 2026-11-11 double-hijack: both ward servers booted
# before USB enumerated, auto-detected the same present board, and fought over
# it for hours while their own ears sat unheard) ──────────────────────────────

_LOCKS_SAMPLE = """\
1: FLOCK  ADVISORY  READ 999 00:1d:111 0 EOF
2: FLOCK  ADVISORY  WRITE 2188 00:1d:222 0 EOF
3: POSIX  ADVISORY  WRITE 2190 00:1d:333 0 EOF
4: OFDLCK ADVISORY  WRITE -1 08:02:444 128 128
5: malformed
"""


def test_locks_parse_write_only():
    import os as _os

    from wardriving.ingest import _locked_tty_identities
    held = _locked_tty_identities(_LOCKS_SAMPLE)
    assert (_os.makedev(0, 0x1d), 222) in held   # devtmpfs + node inode
    assert (_os.makedev(0, 0x1d), 333) in held
    assert (_os.makedev(8, 2), 444) in held      # other filesystems parse too (harmless)
    assert (_os.makedev(0, 0x1d), 111) not in held   # READ locks never block
    assert all(isinstance(t, tuple) and len(t) == 2 for t in held)


def _fake_tty_seq(ingest, monkeypatch, tmp_path, glob_mod, os_mod, names, serials=None, held_names=()):
    """Materialize fake tty nodes in tmp_path; glob sees them under /dev-ish
    patterns, os.path.exists is True only for names present. Held-ness uses
    the REAL (st_dev, st_ino) of the chosen fake nodes — the same key
    /proc/locks reports — so the mock cannot diverge from kernel semantics."""
    paths = {}
    for n in names:
        p = tmp_path / n
        p.write_bytes(b"")
        paths[n] = str(p)
    monkeypatch.setattr(glob_mod, "glob",
                        lambda pat: sorted(v for n, v in paths.items() if _pat_hit(pat, n)))
    monkeypatch.setattr(os_mod.path, "exists", lambda p: p in set(paths.values()))
    held = {(lambda st: (st.st_dev, st.st_ino))(__import__("os").stat(paths[n])) for n in held_names}
    monkeypatch.setattr(ingest, "_locked_tty_identities", lambda *a: set(held))
    monkeypatch.setattr(ingest, "_tty_usb_serial",
                        lambda p: (serials or {}).get(p.rsplit("/", 1)[-1]))
    return paths


def _pat_hit(pattern, name):
    import fnmatch
    return fnmatch.fnmatch("/dev/" + name, pattern)


def test_resolve_skips_held(tmp_path, monkeypatch):
    """Auto-detect must NOT pick a port another process write-locks (two ward
    servers on one box must never fight over one radio)."""
    import glob as glob_mod
    import os as os_mod
    from wardriving import ingest

    paths = _fake_tty_seq(ingest, monkeypatch, tmp_path, glob_mod, os_mod,
                          ["ttyACM0", "ttyACM1"], held_names=["ttyACM0"])
    missing = str(tmp_path / "ttyACM9")
    assert ingest.resolve_serial_port(missing) == paths["ttyACM1"]
    # with the guard off (unit escape hatch) the raw first-hit behavior remains
    assert ingest.resolve_serial_port(missing, exclude_held=False) == paths["ttyACM0"]


def test_resolve_usb_serial(tmp_path, monkeypatch):
    """WARD_INGEST_USB_SERIAL identity filter: only the matching board's port
    is eligible (case-insensitive); non-matching/unknown-serial candidates
    are skipped."""
    import glob as glob_mod
    import os as os_mod
    from wardriving import ingest

    paths = _fake_tty_seq(ingest, monkeypatch, tmp_path, glob_mod, os_mod,
                          ["ttyACM0", "ttyACM1", "ttyACM2"],
                          serials={"ttyACM0": "AAAA", "ttyACM1": "bbbb"})
    missing = str(tmp_path / "ttyACM9")
    assert ingest.resolve_serial_port(missing, usb_serial="BBBB") == paths["ttyACM1"]
    # ttyACM2 has no serial descriptor at all → never eligible for a filtered pick
    assert ingest.resolve_serial_port(missing, usb_serial="ZZZZ") == missing


def test_resolve_configured_king(tmp_path, monkeypatch):
    """A present configured port wins even if its USB serial mismatches the
    hint (config is identity; a mismatch warns but does not hijack)."""
    from wardriving import ingest

    dev = tmp_path / "ttyUSB0"
    dev.write_bytes(b"")
    monkeypatch.setattr(ingest, "_tty_usb_serial", lambda p: "OTHER")
    assert ingest.resolve_serial_port(str(dev), usb_serial="WANT") == str(dev)


def test_rescan_homes_to_configured(tmp_path, monkeypatch):
    """The latch is dead: _rescan_target re-resolves from configured_port, so
    a server stranded on a hijack port walks home once its own ear appears."""
    from wardriving import ingest

    home = tmp_path / "ttyUSB9"
    home.write_bytes(b"")                       # ear enumerated after boot
    ing = ingest.SerialIngest(sink=None, stop_event=threading.Event(),
                              port=str(tmp_path / "ttyACM0"),       # hijack latch
                              configured_port=str(home))
    ing._rescan_target()
    assert ing.port == str(home)


def test_rescan_holds_hijack_until_home_absent(tmp_path, monkeypatch):
    """While the configured port is absent, the current target is KEPT (no
    flapping between candidates); auto-detect may move it, the old latch may not."""
    import glob as glob_mod
    import os as os_mod
    from wardriving import ingest

    paths = _fake_tty_seq(ingest, monkeypatch, tmp_path, glob_mod, os_mod, ["ttyACM0"])
    home = str(tmp_path / "ttyACM9")
    ing = ingest.SerialIngest(sink=None, stop_event=threading.Event(),
                              port=str(tmp_path / "ttyACM0"), configured_port=home)
    ing._rescan_target()
    assert ing.port == paths["ttyACM0"]         # auto-detected (guard-clean)


def test_build_ingest_serial_threads_identity(tmp_path, monkeypatch):
    """build_ingest wires WARD_INGEST_USB_SERIAL + the home port into SerialIngest."""
    import glob as glob_mod
    import os as os_mod
    from wardriving import ingest

    monkeypatch.setattr(glob_mod, "glob", lambda pat: [])
    monkeypatch.setattr(os_mod.path, "exists", lambda p: False)
    monkeypatch.setattr(ingest, "_locked_tty_identities", lambda *a: set())
    home = str(tmp_path / "ttyUSB3")
    ing = ingest.build_ingest("serial", None, home, threading.Event(),
                              env={"WARD_INGEST_USB_SERIAL": "ABCD"})
    assert ing.configured_port == home
    assert ing.usb_serial == "ABCD"
    assert ing.port == home                     # absent everywhere → configured fallback
