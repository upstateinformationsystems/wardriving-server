# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""A radio reconnect / background-resume catch-up ping must honour the Smart
decision, not blindly transmit into an already-covered cell (G21)."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

CLIENT = Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client"
APP_JS = CLIENT / "app.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def _extract(src, marker):
    start = src.index(marker)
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


JS = (
    "let smartCfg={enabled:false};\n"
    "let log=[];\n"
    "function smartTick(){log.push('smart');}\n"
    "let _surveyPing=function(){log.push('send');};\n"
    + _extract(APP_JS.read_text(encoding="utf-8"), "function surveyPingNow")
    + """
const R={};
smartCfg.enabled=false; log=[]; surveyPingNow(); R.off=log.slice();
smartCfg.enabled=true;  log=[]; surveyPingNow(); R.on=log.slice();
console.log(JSON.stringify(R));
"""
)


@pytest.fixture(scope="module")
def res():
    out = subprocess.run([NODE, "-e", JS], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_survey_ping_now_honours_smart(res):
    assert res["off"] == ["send"]      # Smart off -> legacy: just transmit
    assert res["on"] == ["smart"]      # Smart on  -> route through the decision


def test_resume_uses_survey_ping_now():
    js = APP_JS.read_text(encoding="utf-8")
    assert "function surveyPingNow(" in js
    # the background-resume catch-up must NOT call the raw sender directly
    i = js.index("function resumeLinkFromBackground")
    block = js[i:i + 1200]
    assert "surveyPingNow();" in block
    assert "_surveyPing();" not in block
