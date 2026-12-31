# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Auto-reconnect radio toggle (t_ced230b2).

Pins the gate contract by extracting the REAL functions from radio.js
(autoReconnectEnabled — the persisted-config reader used at every
reconnect entry point) and app.js (loadAutoReconnect / nextAutoReconnectCfg)
and driving them under node with a stubbed localStorage:

- absent key => ON (existing installs keep today's behavior)
- {enabled:false} => OFF; {enabled:true} => ON; corrupt JSON => ON
- source-level: connectBLE's silent getDevices() path, reconnect() and
  resume() all consult the gate (read fresh, not cached at toggle time)
"""

import shutil
import subprocess
from pathlib import Path

import pytest

CLIENT = Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client"
RADIO_JS = CLIENT / "radio.js"
APP_JS = CLIENT / "app.js"
INDEX_HTML = CLIENT / "index.html"
NODE = shutil.which("node")


def _extract_fn(path, name):
    src = path.read_text(encoding="utf-8")
    start = src.index(f"function {name}")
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


@pytest.mark.skipif(not NODE, reason="node not installed")
def test_absent_key_defaults_on_and_off_persists():
    body = (
        "const AUTO_RECONNECT_KEY = \"wardriving-autoreconnect\";\n"
        "const __store = {};\n"
        "const localStorage = { getItem: (k) => (k in __store ? __store[k] : null), "
        "setItem: (k, v) => { __store[k] = String(v); }, removeItem: (k) => { delete __store[k]; } };\n"
    )
    fns = "\n".join([
        _extract_fn(RADIO_JS, "autoReconnectEnabled"),
        _extract_fn(APP_JS, "loadAutoReconnect"),
        _extract_fn(APP_JS, "nextAutoReconnectCfg"),
    ])
    script = r"""
console.log("absent=" + autoReconnectEnabled());
console.log("loaded-absent=" + JSON.stringify(loadAutoReconnect()));
__store["wardriving-autoreconnect"] = JSON.stringify({enabled: false});
console.log("off=" + autoReconnectEnabled());
console.log("loaded-off=" + JSON.stringify(loadAutoReconnect()));
__store["wardriving-autoreconnect"] = JSON.stringify({enabled: true});
console.log("on=" + autoReconnectEnabled());
__store["wardriving-autoreconnect"] = "{not json";
console.log("corrupt=" + autoReconnectEnabled());
console.log("next-off=" + JSON.stringify(nextAutoReconnectCfg({enabled: true}, false)));
console.log("next-on=" + JSON.stringify(nextAutoReconnectCfg({enabled: false}, true)));
process.exit(0);
"""
    p = subprocess.run([NODE, "--input-type=module", "-e", body + fns + "\n" + script],
                       capture_output=True, text=True, timeout=30)
    assert p.returncode == 0, p.stderr[-800:]
    out = p.stdout
    assert "absent=true" in out, out
    assert 'loaded-absent={"enabled":true}' in out, out
    assert "off=false" in out, out
    assert 'loaded-off={"enabled":false}' in out, out
    assert "on=true" in out, out
    assert "corrupt=true" in out, out
    assert 'next-off={"enabled":false}' in out, out
    assert 'next-on={"enabled":true}' in out, out


def test_radio_entry_points_consult_the_gate():
    src = RADIO_JS.read_text(encoding="utf-8")
    # Silent BLE path gated before getDevices()
    assert "autoReconnectEnabled() && navigator.bluetooth" in src
    # resume() gates before any re-attach attempt
    resume = src[src.index("async resume()"):]
    assert resume.index("autoReconnectEnabled()") < resume.index("if (connected)")
    # reconnect() gates before touching the cached handle
    rec = src[src.index("async reconnect()"):]
    assert rec.index("autoReconnectEnabled()") < rec.index("connected = false")


def test_settings_ui_and_version():
    html = INDEX_HTML.read_text(encoding="utf-8")
    assert 'id="autoReconnectToggle"' in html
    assert 'id="slblAutoReconnectOff"' in html and 'id="slblAutoReconnectOn"' in html
    app = APP_JS.read_text(encoding="utf-8")
    assert 'const AUTO_RECONNECT_KEY = "wardriving-autoreconnect"' in app
    assert "autoReconnectToggleEl" in app and "updateAutoReconnectUI()" in app
    # auto-reconnect shipped in v186. Pin the version as a FLOOR (>= 186), not an
    # exact match: the client version only ever moves up, so an exact '"186"' pin
    # would re-break on every future client-asset bump (v187, v188, ...).
    ver = (CLIENT / "version.js").read_text(encoding="utf-8")
    assert int(ver.split('CLIENT_VERSION = "')[1].split('"')[0]) >= 186
