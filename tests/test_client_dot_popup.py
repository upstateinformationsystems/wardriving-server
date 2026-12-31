# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Session-dot click popup (client, v144).

Clicking a session dot on the client-positions-fill layer opens a PERSISTENT
popup describing the dot (mirrors the node-badge popup: stays until the user
clicks away or presses X). The popup content is built by the pure
``clientDotPopupHTML(f)`` so it is unit-testable in the node harness; the
wiring (map.on click on the dot layer + version bump) is asserted by grep.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "app.js"
VERSION_JS = Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "version.js"
NODE = shutil.which("node")


def _extract_fn(name):
    src = APP_JS.read_text(encoding="utf-8")
    start = src.index(f"function {name}")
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


def _const_block(name):
    """Return `const <name> … }` from app.js (object literal or arrow fn)."""
    src = APP_JS.read_text(encoding="utf-8")
    start = src.index(f"const {name} ")
    brace = src.index("{", start)
    depth, i = 0, brace
    while True:
        c = src[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 2]  # include `;` after the closing }
        i += 1


HARNESS = r"""
const DOT_PENDING = "pending";
const DOT_RX = "rx", DOT_RELATED = "related", DOT_CONFIRMED = "confirmed",
      DOT_NONE = "none", DOT_SKIPPED = "skipped", DOT_CONGESTED = "congested",
      DOT_SKIP_OTHER = "skip_other", DOT_OBS_TEAL = "obs_teal", DOT_OBS_YELLOW = "obs_yellow";
const DOT_GRAY = "#9aa0a6", DOT_PURPLE = "#b388ff", DOT_CYAN = "#17a2b8",
      DOT_GREEN = "#1e7e34", DOT_RED = "#bd2130", DOT_BLACK = "#000000",
      DOT_WHITE = "#ffffff", DOT_PINK = "#ff69b4", DOT_TEAL = "#0d9488", DOT_YELLOW = "#fadb14";
"""


def _run(script):
    body = (
        HARNESS + "\n"
        + _const_block("_dotWhy") + "\n"
        + _const_block("_dotSrc") + "\n"
        + _const_block("_dotAgo") + "\n"
        + _extract_fn("clientDotPopupHTML") + "\n"
        + script
    )
    p = subprocess.run([NODE, "--input-type=module", "-e", body],
                       capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise AssertionError(f"node failed: {p.stderr[-800:]}")
    return p.stdout.strip()


def _dot(status, src="report", coords=(-98.779876, 10.964812), ago_ms=145000):
    feat = {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": list(coords)} if coords else None,
        "properties": {"id": 1, "t": 0, "src": src, "status": status, "color": "#000"},
    }
    return f"clientDotPopupHTML({feat.__str__()!r})"


def test_po_confirmed_popup_labels_the_dot():
    """A server-confirmed (green) dot is described as server-confirmed with
    the RF rationale, its source, age and coordinates — all in text."""
    out = _run(r"""
const t = Date.now();
const f = { geometry: { type: "Point", coordinates: [-98.779876, 10.964812] },
            properties: { id: 1, t: t - 145000, src: "report", status: "confirmed", color: "#1e7e34" } };
console.log(clientDotPopupHTML(f));
""")
    assert "Server-confirmed" in out and "server ear heard it by RF" in out
    assert "source: position report" in out
    assert "10.96481, -98.77988" in out or "-98.77988, 10.96481" in out
    assert "2m ago" in out


@pytest.mark.parametrize("status,expect", [
    ("none", "No relay"),
    ("pending", "Polled"),
    ("rx", "Radio packet"),
    ("related", "Relayed"),
    ("skipped", "covered"),
    ("congested", "busy"),
    ("skip_other", "pacing"),
    ("bogus-status", "Dot"),
])
def test_po_each_status_has_a_human_description(status, expect):
    out = _run(f"""
const t = Date.now();
const f = {{ geometry: null,
  properties: {{ id: 2, t, src: "skip", status: "{status}", color: "#000" }} }};
console.log(clientDotPopupHTML(f));
""")
    assert expect in out, f"status {status} -> {out!r}"


def test_po_no_geometry_omits_coordinate_line():
    out = _run(r"""
const t = Date.now();
const f = { geometry: null,
  properties: { id: 3, t, src: "rx", status: "rx", color: "#b388ff" } };
console.log(clientDotPopupHTML(f));
""")
    assert "Radio packet" in out
    assert "," not in re.sub(r"source:.*", "", out)  # no coords when geometry absent
    assert "radio packet" in out


def test_po_click_handler_and_version_bump_present():
    """The map wiring (click on the dot layer → persistent popup) and the
    version bump that forces phones to reload the new client are both live."""
    src = APP_JS.read_text(encoding="utf-8")
    assert 'map.on("click", "client-positions-fill"' in src
    assert "closeButton: true" in src
    assert "clientDotPopupHTML(f)" in src
    v = re.search(r'CLIENT_VERSION\s*=\s*"(\d+)"', VERSION_JS.read_text(encoding="utf-8"))
    assert v and int(v.group(1)) >= 144, "version.js must be bumped for client changes"


def test_po_builder_declared_after_dot_status_consts():
    """The builder's consts use `[DOT_*]` computed keys, so they MUST appear
    AFTER the DOT_* const declarations — otherwise evaluating them at module
    scope throws a TDZ ReferenceError that kills the whole client on load
    (regression guard for the v144 load crash)."""
    src = APP_JS.read_text(encoding="utf-8")
    assert "const DOT_PENDING" in src and "const _dotWhy" in src
    assert src.index("const _dotWhy") > src.index("const DOT_PENDING"), (
        "clientDotPopupHTML's consts must be declared after the DOT_* constants "
        "(module-init computed keys would TDZ-reference them otherwise)"
    )
    assert "function clientDotPopupHTML" in src
