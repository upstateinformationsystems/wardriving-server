# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Write-invalidated JSON response cache + gzip negotiation (jsoncache.py).

The heavy JSON endpoints are CPU-bound; these tests pin the two properties that
make sharing them safe: (1) a repeat request is served from cache byte-for-byte,
(2) ANY write invalidates it, so a cached body can never be stale.
"""
import gzip
import json
import time

from conftest import DOT_GRAY


def _seed(app, ts=1_000, lat=11.0, lon=-98.9, actor=0x11):
    """Seed one DOT (the dot-only grid source, Gregory 2026-12-07). The served
    grid is summarized from ward_dots, so a cell appears only when a dot syncs.
    Takes the app (not the coverage engine) so it can reach the DB + invalidate
    the caches exactly like a real /api/dots sync."""
    from wardriving.dots import DotArchive
    DotArchive(app.extensions["wardriving"]["db"]).upsert(
        "c-seed", [{"dot_id": f"d-{ts}", "kind": DOT_GRAY, "ts": ts,
                    "lat": lat, "lon": lon}])
    app.extensions["wardriving"]["coverage"]._invalidate_replay_cache()
    hc = app.config.get("HOT_CACHE")
    if hc is not None:
        hc.invalidate()


def _seed_many(app, n=14):
    """Enough spread-out dots that the JSON body clears the gzip threshold."""
    from wardriving.dots import DotArchive
    rows = []
    for i in range(n):
        lat = 10.80 + i * 0.02
        lon = -98.95 + i * 0.02
        rows.append({"dot_id": f"d-m{i}", "kind": DOT_GRAY, "ts": 1_000 + i,
                     "lat": lat, "lon": lon})
    DotArchive(app.extensions["wardriving"]["db"]).upsert("c-seed", rows)
    app.extensions["wardriving"]["coverage"]._invalidate_replay_cache()
    hc = app.config.get("HOT_CACHE")
    if hc is not None:
        hc.invalidate()


# ── unit: the cache object itself ─────────────────────────────────────
def test_unit_hit_miss_and_generation_invalidation():
    from wardriving.jsoncache import JsonCache
    c = JsonCache(ttl_s=60)
    assert c.get(("k",), 1) is None                          # cold
    c.put(("k",), 1, ("body", "application/json"))
    assert c.get(("k",), 1) == ("body", "application/json")  # hit
    assert c.get(("k",), 2) is None                          # a write bumped gen
    assert c.get(("other",), 1) is None                      # distinct key


def test_unit_ttl_zero_disables_reuse():
    from wardriving.jsoncache import JsonCache
    c = JsonCache(ttl_s=0)
    c.put(("k",), 1, ("body", "application/json"))
    assert c.get(("k",), 1) is None


def test_unit_expiry_by_ttl():
    from wardriving.jsoncache import JsonCache
    c = JsonCache(ttl_s=0.05)
    c.put(("k",), 1, ("body", "application/json"))
    assert c.get(("k",), 1) is not None
    time.sleep(0.08)
    assert c.get(("k",), 1) is None


def test_unit_max_entries_evicts_oldest():
    from wardriving.jsoncache import JsonCache
    c = JsonCache(ttl_s=60, max_entries=2)
    c.put(("a",), 1, ("A", "application/json"))
    time.sleep(0.01)
    c.put(("b",), 1, ("B", "application/json"))
    time.sleep(0.01)
    c.put(("c",), 1, ("C", "application/json"))   # evicts the oldest ("a")
    assert c.get(("a",), 1) is None
    assert c.get(("c",), 1) is not None


# ── HTTP: repeat requests come from cache ─────────────────────────────
def test_repeat_api_grid_is_cache_hit_and_identical(client, app):
    _seed(app)
    r1 = client.get("/api/grid")
    r2 = client.get("/api/grid")
    assert r1.status_code == r2.status_code == 200
    assert r1.headers["X-Cache"] == "MISS"
    assert r2.headers["X-Cache"] == "HIT"
    assert r1.get_data() == r2.get_data()          # byte-identical


def test_repeat_geojson_is_cache_hit_and_identical(client, app):
    _seed(app)
    r1 = client.get("/grid.geojson")
    r2 = client.get("/grid.geojson")
    assert r1.headers["X-Cache"] == "MISS"
    assert r2.headers["X-Cache"] == "HIT"
    assert r1.get_data() == r2.get_data()
    assert r2.content_type == "application/geo+json"


def test_filtered_variants_do_not_collide(client, app):
    """Different query strings are different cache entries."""
    _seed(app)
    a = client.get("/grid.geojson")
    b = client.get("/grid.geojson?fill_opacity=0.9")
    assert a.headers["X-Cache"] == "MISS"
    assert b.headers["X-Cache"] == "MISS"
    fa = json.loads(a.get_data())["features"][0]["properties"]
    fb = json.loads(b.get_data())["features"][0]["properties"]
    assert "fill-opacity" not in fa
    assert fb["fill-opacity"] == 0.9


def test_map_layer_is_cached_and_keeps_no_store(client, app):
    _seed(app)
    r1 = client.get("/map/grid.geojson")
    r2 = client.get("/map/grid.geojson")
    assert r1.headers["X-Cache"] == "MISS"
    assert r2.headers["X-Cache"] == "HIT"
    assert r2.headers["Cache-Control"] == "no-store"


def test_nodes_cached(client, app):
    db = app.extensions["wardriving"]["db"]
    db.upsert_node({"node_num": 0x11, "long_name": "N1", "short_name": "N1",
                    "last_lat": 10.9, "last_lon": -98.9, "last_alt": 10,
                    "last_seen": int(time.time() * 1000)})
    r1 = client.get("/api/nodes")
    r2 = client.get("/api/nodes")
    assert r1.headers["X-Cache"] == "MISS"
    assert r2.headers["X-Cache"] == "HIT"
    assert len(json.loads(r1.get_data())) == 1


# ── invalidation: a write reaches the client, bounded — stale-while-revalidate
def test_write_invalidates_cache_and_serves_fresh(client, app):
    """SWR contract (t_54c99f51, 2026-11-09): a write must NEVER be hidden
    forever, but the next request no longer blocks through a slow rebuild.
    It is served the previous body (STALE) immediately while a background
    rebuild runs; fresh data must land within a bounded window."""
    _seed(app)
    r1 = client.get("/grid.geojson")
    assert r1.headers["X-Cache"] == "MISS"
    assert client.get("/grid.geojson").headers["X-Cache"] == "HIT"
    # one more DOT -> the write generation moves. (DOT-ONLY 2026-12-07: a dot
    # is the grid source, so syncing one paints a new cell; an observation does
    # not.) Sync through the real /api/dots path so the write generation moves
    # exactly as it does in production.
    client.post("/api/dots",
                headers={"X-API-Key": "test-secret-key", "X-Client-Id": "c-seed"},
                json={"dots": [{"dot_id": "d-new", "kind": DOT_GRAY, "ts": 3_000,
                                "lat": 10.7000, "lon": -98.7000}]})
    r3 = client.get("/grid.geojson")
    assert r3.headers["X-Cache"] in ("MISS", "STALE")   # stale-serving allowed now
    # The old body may be replayed once (STALE), but within the poll window
    # (5 s client cadence; default rebuild interval 5 s) a response with the
    # new cell MUST arrive — stale is bounded, never permanent.
    deadline = time.time() + 8.0
    fresh = None
    while time.time() < deadline:
        r = client.get("/grid.geojson")
        if r.get_data() != r1.get_data():
            fresh = r
            break
        time.sleep(0.05)
    assert fresh is not None, "write never reached the client (stale served forever)"
    assert fresh.headers["X-Cache"] in ("HIT", "MISS")  # rebuild landed


# ── errors are never cached ───────────────────────────────────────────
def test_errors_are_not_cached(client, app):
    r1 = client.get("/map/grid.txt")
    assert r1.status_code == 404
    assert "X-Cache" not in r1.headers
    r2 = client.get("/grid.geojson?fill_opacity=abc")
    assert r2.status_code == 400
    assert "X-Cache" not in r2.headers
    assert json.loads(r2.get_data())["error"] == "bad_fill_opacity"


# ── gzip: negotiated only when offered, byte-exact ────────────────────
def test_gzip_only_when_offered_and_round_trips(client, app):
    _seed_many(app)
    plain = client.get("/api/grid")
    assert "Content-Encoding" not in plain.headers
    assert plain.headers.get("Vary") == "Accept-Encoding"

    gz = client.get("/api/grid", headers={"Accept-Encoding": "gzip"})
    assert gz.headers.get("Content-Encoding") == "gzip"
    # the body is identical after decompression, and actually smaller on the wire
    assert gzip.decompress(gz.get_data()) == plain.get_data()
    assert len(gz.get_data()) < len(plain.get_data())


def test_gzip_applies_to_geojson_too(client, app):
    _seed_many(app)
    plain = client.get("/map/grid.geojson")
    gz = client.get("/map/grid.geojson", headers={"Accept-Encoding": "gzip, deflate"})
    assert gz.headers.get("Content-Encoding") == "gzip"
    assert gzip.decompress(gz.get_data()) == plain.get_data()


# ── ops escape hatch: WARD_CACHE_TTL_S=0 disables the cache ───────────
def test_ttl_zero_env_disables_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("WARD_DB", str(tmp_path / "z.db"))
    monkeypatch.setenv("WARD_SECRET", "test-secret-key")
    monkeypatch.setenv("WARD_CACHE_TTL_S", "0")
    from wardriving.app import create_app
    a = create_app()
    try:
        _seed(a)
        c = a.test_client()
        assert c.get("/api/grid").headers["X-Cache"] == "MISS"
        assert c.get("/api/grid").headers["X-Cache"] == "MISS"   # never reused
    finally:
        a.extensions["wardriving"]["db"].close()
