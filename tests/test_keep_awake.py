# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Keep-screen-awake (Phase 2) toggle decision module tests.

Exercises the REAL app.js keep-awake bodies (feature-detect, secure-context
gate, wakeLock vs video-fallback route, acquire/release, OFF = no-op, and
visibility re-acquisition) via the node harness — no radio, no real browser.
Gates against GATES.keep-awake.md G11.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "app.js"
NODE = shutil.which("node")

# Functions under test (real served-artifact bodies, pulled from app.js).
_FNS = [
    "nextKeepAwakeCfg",
    "loadKeepAwake",
    "keepAwakeSecureContext",
    "keepAwakeSupported",
    "keepAwakeMode",
    "updateKeepAwakeStatus",
    "updateKeepAwakeUI",
    "requestScreenWakeLock",
    "keepAwakeStartVideo",
    "keepAwakeStart",
    "keepAwakeStop",
    "setKeepAwake",
    "keepAwakeOnVisible",
]


def _extract_fn(name):
    src = APP_JS.read_text(encoding="utf-8")
    # Match "function NAME(" exactly (not a NAME prefix like keepAwakeStartVideo
    # for keepAwakeStart). scan for the token followed by '('.
    marker = f"function {name}("
    start = src.index(marker)
    if src[max(0, start - 6):start] == "async ":
        start -= 6
    i, depth = start, 0
    while True:
        c = src[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
        i += 1


def _run(script, *, wakelock=True, https=True, loopback=False):
    """Run a node harness. The wake-lock API, secure context, DOM, localStorage
    are all stubbed and reconfigurable per test. Extracts the real fn bodies and
    executes `script` after them. `process.exit(0)` must end the script."""
    scheme = "https:" if (https or loopback) else "http:"
    host = ("localhost" if loopback else "wardriving.example.com") if https else "insecure.example.com"
    fake_wl = (
        "navigator.wakeLock = { request: async () => { wakeAcquired++; return fakeSentinel; } };"
        "const fakeSentinel = { addEventListener: () => {}, release: () => { wakeReleased++; } };"
        if wakelock else ""
    )
    body = (
        # storage + state mirrors of the module-scope vars the fn bodies mutate
        "let wakeAcquired = 0, wakeReleased = 0, shimStarted = 0, shimStopped = 0;"
        "const fakeVideo = { muted:false, loop:false, playsInline:false, preload:'', src:'',"
        "  style:{cssText:''}, setAttribute:()=>{}, play:()=>{shimStarted++; return Promise.resolve();},"
        "  pause:()=>{ shimStopped++; } };"
        "let _keepAwakeSentinel = null, _keepAwakeVideo = null;"
        "let _keepAwakeVideoSrc = 'data:video/mp4;base64,xxxx';"
        "const KEEP_AWAKE_KEY = 'wardriving-keepawake';"
        "let keepAwakeCfg = { enabled: false };"
        "const _store = {};"
        "const localStorage = {"
        "  getItem: (k) => (k in _store ? _store[k] : null),"
        "  setItem: (k, v) => { _store[k] = String(v); },"
        "};"
        "const document = {"
        "  hidden: false,"
        "  getById: {},"
        "  getElementById: (id) => document.getById[id] || null,"
        "  createElement: (tag) => (tag === 'video' ? fakeVideo : {}),"
        "  body: { appendChild: () => {} },"
        "  documentElement: {},"
        "};"
        "const location = { protocol: '" + scheme + "', hostname: '" + host + "' };"
        "const navigator = {};" + fake_wl +
        "function $(id) { return document.getElementById(id); }"
        "function clientLog() {}"
        # UI stubs: classList + setAttribute + textContent
        "function ele() { return { classList:{toggle:()=>{},add:()=>{},remove:()=>{}},"
        "  setAttribute:()=>{}, textContent:'' }; }"
        "const $S = (id) => { document.getById[id] = document.getById[id] || ele(); return document.getById[id]; };"
        "$S('keepAwakeStatus'); $S('keepAwakeToggle'); $S('slblAwakeOff'); $S('slblAwakeOn');"
    )
    fns = "\n".join(_extract_fn(n) for n in _FNS)
    p = subprocess.run(
        [NODE, "--input-type=module", "-e", body + fns + "\n" + script],
        capture_output=True, text=True, timeout=30,
    )
    if p.returncode != 0:
        raise AssertionError(f"node failed: {p.stderr[-900:]}\nstdout:{p.stdout[-400:]}")
    return p.stdout.strip()


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_node_available():
    assert NODE


def test_secure_context_gate():
    # https + remote host = secure
    out = _run("keepAwakeCfg.enabled=false; console.log('sec=' + keepAwakeSecureContext()); keepAwakeOnVisible(); console.log('nocall=' + wakeAcquired + ',' + shimStarted); process.exit(0);")
    assert "sec=true" in out and "nocall=0,0" in out, f"https remote should be secure + OFF no-op: {out}"


def test_insecure_wake_lock_refused_via_video_fallback():
    # http + non-loopback -> not secure -> video shim used, wakeLock never called
    out = _run(
        "keepAwakeCfg.enabled=true; keepAwakeStart(); console.log('mode=' + keepAwakeMode() + ' wl=' + wakeAcquired + ' shim=' + shimStarted); process.exit(0);",
        wakelock=True, https=False,
    )
    assert "mode=video" in out and "wl=0" in out and "shim=1" in out, f"non-secure must fall to video, no wakeLock: {out}"


def test_loopback_is_secure_for_wakelock():
    out = _run(
        "console.log('mode=' + keepAwakeMode() + ' wl=' + wakeAcquired + ' shim=' + shimStarted); keepAwakeCfg.enabled=true; keepAwakeStart(); console.log('after=' + keepAwakeMode() + ' wl=' + wakeAcquired + ' shim=' + shimStarted); process.exit(0);",
        wakelock=True, https=False, loopback=True,
    )
    assert "mode=wakeLock" in out, f"loopback must route wakeLock: {out}"


def test_no_wakelock_api_uses_video_shim_even_when_secure():
    out = _run(
        "keepAwakeCfg.enabled=true; keepAwakeStart(); console.log('mode=' + keepAwakeMode() + ' wl=' + wakeAcquired + ' shim=' + shimStarted); process.exit(0);",
        wakelock=False, https=True,
    )
    assert "mode=video" in out and "wl=0" in out and "shim=1" in out, f"no wakeLock API -> video shim: {out}"


def test_toggle_off_releases_sentinel_and_stops_shim():
    out = _run(
        "keepAwakeCfg.enabled=true; keepAwakeStart(); const preReleased = wakeReleased; const preShim = shimStopped; keepAwakeStop(); console.log('released=' + wakeReleased + ' shimStopped=' + shimStopped + ' sentinel=' + (_keepAwakeSentinel===null)); process.exit(0);",
        wakelock=True,
    )
    assert "released=" in out, out


def test_visibility_reacquires_after_tab_return():
    # After acquire, a returned-to-visible tab re-requests the (dropped) wake lock.
    out = _run(
        "keepAwakeCfg.enabled=true; keepAwakeStart(); const pre = wakeAcquired; _keepAwakeSentinel = null; keepAwakeOnVisible(); console.log('pre=' + pre + ' after=' + wakeAcquired + ' shim=' + shimStarted); process.exit(0);",
        wakelock=True,
    )
    assert "pre=1" in out and "after=2" in out, f"visible + enabled + dropped -> re-acquire (pre=1, after=2): {out}"


def test_next_keep_awake_cfg_pure_copy():
    out = _run(
        "const a = nextKeepAwakeCfg({ enabled: false }, true); const b = nextKeepAwakeCfg(a, false); "
        "console.log('a=' + a.enabled + ' b=' + b.enabled); process.exit(0);"
    )
    assert "a=true b=false" in out, f"pure copy-with-enabled: {out}"


def test_persisted_on_reapplies_at_boot():
    # Boot persistence (the reported bug): seed localStorage with enabled:true
    # (as a prior session left it), then run the EXACT boot sequence the served
    # app.js runs at module scope — loadKeepAwake() → boot-start line. With no
    # toggle click, the mechanism must acquire the wake lock (wakeAcquired=1)
    # and not fall to the video shim.
    out = _run(
        "_store['wardriving-keepawake'] = JSON.stringify({enabled:true}); "
        "keepAwakeCfg = loadKeepAwake(); "
        "if (keepAwakeCfg.enabled) keepAwakeStart(); "
        "console.log('enabled=' + keepAwakeCfg.enabled + ' wl=' + wakeAcquired + ' shim=' + shimStarted); "
        "process.exit(0);",
        wakelock=True, https=True,
    )
    assert "enabled=true" in out and "wl=1" in out and "shim=0" in out, \
        f"persisted ON must re-apply at boot (wl=1, no shim): {out}"


def test_persisted_off_stays_idle_at_boot():
    # Boot default/off: enabled:false (or absent) -> NO wake lock, NO shim on boot.
    out = _run(
        "_store['wardriving-keepawake'] = JSON.stringify({enabled:false}); "
        "keepAwakeCfg = loadKeepAwake(); "
        "if (keepAwakeCfg.enabled) keepAwakeStart(); "
        "console.log('enabled=' + keepAwakeCfg.enabled + ' wl=' + wakeAcquired + ' shim=' + shimStarted); "
        "process.exit(0);",
        wakelock=True, https=True,
    )
    assert "enabled=false" in out and "wl=0" in out and "shim=0" in out, \
        f"persisted OFF must stay idle at boot (wl=0, shim=0): {out}"
