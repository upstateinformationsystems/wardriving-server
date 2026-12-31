# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Legend DISPLAY order = rainbow spectrum, pinned on BOTH surfaces' invariants.

The legend's visual order and the promotion RANK ladder are two DIFFERENT
arrays (kanban t_ef511d76, 2026-11-19): this test pins

  * the web legend row order in index.html (rainbow, achromatic tail last),
  * the label -> status legendMap in app.js (palette recoloring still resolves
    every row, including the new Gray/Dead(3) and Pink/Co-travel(10) rows),
  * that the HTML default swatch colors match app.js PALETTES.default for the
    same statuses (no stale hand-picked hexes),
  * and that the server RANK ladder (GET /api/ladder payload) is UNCHANGED by
    the display reorder — order[0]=DROP ... order[-1]=BIDIR, same keys.

Android pins the identical list as StatusPalette.LEGEND_DISPLAY
(core/src/test in wardriving-native); the two tests fail together on drift.
"""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Canonical rainbow DISPLAY order (status numbers, top row -> bottom row).
DISPLAY = [0, 9, 1, 8, 5, 6, 10, 3, 11]
DISPLAY_WORDS = ["Red", "Yellow", "Green", "Teal", "Cyan", "Purple", "Pink", "Gray", "STD"]
DISPLAY_HEX = ["#bd2130", "#fadb14", "#1e7e34", "#0d9488",
               "#17a2b8", "#6f42c1", "#ff69b4", "#6c757d", "#9db4c0"]


def _legend_rows():
    html = (ROOT / "wardriving" / "static" / "client" / "index.html").read_text()
    block = html.split('<div class="legend">', 1)[1].split("tileinfo", 1)[0]
    return re.findall(
        r'<div><span class="sw" style="background:(#\w+)"></span>([^<]+)</div>',
        block)


def test_display_row_order_is_rainbow():
    rows = _legend_rows()
    words = [txt.split("·")[0].strip() for hexv, txt in rows[:9]]
    assert words == DISPLAY_WORDS
    hexes = [hexv for hexv, txt in rows[:9]]
    assert hexes == DISPLAY_HEX


def test_skip_dot_rows_survive():
    # Rows after the 8 status rows keep the dot-skip semantics (Black/White/
    # Pink skipped ...) — the reorder must not swallow them.
    rows = _legend_rows()
    tail = [txt for hexv, txt in rows[9:]]
    assert any(t.startswith("Black") for t in tail)
    assert any(t.startswith("White") for t in tail)
    assert any(t.startswith("Pink· skipped") for t in tail)


def _js(path):
    return (ROOT / "wardriving" / "static" / "client" / path).read_text()


def test_legend_map_resolves_every_display_row():
    m = re.search(r"const legendMap = \{([^}]*)\}", _js("app.js"))
    assert m, "legendMap not found in app.js"
    pairs = dict(re.findall(r"(\w+):\s*(\d+)", m.group(1)))
    for word, st in zip(DISPLAY_WORDS, DISPLAY):
        assert pairs.get(word) == str(st), f"legendMap missing {word}->{st}"


def test_html_defaults_match_default_palette():
    m = re.search(r"default:\s*\{([^}]*)\}", _js("app.js"))
    assert m, "PALETTES.default not found in app.js"
    pal = {int(k): v for k, v in
           re.findall(r"(\d+):\s*\"(#\w+)\"", m.group(1))}
    for word, st, hexv in zip(DISPLAY_WORDS, DISPLAY, DISPLAY_HEX):
        assert pal[st] == hexv, f"HTML swatch {word} {hexv} != palette {pal[st]}"


def test_rank_ladder_axis_untouched():
    from wardriving import db, ladder
    payload = ladder.as_payload()
    assert set(payload) == {"name", "order", "green_set"}
    order = payload["order"]
    assert order[0] == db.COV_DROP
    assert order[-1] == db.COV_BIDIR
    # The display axis is NOT the rank axis — this is the whole point of the
    # change; if someone re-sorts the legend by rank again this test fires.
    assert order != DISPLAY
