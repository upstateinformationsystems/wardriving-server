#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Field check for smart-ping skip dots (G20).

During a drive the client logs, for every smart skip:
    CLIENT-DEBUG ping-skip: <reason> dot=<#colour|none>
That line names the decision reason AND the dot colour the client painted.
This checker asserts the colour matches the reason, i.e. the map really shows:
    covered      -> #000000  (black: cell already fully green)
    utilization  -> #ffffff  (white: channel congested)
    anything else-> #ff69b4  (pink: other hold)

Reads journalctl text on stdin (or --file PATH). Exit codes:
    0 = OK (skips seen, all colours match)      1 = MISMATCH
    2 = NO-SKIPS-SEEN (nothing to check yet)
"""
import collections
import re
import sys

MAP = {"covered": "#000000", "utilization": "#ffffff"}
PINK = "#ff69b4"
LINE = re.compile(r"ping-skip:\s*(\S+)\s+dot=(\S+)")


def classify(text):
    """-> (rows, bad, counts): rows = [(reason, dot)], bad = [(reason, dot, want)]."""
    rows = LINE.findall(text)
    bad = []
    counts = collections.Counter()
    for reason, dot in rows:
        counts[(reason, dot)] += 1
        want = MAP.get(reason, PINK)
        if dot != want:
            bad.append((reason, dot, want))
    return rows, bad, counts


def main(argv):
    data = ""
    if "--file" in argv:
        with open(argv[argv.index("--file") + 1], encoding="utf-8") as fh:
            data = fh.read()
    else:
        data = sys.stdin.read()
    rows, bad, counts = classify(data)
    for (reason, dot), n in sorted(counts.items()):
        print(f"{n:5d}  reason={reason:12s} dot={dot}")
    if not rows:
        print("NO-SKIPS-SEEN")
        return 2
    if bad:
        print(f"MISMATCH {len(bad)}: {bad[:5]}")
        return 1
    print(f"OK {len(rows)} skips, all dot colours match their reasons")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
