# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""P5 step 1 — /api/grid and /api/nodes are served with compact separators.

The payload is large (hundreds of rows polled every 10-30 s), and Flask's
`json.dumps` default emits `", "` / `": "`, which is pure overhead. The shape
must stay BYTE-identical to the compact serialisation of its own parsed data:
if someone later widens the response (or swaps in `jsonify`, which respects
`JSONIFY_PRETTYPRINT_REGULAR`), these tests fail instead of the payload
silently regressing ~10%.
"""
import json


def _served(client, path):
    r = client.get(path)
    assert r.status_code == 200
    return r.get_data(as_text=True)


def test_grid_is_compact(app):
    body = _served(app.test_client(), "/api/grid")
    assert body == json.dumps(json.loads(body), separators=(",", ":"))
    assert "}, {" not in body and '": ' not in body


def test_nodes_is_compact(app):
    body = _served(app.test_client(), "/api/nodes")
    assert body == json.dumps(json.loads(body), separators=(",", ":"))
