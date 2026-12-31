#!/usr/bin/env python3
# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Gate S1 (t_54c99f51): every _build closure passed to _json_cached must be
request-context-free — SWR may run it on a background rebuild thread where
Flask's request proxy is unbound (a request.* inside would raise). Exit 0 =
clean; prints offending (function, line) pairs otherwise.
"""
import ast
import sys

path = sys.argv[1] if len(sys.argv) > 1 else "wardriving/app.py"
tree = ast.parse(open(path).read(), path)
bad = []
for fn in ast.walk(tree):
    if isinstance(fn, ast.FunctionDef) and fn.name == "_build":
        for n in ast.walk(fn):
            if (isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
                    and n.value.id == "request"):
                bad.append((fn.lineno, n.lineno, ast.unparse(n)))
for fl, l, expr in bad:
    print(f"request escape: _build@L{fl} uses {expr} at L{l}")
if not bad:
    print("OK")
sys.exit(1 if bad else 0)
