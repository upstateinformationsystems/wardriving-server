# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for the field skip-dot colour checker (G20)."""
import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "field_skipdot_check.py"


@pytest.fixture(scope="module")
def mod():
    spec = importlib.util.spec_from_file_location("field_skipdot_check", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


GOOD = (
    "2026-10-06T13:12:27 INFO wardriving.app: CLIENT-DEBUG ping-skip: covered dot=#000000\n"
    "2026-10-06T13:20:01 INFO wardriving.app: CLIENT-DEBUG ping-skip: utilization dot=#ffffff\n"
    "2026-10-06T13:21:05 INFO wardriving.app: CLIENT-DEBUG ping-skip: floor dot=#ff69b4\n"
    "2026-10-06T13:21:25 INFO wardriving.app: CLIENT-DEBUG ping-skip: unknown dot=#ff69b4\n"
)


def test_all_colours_match(mod):
    rows, bad, counts = mod.classify(GOOD)
    assert len(rows) == 4
    assert bad == []
    assert counts[("covered", "#000000")] == 1
    assert counts[("utilization", "#ffffff")] == 1


def test_wrong_colour_is_flagged(mod):
    _rows, bad, _ = mod.classify("ping-skip: covered dot=#ffffff\n")
    assert bad and bad[0][2] == "#000000"           # wanted black


def test_none_dot_is_flagged(mod):
    # a skip that painted NO dot (smart off) must not read as a matching colour
    _rows, bad, _ = mod.classify("ping-skip: covered dot=none\n")
    assert bad


def test_no_skips(mod):
    rows, bad, _ = mod.classify("nothing relevant here\n")
    assert rows == [] and bad == []


def test_main_exit_codes(mod, tmp_path, capsys):
    f = tmp_path / "j.log"
    f.write_text(GOOD, encoding="utf-8")
    assert mod.main(["prog", "--file", str(f)]) == 0
    f.write_text("ping-skip: covered dot=#ffffff\n", encoding="utf-8")
    assert mod.main(["prog", "--file", str(f)]) == 1
    f.write_text("no skips\n", encoding="utf-8")
    assert mod.main(["prog", "--file", str(f)]) == 2
