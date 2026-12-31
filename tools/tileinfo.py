#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Inspect a rendered coverage tile: non-transparent pixel count + bbox."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".venv", "lib", f"python{sys.version_info[0]}.{sys.version_info[1]}", "site-packages"))
from PIL import Image

im = Image.open(sys.argv[1]).convert("RGBA")
nontrans = sum(1 for p in im.getdata() if p[3] > 0)
print(f"size={im.size} non-transparent_px={nontrans} bbox={im.getbbox()}")
