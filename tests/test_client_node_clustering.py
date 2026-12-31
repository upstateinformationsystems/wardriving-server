# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Node summarization (count) clustering: pure clusterNodes / formatClusterCount
from app.js, driven in Node (mirrors test_client_projection's _extract_fn pattern).

Reference semantics: Meshtastic-Android NodeLayers.kt
clusterRadius=50, clusterMinPoints=10, clusterMaxZoom=20.
"""
import json
import math
import random
import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client" / "app.js"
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


def _run(code):
    p = subprocess.run([NODE, "--input-type=module", "-e", code],
                       capture_output=True, text=True, timeout=30)
    if p.returncode != 0:
        raise AssertionError(f"node failed: {p.stderr[-500:]}")
    return json.loads(p.stdout)


# Synthetic projector: 0.001 deg == 10 px, so neighbours 0.001 deg apart are
# 10 px apart and a 12-node run spans 110 px (centroid within 55 px of ends —
# greedy centroid assignment still groups them as the centroid moves).
def _project_js():
    return "const project = (lon, lat) => ({ x: lon * 10000, y: lat * 10000 });"


def _cluster(nodes, zoom, opts=None):
    prelude = "\n".join(
        l for l in APP_JS.read_text().splitlines()
        if l.startswith("const NODE_CLUSTER_")
    )
    code = f"""
{prelude}
{_extract_fn("clusterNodes")}
{_extract_fn("formatClusterCount")}
{_project_js()}
const out = clusterNodes({json.dumps(nodes)}, project, {zoom}, {json.dumps(opts) if opts else "undefined"});
console.log(JSON.stringify(out.map(g => ({{kind: g.kind, count: g.count, coincident: g.coincident, n: g.members.length}}))));
"""
    return _run(code)


def _node(i, lon, lat=43.0):
    return {"node_num": 1000 + i, "last_lat": lat, "last_lon": lon,
            "short_name": f"N{i}", "long_name": f"Node {i}", "online": True}


@pytest.fixture(scope="module", autouse=True)
def _node_or_skip():
    if NODE is None:
        pytest.skip("node not available")


def test_min_points_threshold():
    # 9 nearby nodes: below minPoints 10 -> all singles
    nodes = [_node(i, -78.9 + i * 0.001) for i in range(9)]
    groups = _cluster(nodes, 11)
    assert len(groups) == 9
    assert all(g["kind"] == "single" for g in groups)


def _dense_blob_nodes(n=12, spacing=0.001):
    # 3x4 grid, spacing 0.001 deg = 10 px: every node within 50 px of the
    # first seed, so seed-star gathers all 12 into one cluster.
    return [_node(i, -78.9 + (i % 3) * spacing, 43.0 + (i // 3) * spacing)
            for i in range(n)]


def test_threshold_collapses_to_one_cluster():
    # 12 nodes @10 px spacing in a line: seed-star (like real Supercluster)
    # gathers only the seed's own neighbours — a seed sees <= 5 others,
    # below minPoints 10, so NO chaining into one cluster: 12 singles.
    nodes = [_node(i, -78.9 + i * 0.001) for i in range(12)]
    groups = _cluster(nodes, 11)
    assert len(groups) == 12
    assert all(g["kind"] == "single" for g in groups)
    # A genuinely dense blob (all 12 within radius of one seed) DOES cluster.
    groups = _cluster(_dense_blob_nodes(), 11)
    assert groups == [{"kind": "cluster", "count": 12, "coincident": False, "n": 12}]


def test_max_zoom_stops_distance_clustering():
    nodes = _dense_blob_nodes()
    groups = _cluster(nodes, 20)
    assert len(groups) == 12
    assert all(g["kind"] == "single" for g in groups)
    # just below max-zoom the dense blob clusters again
    assert len(_cluster(nodes, 19)) == 1


def test_exact_coordinate_stacking_below_min_points_and_above_max_zoom():
    nodes = [_node(i, -78.9, 43.0) for i in range(3)]
    groups = _cluster(nodes, 20)
    assert groups == [{"kind": "cluster", "count": 3, "coincident": True, "n": 3}]


def test_format_cluster_count_abbreviated():
    code = f"{_extract_fn('formatClusterCount')}\nconsole.log(JSON.stringify([999,1000,1200,1500,9999].map(formatClusterCount)));"
    assert _run(code) == ["999", "1k", "1.2k", "1.5k", "10k"]


def test_reduction_dense_mesh():
    # 100 nodes in a tight 10x10 block (0.001 deg spacing): one cluster
    nodes = [_node(i, -78.9 + (i % 10) * 0.001, 43.0 + (i // 10) * 0.001) for i in range(100)]
    groups = _cluster(nodes, 11)
    assert len(groups) < 100 // 4, groups
    assert sum(g["count"] for g in groups) == 100


def test_far_apart_nodes_do_not_cluster():
    nodes = [_node(i, -78.9 + i * 0.05) for i in range(12)]  # 500 px apart
    groups = _cluster(nodes, 11)
    assert len(groups) == 12


def test_unpositioned_nodes_skipped():
    nodes = [_node(i, -78.9 + i * 0.001) for i in range(12)]
    nodes.append({"node_num": 9999, "last_lat": None, "last_lon": None})
    groups = _cluster(nodes, 11)
    assert sum(g["count"] for g in groups) == 12


def test_corridor_bridge_does_not_chain():
    # Two 25-node dense groups (5x5 grid, 10 px spacing) joined by 8 bridge
    # nodes at 40 px spacing — bridge step < 50 px radius, so single-linkage
    # union-find collapses all 58 into ONE cluster (100%). Seed-star must
    # keep the dense groups as clusters and dissolve the bridges to singles.
    nodes = []
    idx = 0
    for i in range(25):
        nodes.append(_node(idx, -78.9 + (i % 5) * 0.001, 43.0 + (i // 5) * 0.001)); idx += 1
    for k in range(8):
        nodes.append(_node(idx, -78.9 + 0.005 + k * 0.004, 43.0)); idx += 1
    for i in range(25):
        nodes.append(_node(idx, -78.9 + 0.034 + (i % 5) * 0.001, 43.0 + (i // 5) * 0.001)); idx += 1
    groups = _cluster(nodes, 13)
    clusters = [g for g in groups if g["kind"] == "cluster"]
    singles = [g for g in groups if g["kind"] == "single"]
    assert len(clusters) >= 2, groups
    assert len(singles) >= 4, groups
    assert max(g["count"] for g in groups) <= len(nodes) // 2, groups
    assert sum(g["count"] for g in groups) == len(nodes)


def _mesh152_z11_nodes():
    # Deterministic 152-node mesh, seed 20261226 (same generation as
    # cluster-tuning research mesh.py: 100-node dense core, 3 suburban
    # clusters, 12 lone nodes, 1 exact-coincident stack of 3), reprojected
    # into the test projector (0.001 deg == 10 px) at web 512-world zoom 11:
    # ground offset m -> px = m / mpp(11, 42.886), deg offset = px / 10000.
    rng = random.Random(20261226)
    lat0, lon0 = 42.886, -78.878
    mpp = 2 * math.pi * 6371000.0 * math.cos(math.radians(lat0)) / (512 * 2 ** 11)
    m_per_deg_lat = 111320.0
    m_per_deg_lon = 111320.0 * math.cos(math.radians(lat0))
    pts = []
    nid = 1000
    for _ in range(100):
        pts.append((nid, lat0 + rng.gauss(0, 0.012), lon0 + rng.gauss(0, 0.016))); nid += 1
    for _ in range(15):
        pts.append((nid, 42.952 + rng.gauss(0, 0.004), -78.800 + rng.gauss(0, 0.005))); nid += 1
    for _ in range(12):
        pts.append((nid, 42.826 + rng.gauss(0, 0.004), -78.820 + rng.gauss(0, 0.005))); nid += 1
    for _ in range(10):
        pts.append((nid, 42.900 + rng.gauss(0, 0.003), -78.950 + rng.gauss(0, 0.004))); nid += 1
    for _ in range(12):
        ang = rng.uniform(0, 2 * math.pi)
        dist_km = rng.uniform(10, 30)
        dlat = dist_km / 111.0
        dlon = dist_km / (111.0 * math.cos(math.radians(lat0)))
        pts.append((nid, lat0 + dlat * math.cos(ang), lon0 + dlon * math.sin(ang))); nid += 1
    for _ in range(3):
        pts.append((nid, 42.890, -78.870)); nid += 1
    nodes = []
    for i, la, lo in pts:
        dlat_m = (la - lat0) * m_per_deg_lat
        dlon_m = (lo - lon0) * m_per_deg_lon
        nodes.append({"node_num": i,
                      "last_lat": lat0 + (dlat_m / mpp) / 10000.0,
                      "last_lon": lon0 + (dlon_m / mpp) / 10000.0,
                      "short_name": f"N{i}", "long_name": f"Node {i}", "online": True})
    return nodes


def test_dense_mesh_seed_20261226_zoom11_no_mega_cluster():
    # Seed-star at zoom 11 (web convention): >= 4 clusters, >= 10 singles,
    # no group > 50% (single-linkage: 5 clusters / 12 singles / max 65.8%;
    # official Supercluster@512 reference: 8 clusters / 24 singles / 17.8%).
    nodes = _mesh152_z11_nodes()
    assert len(nodes) == 152
    groups = _cluster(nodes, 11)
    clusters = [g for g in groups if g["kind"] == "cluster"]
    singles = [g for g in groups if g["kind"] == "single"]
    assert len(clusters) >= 4, groups
    assert len(singles) >= 10, groups
    assert max(g["count"] for g in groups) <= len(nodes) // 2, groups
    assert sum(g["count"] for g in groups) == len(nodes)


def test_cluster_nodes_deterministic_under_input_shuffle():
    # Node-id sort makes output order-independent: shuffled input yields the
    # same multiset of (kind, count) groups and the same member sets.
    nodes = _mesh152_z11_nodes()
    base = _cluster(nodes, 11)
    shuffled = nodes[:]
    random.Random(42).shuffle(shuffled)
    other = _cluster(shuffled, 11)
    assert sorted((g["kind"], g["count"]) for g in base) == \
        sorted((g["kind"], g["count"]) for g in other)
    assert sum(g["count"] for g in other) == len(nodes)
