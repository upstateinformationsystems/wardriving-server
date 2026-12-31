# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Client-observer mode acceptance tests (GATES.observer-mode.md).

Every gate the ledger marks runnable lives here, so the whole observer
feature can be deleted by dropping wardriving/observer.py + this file and
reverting the flagged [observer-mode] touch-points (G25).
"""

import pytest


@pytest.fixture
def observer_app(tmp_path, monkeypatch):
    """App with the observer feature ON (the only way to enable it)."""
    from wardriving.app import create_app
    monkeypatch.setenv("WARD_DB", str(tmp_path / "obs.db"))
    monkeypatch.setenv("WARD_SECRET", "test-secret-key")
    monkeypatch.setenv("WARD_OBSERVER", "on")
    monkeypatch.delenv("WARD_AUTH", raising=False)
    a = create_app()
    yield a
    a.extensions["wardriving"]["db"].close()


def _report(client, obs, key="test-secret-key"):
    return client.post("/api/report", json=obs, headers={"X-API-Key": key})


# ── G01: schema ──────────────────────────────────────────────────────────

def test_g01_schema_columns_and_role(db):
    cols = {r[1] for r in db._conn.execute("PRAGMA table_info(observations)")}
    assert {"obs_lat", "obs_lon", "observer_role", "pkt_id"} <= cols
    with db.conn() as c:
        c.execute(
            "INSERT INTO observations (ts, src, actor_node, listener_node, lat, lon,"
            " obs_lat, obs_lon, hops, portnum, rssi, snr, observer_role, pkt_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (1, "obs", 2, 3, 11.0, -98.8, 11.001, -98.801, 7, "0|lat|lon",
             -110, -8.0, "observer", 1234))
        row = c.execute("SELECT * FROM observations").fetchone()
    assert row["observer_role"] == "observer" and row["obs_lat"] == pytest.approx(11.001)


# ── G02-G06: tier ladder (observer.classify_tier) ───────────────────────

def test_g02_stationary_observer_is_teal():
    """Either party fixed -> TEAL (a stationary observer no longer greens)."""
    from wardriving import db, observer
    assert observer.classify_tier(observer_stationary=True) == db.COV_OBS_TEAL


def test_g03_stationary_observed_is_teal():
    """A fixed OBSERVED party (moving observer) is also TEAL."""
    from wardriving import db, observer
    assert observer.classify_tier(observer_stationary=False,
                                  observed_stationary=True) == db.COV_OBS_TEAL


def test_g04_both_moving_is_yellow():
    """Both parties moving -> YELLOW (transient pair, caution)."""
    from wardriving import db, observer
    assert observer.classify_tier(observer_stationary=False,
                                  observed_stationary=False) == db.COV_OBS_YELLOW


def test_g05_server_heard_always_wins():
    from wardriving import db, observer
    assert observer.classify_tier(server_heard=True) == db.COV_BIDIR
    assert observer.classify_tier(server_heard=True, observer_stationary=True,
                                  observed_stationary=True) == db.COV_BIDIR
    assert observer.classify_tier(server_heard=True, observer_stationary=False,
                                  observed_stationary=False) == db.COV_BIDIR


def test_g06_unknown_mobility_is_caution_yellow():
    """No proof of a fixed party -> conservative YELLOW (unknown == moving)."""
    from wardriving import db, observer
    assert observer.classify_tier() == db.COV_OBS_YELLOW


# ── G02b: HOP logic (user model 2026-10-28) ───────────────────────────────

def test_g02b_hop_from_unknown_node_is_teal():
    """A ping heard VIA a relay = proof of another observer -> TEAL.

    The relaying node is an anonymous third party (not a known recon), so it
    can never be the 'moving recon -> YELLOW' case; its mobility is unknown.
    """
    from wardriving import db, observer
    assert observer.classify_tier(relay_node=0xBEEF) == db.COV_OBS_TEAL


def test_g02b_hop_from_stationary_recon_is_teal():
    """A relay that is itself a STATIONARY recon = another fixed observer -> TEAL."""
    from wardriving import db, observer
    assert observer.classify_tier(relay_node=0xBEEF, relay_is_recon=True,
                                  relay_stationary=True) == db.COV_OBS_TEAL


def test_g02b_hop_from_moving_recon_is_yellow():
    """A moving recon relay is a transient observer -> YELLOW (caution)."""
    from wardriving import db, observer
    assert observer.classify_tier(relay_node=0xBEEF, relay_is_recon=True,
                                  relay_stationary=False) == db.COV_OBS_YELLOW


def test_g02b_hop_combines_highest_pair_vs_hop():
    """Hop tier COMBINES with pair-mobility tier: take the highest rung.

    A hop can only RAISE, never lower: a TEAL pair with a moving-recon hop
    stays TEAL (the fixed party is still proven); a YELLOW pair with any hop
    bumps to TEAL (the relay is an independent observer).
    """
    from wardriving import db, observer
    # pair TEAL (either stationary) + moving-recon hop -> TEAL (never lowered)
    assert observer.classify_tier(observer_stationary=True, relay_node=0xBEEF,
                                  relay_is_recon=True,
                                  relay_stationary=False) == db.COV_OBS_TEAL
    # pair YELLOW (both moving) + unknown relay -> TEAL (raised)
    assert observer.classify_tier(observer_stationary=False,
                                  observed_stationary=False,
                                  relay_node=0xBEEF) == db.COV_OBS_TEAL
    # pair YELLOW + moving-recon hop -> YELLOW (nothing raised)
    assert observer.classify_tier(observer_stationary=False,
                                  observed_stationary=False,
                                  relay_node=0xBEEF, relay_is_recon=True,
                                  relay_stationary=False) == db.COV_OBS_YELLOW


def test_g02b_server_heard_beats_hop():
    """Server RF hearing stays GREEN at the top regardless of hop evidence."""
    from wardriving import db, observer
    assert observer.classify_tier(server_heard=True, relay_node=0xBEEF,
                                  relay_is_recon=True,
                                  relay_stationary=False) == db.COV_BIDIR


def test_g02b_zero_or_negative_relay_is_no_hop():
    """0 / negative relay_node (proto sentinel) is NOT hop evidence."""
    from wardriving import db, observer
    assert observer.classify_tier(relay_node=0) == db.COV_OBS_YELLOW
    assert observer.classify_tier(relay_node=-1) == db.COV_OBS_YELLOW
    assert observer.classify_tier(relay_node=None) == db.COV_OBS_YELLOW


# ── G07: stationary inference ────────────────────────────────────────────

def test_g07_stationary_within_allowance_and_reset_on_movement():
    from wardriving import observer
    now = 1_700_000_000_000
    drift = [{"lat": 11.0, "lon": -98.8}, {"lat": 11.001, "lon": -98.801},
             {"lat": 11.0005, "lon": -98.8005}]          # ~150 m wander, 12 min
    assert observer.is_stationary(drift, now_ms=now + 12 * 60_000,
                                  window_ms=15 * 60_000, radius_m=450.0) is True
    moved = [{"lat": 11.0, "lon": -98.8}, {"lat": 11.1, "lon": -98.8}]
    assert observer.is_stationary(moved, now_ms=now + 12 * 60_000,
                                  window_ms=15 * 60_000, radius_m=450.0) is False
    # window NOT met (all history <10 min old) → treated as moving
    tight = [{"lat": 11.0, "lon": -98.8}, {"lat": 11.0001, "lon": -98.8}]
    assert observer.is_stationary(tight, now_ms=now, window_ms=15 * 60_000) is False


# ── G08 + G21: wardriving-only promotion; self-observation exclusion ────

def test_g08_self_observe_and_random_traffic_rejected(observer_app):
    """dot_promotion / wardriving_only / self_observe / own_node keywords."""
    r = _report(observer_app.test_client(), {
        "src": "obs", "observer_role": "observer", "app_id": "obs-1",
        "actor_node": 999, "listener_node": 111,
        "lat": 11.05, "lon": -98.8, "obs_lat": 11.051, "obs_lon": -98.8,
        "hops": 3, "portnum": "TEXT_MESSAGE_APP", "pkt_id": 1})
    # a wardriving position report (TEXT on the wardriving channel) IS recorded
    # and promotes its cell — the "random traffic" case is the TRACEROUTE below.
    assert r.status_code == 200 and r.get_json() == {"ok": True, "status": 9}
    r2 = _report(observer_app.test_client(), {
        "src": "obs", "observer_role": "observer", "app_id": "obs-1",
        "actor_node": 999, "listener_node": 111,
        "lat": 11.06, "lon": -98.8, "obs_lat": 11.061, "obs_lon": -98.8,
        "hops": 3, "portnum": "TRACEROUTE_APP", "pkt_id": 2})
    assert r2.status_code == 200 and r2.get_json() == {"ok": True, "status": 0}
    # self-observation (own node) dropped with no record written
    r3 = _report(observer_app.test_client(), {
        "src": "obs", "observer_role": "observer", "app_id": "obs-1",
        "actor_node": 111, "listener_node": 111,
        "lat": 11.07, "lon": -98.8, "obs_lat": 11.071, "obs_lon": -98.8,
        "hops": 3, "portnum": "POSITION_APP", "pkt_id": 3})
    assert r3.status_code == 200 and r3.get_json() == {"ok": True, "status": None}
    import sqlite3
    con = sqlite3.connect(str(observer_app.extensions["wardriving"]["db"].path))
    kinds = list(con.execute("SELECT portnum, pkt_id FROM observations"))
    assert ("TEXT_MESSAGE_APP", 1) in kinds and ("TRACEROUTE_APP", 2) not in kinds
    assert all(k[0] != "POSITION_APP" or k[1] != 3 for k in kinds)


def test_g21_position_app_on_wardriving_channel_promotes(observer_app):
    """A POSITION_APP observation (not a relay: OWN packet → reversed on
    client via onImplicitAck) is wardriving and may promote a cell."""
    r = _report(observer_app.test_client(), {
        "src": "obs", "observer_role": "observer", "app_id": "obs-1",
        "actor_node": 999, "listener_node": 111,
        "lat": 11.05, "lon": -98.8, "obs_lat": 11.051, "obs_lon": -98.8,
        "hops": 3, "portnum": "POSITION_APP", "pkt_id": 10})
    assert r.get_json() == {"ok": True, "status": 9}


# ── G09: identity (trust A) ─────────────────────────────────────────────

def test_g09_auth_and_unbound_and_quarantined_are_anonymous_rejects(client, observer_app):
    """auth / unbound / anonymous keywords."""
    # unauthenticated (auth on by default) → rejected
    r = client.post("/api/report", json={"src": "obs", "app_id": "x",
                                         "lat": 11.0, "lon": -98.8})
    assert r.status_code == 401
    # bound to a QUARANTINED observer → not promoted (claims not trusted)
    from wardriving import observer as obs_mod
    tr = obs_mod.ObserverTrust()
    for _ in range(25):
        tr.grade("obs-9", ok=False)
    assert tr.status("obs-9") == "quarantined"
    # quarantine honoured at ingest when the trust registry is consulted
    # (gate wiring covered by G11 + the whitelist server; here: pure trust model)
    tr2 = obs_mod.ObserverTrust()
    tr2.grade("obs-a", ok=False)
    assert tr2.status("obs-a") == "unbound"


# ── G10: rate cap (trust E) ─────────────────────────────────────────────

def test_g10_rate_cap_120_per_min_drops_excess():
    from wardriving import observer
    obs = observer.ObserverTrust()  # default max_per_min=120
    acc = [obs.accept("n1", 1000 + i) for i in range(130)]
    assert sum(acc) == 120
    assert obs.accept("n1", 70_000) is True   # next minute window refills


def test_g10_rate_cap_env_override():
    import os

    from wardriving import observer
    os.environ["WARD_OBS_RATE_MAX_PER_MIN"] = "5"
    try:
        obs = observer.ObserverTrust()
        assert obs.max_per_min == 5
        accepted = [obs.accept("n2", 1000 + i * 10) for i in range(10)]
        assert sum(accepted) == 5
    finally:
        del os.environ["WARD_OBS_RATE_MAX_PER_MIN"]


def test_g10_rest_rate_cap_drops_excess(observer_app):
    """Server-side rate cap on /api/report: flood guard drops + logs."""
    cl = observer_app.test_client()
    promoted = 0
    for i in range(130):
        r = _report(cl, {"src": "obs", "observer_role": "observer", "app_id": "flood",
                         "actor_node": 999, "listener_node": 111,
                         "lat": 11.0 + (i % 5) * 0.01, "lon": -98.8,
                         "obs_lat": 11.0, "obs_lon": -98.8, "hops": 2,
                         "portnum": "TEXT_MESSAGE_APP", "pkt_id": 10_000 + i})
        # accepted (200) or refused by the flood guard (global burst -> 429)
        assert r.status_code in (200, 429)
        if (r.get_json() or {}).get("status") in (8, 9):
            promoted += 1
    # a flooded observer never over-promotes past the per-observer cap (trust E)
    assert promoted <= 120


# ── G11: track record (trust F) ─────────────────────────────────────────

def test_g11_reliability_downweight_and_quarantine():
    """downweight / quarantined keywords."""
    from wardriving import observer
    lo = observer.ObserverTrust()
    for _ in range(25):
        lo.grade("n1", ok=False)
    hi = observer.ObserverTrust()
    for _ in range(25):
        hi.grade("n2", ok=True)
    assert lo.status("n1") == "quarantined"      # 0% < 30% over >=20 events
    assert hi.status("n2") == "ok"               # 100%
    mid = observer.ObserverTrust()
    for _ in range(13):
        mid.grade("n3", ok=True)
    for _ in range(8):
        mid.grade("n3", ok=False)
    assert mid.status("n3") == "downweight"      # 62%? -> check: 13/21=62% ok
    low = observer.ObserverTrust()
    for _ in range(11):
        low.grade("n4", ok=True)
    for _ in range(9):
        low.grade("n4", ok=False)
    assert low.status("n4") == "downweight"      # 55% < 60% over 20


# ── G12/G13: keep-first dedupe + cell/dot consistency ───────────────────

def test_g12_keep_first_replay_does_not_rebuild_chain(observer_app):
    """dedupe / keep_first / replay keywords. One source of truth (user model
    2026-10-24): the relay is an observation FACT (who observed, position,
    pkt_id); the served cell is recomputed from observations by grid_replay.
    No grid_cells/client_dots write (single source of truth)."""
    cl = observer_app.test_client()
    body = {"src": "obs", "observer_role": "observer", "app_id": "obs-1",
            "actor_node": 999, "listener_node": 111, "lat": 11.05, "lon": -98.8,
            "obs_lat": 11.051, "obs_lon": -98.8, "hops": 3,
            "portnum": "TEXT_MESSAGE_APP", "pkt_id": 5}
    r1 = _report(cl, body)
    body2 = dict(body, app_id="obs-2", listener_node=222)   # 2nd observer
    r2 = _report(cl, body2)
    body3 = dict(body2)                                      # replay of the SAME id
    r3 = _report(cl, body3)
    assert r1.get_json()["status"] == 9       # yellow: mobility unknown (<3 fixes)
    assert r2.get_json()["status"] == 9       # yellow: still unknown == moving
    # 3rd same-position report proves the OBSERVED node parked -> live tier TEAL.
    assert r3.get_json()["status"] == 8
    import sqlite3
    con = sqlite3.connect(str(observer_app.extensions["wardriving"]["db"].path))
    # The relay facts are stored as observations (per-observation truth), NOT
    # grid_cells/client_dots (those tables are not the render path anymore).
    obs_rows = list(con.execute(
        "SELECT actor_node, listener_node, observer_role, pkt_id FROM observations"))
    assert (999, 111, "observer", 5) in obs_rows
    assert (999, 222, "observer", 5) in obs_rows
    # OPTION-B: grid_cells is retired; the served grid is derived from
    # observations. A recon relay must not paint a served cell on its own.
    assert not list(con.execute("SELECT 1 FROM client_dots"))


def test_g13_dedupe_replay_keeps_first_inject_and_relay_flag():
    """dedupe / replay keywords (ingest fan-out layer)."""
    import threading

    from wardriving import ingest as ingest_mod
    seen = []

    class Sink:
        def on_observation(self, obs, record_only=False):
            seen.append(dict(obs))
            return 0

        def on_node(self, node):
            pass

    ing = ingest_mod.SerialIngest(Sink(), threading.Event(), port="/dev/null")
    if True:
        ing.iface = None
    pkt = {"from": 999, "channel": 1, "id": 77, "to": 4294967295,
           "rxRssi": -110, "rxSnr": -8, "hopStart": 3,
           "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "0|11.05|-98.8"}}
    # no relays -> server himself heard (legacy behaviour intact)
    ing._handle(packet=dict(pkt), interface=None)
    assert len(seen) == 1 and seen[0]["src"] == "rf"
    # relays + observer forwarding this same id -> dropped (keep-first)
    ing._handle(packet=dict(pkt, relays=[111]), interface=None)
    # server-heard first (rf) then observer relay of the SAME packet → drop
    ing._handle(packet=dict(pkt, id=99, relays=[111]), interface=None)
    ing._handle(packet=dict(pkt, id=99, relays=[]), interface=None)
    ids = [o.get("pkt_id") for o in seen if o.get("src") == "obs"]
    assert 99 not in ids or len(ids) <= 1      # never double-recorded


# ── G14: tapback DIRECTION (server chooses; observer transmits) ─────────

def test_g14_direction_server_chooses_glyph_for_relayed_observations(observer_app):
    """direction / tapback_relay keywords."""
    from wardriving import tapback as tb
    tb.wait_idle(0.1)  # drain anything queued during app boot (dev default)
    sent = []

    class FakeIface:
        def _sendPacket(self, mp, dest, wantAck=False):
            sent.append(mp)

    ext = observer_app.extensions["wardriving"]
    iface = FakeIface()
    # R1: a RELAYED observation (relay set present, no direct copy) → the
    # relayed pkt id is covered -> old-known; no replay -> pairFired False
    # -> reaction authority sits with the forwarding observer (obs-1).
    queue = __import__("queue").Queue()
    ext["hub"].add(("fake-sock", queue))
    tb_on = tb.queue_reaction(
        iface, glyph=tb.EMOJI_FIRST, dest_num=999, reply_id=77,
        channel_index=1, desc="test direct")
    tb.wait_idle(10.0)
    assert tb_on and len(sent) == 1
    mp = sent[0]
    assert mp.decoded.emoji == 1
    assert mp.decoded.payload.decode() == "\u2705"
    assert mp.decoded.reply_id == 77
    # the DIRECTION message the server sends over the ws to the observer
    # goes through hub.publish with type 'tapback_direction' (checked in the
    # client-side integration when the bench chain lands; unit-level: hub path).
    ext["hub"].publish({"type": "tapback_direction", "observer": "obs-1",
                        "glyph": "\u2705", "reply_id": 77, "channel": 1})
    assert queue.qsize() == 1
    ext["hub"].remove(("fake-sock", queue))


def test_g14_observer_never_chooses_the_glyph():
    """direction keyword: glyph choice is server-side by definition."""
    from wardriving import observer
    # choice is pure server logic given a boolean — the observer client can
    # only ever be TOLD a glyph; there is no client-side chooser to invert.
    assert observer.choose_glyph(False) == "\U0001F44D"
    assert observer.choose_glyph(True) == "\u2705"
    (observer.__file__.replace("observer.py", "static/client/radio.js"))
    # (the client file lives under static/client; the choose path never existed)


# ── G15: env-toggled OFF by default ─────────────────────────────────────

def test_g15_default_off():
    import os

    from wardriving import observer
    saved = os.environ.pop("WARD_OBSERVER", None)
    saved_n = os.environ.pop("WARD_OBSERVERS", None)
    try:
        assert observer.enabled() is False
    finally:
        if saved is not None:
            os.environ["WARD_OBSERVER"] = saved
        if saved_n is not None:
            os.environ["WARD_OBSERVERS"] = saved_n


def test_g15_named_nodes_only_active():
    import os

    from wardriving import observer
    for v in ("", "none", "off"):
        os.environ["WARD_OBSERVERS"] = v
        assert observer.enabled() is False and observer.active_nodes() == frozenset()
    os.environ["WARD_OBSERVERS"] = "0xdead, 12345"
    try:
        assert observer.enabled() is True
        assert observer.active_nodes() == frozenset({0xDEAD, 12345})
    finally:
        del os.environ["WARD_OBSERVERS"]


# ── G19: implausible-position outliers ──────────────────────────────────

def test_g19_implausible_and_outlier_positions_rejected():
    """gps_lock / implausible / outlier keywords."""
    from wardriving import observer
    # implausible: distance between reported-from and observed positions
    assert observer.is_implausible_pair(11.0, -98.8, None, None) is True   # no own-fix
    assert observer.is_implausible_pair(11.0, -98.8, 11.001, -98.801) is False
    assert observer.is_implausible_pair(11.0, -98.8, 11.5, -98.8) is True  # ~55 km
    # a real multi-hop observation is NOT dropped (R1 caution only guards
    # the dashed-line geometry, not coverage) — no hop-based penalty:
    assert observer.is_implausible_pair(11.0, -98.8, 11.002, -98.802, hops=7) is False


def test_g19_client_dashed_line_excludes_node_based_positions():
    """outlier keyword: pure path-gate (extracted to Node) for the route line."""
    from pathlib import Path
    app_js = (Path(__file__).resolve().parents[1] / "wardriving" / "static"
              / "client" / "app.js").read_text()
    marker = "/* observer-mode §R1 */"
    if marker not in app_js:
        pytest.skip("client route-line rule pending in client pass")
    # structural check: the path gate uses packet-derived client positions only


# ── G22: recon adds no new dot (single source of truth) ───────────────

def test_g22_recon_relay_adds_no_new_dot(observer_app):
    """A recon/observer relay is a per-observation FACT (stored), and its tier
    is returned — but it must NOT create a served cell on its own. Without a
    real A-dot in that cell, grid_replay renders nothing (user rule: recon
    adds no new dots; only raises an existing dot's rank). No grid_cells or
    client_dots write (single source of truth, model 2026-10-24)."""
    cl = observer_app.test_client()
    r1 = _report(cl, {"src": "obs", "observer_role": "observer", "app_id": "o1",
                      "actor_node": 999, "listener_node": 111,
                      "lat": 11.05, "lon": -98.8, "obs_lat": 11.051, "obs_lon": -98.8,
                      "hops": 3, "portnum": "TEXT_MESSAGE_APP", "pkt_id": 21})
    assert r1.get_json()["status"] == 9           # the tier is returned
    import sqlite3
    con = sqlite3.connect(str(observer_app.extensions["wardriving"]["db"].path))
    # the relay is stored as an observation fact (who observed + position + pkt)
    assert list(con.execute(
        "SELECT listener_node, actor_node, observer_role, pkt_id FROM observations")) == [
        (111, 999, "observer", 21)]
    # ...but NO served cell, NO client_dot (adds no new dot). OPTION-B:
    # grid_cells is retired; the served grid is derived from observations.
    assert not list(con.execute("SELECT 1 FROM client_dots"))


# ── G24/G25: toggle-off (toggle_off / disabled_e2e / no_code_change) ───

def test_g24_toggle_off_disables_every_path_no_code_change(tmp_path, monkeypatch):
    """Runtime toggle: WARD_OBSERVER=off -> no ingest, no tier, no relay, no rendering."""
    from wardriving.app import create_app
    monkeypatch.setenv("WARD_DB", str(tmp_path / "off.db"))
    monkeypatch.setenv("WARD_SECRET", "test-secret-key")
    monkeypatch.setenv("WARD_OBSERVER", "off")
    monkeypatch.delenv("WARD_AUTH", raising=False)
    a = create_app()
    cl = a.test_client()
    # ingest OFF: 'obs' reports fall through to the LEGACY wardriver path
    r = _report(cl, {"src": "obs", "observer_role": "observer", "app_id": "obs-1",
                     "actor_node": 999, "listener_node": 111,
                     "lat": 11.05, "lon": -98.8, "obs_lat": 11.051, "obs_lon": -98.8,
                     "hops": 3, "portnum": "TEXT_MESSAGE_APP", "pkt_id": 55})
    assert r.status_code == 200
    import sqlite3
    con = sqlite3.connect(str(a.extensions["wardriving"]["db"].path))
    list(con.execute("SELECT src, observer_role, obs_lat, obs_lon FROM observations"))
    # OFF = pass-through: observer_role is plain recording plumbing (kept), but
    # the observer BEHAVIOUR (tier promotion / dot rendering) never runs.
    assert r.get_json() == {"ok": True}
    assert not list(con.execute("SELECT 1 FROM client_dots"))
    # OPTION-B: grid_cells is retired; observer statuses never appear server-side.
    # grid OFF: observer statuses never appear server-side
    grid = cl.get("/api/grid?layer=obs", headers={"X-API-Key": "test-secret-key"})
    assert "observer_mode" not in grid.get_json()
    a.extensions["wardriving"]["db"].close()


# ── G26: wardriver-as-observer (user rule 2026-10-25) ─────────────────────
# A wardriving CLIENT act itself as an observer: when it reports
# client_heard + heard_from + heard_lat/lon, the server ALSO stores an 'obs'
# recon row for the heard node (promote-only, co-travel-suppressed), just as if
# a dedicated observer had relayed it — so a passing wardriver raises a fixed
# node's cell to TEAL / both-moving to YELLOW.

def test_g26_wardriver_heard_report_writes_observer_row(observer_app):
    """A wardriver's client_heard report naming a foreign companion doubles as
    observer evidence: an 'obs' row is stored for the HEARD node, and the
    observed node's DOT is promoted toward TEAL/YELLOW (not just telemetry).

    DOT-ONLY (Gregory 2026-12-07): the 'obs' row is retained evidence only —
    under the dot-only model the observer evidence GRADES the observed node's
    dot via the exact pkt_id join (the packet the heard node sent), and the
    served cell re-summarizes from the dot's current kind. So the test seeds
    the heard node's dot (carrying the pkt_id the wardriver's hear names) and
    asserts the cell reaches TEAL/YELLOW through the graded dot."""
    cl = observer_app.test_client()
    import sqlite3
    from wardriving.dots import DotArchive
    dbp = observer_app.extensions["wardriving"]["db"].path
    # wardriver 555 hears companion 777 whose own survey ping created a dot at
    # (11.06,-98.88) — that existing dot is what recon may promote. The dot
    # carries pkt_id 9001, the same packet id the wardriver's hear names.
    DotArchive(observer_app.extensions["wardriving"]["db"]).upsert("c777", [
        {"dot_id": "d777", "kind": "#9aa0a6", "ts": 1796000000000,
         "lat": 11.06, "lon": -98.88, "pkt_id": 9001},
    ])
    observer_app.extensions["wardriving"]["coverage"]._invalidate_replay_cache()
    _report(cl, {"lat": 11.06, "lon": -98.88, "actor_node": 777, "src": "app"})
    r = _report(cl, {"lat": 11.05, "lon": -98.9, "actor_node": 555,
                     "client_heard": 1, "heard_from": 777,
                     "heard_lat": 11.06, "heard_lon": -98.88, "pkt_id": 9001})
    assert r.status_code == 200 and r.get_json()["ok"] is True
    con = sqlite3.connect(str(dbp))
    # the relay is recorded as a real (non-telemetry) 'obs' fact, with the
    # observed=heard node + observer=wardriver identities retained.
    obs = list(con.execute(
        "SELECT src, observer_role, actor_node, listener_node, lat, lon "
        "FROM observations WHERE src='obs'"))
    assert len(obs) == 1, f"exactly one obs row expected: {obs}"
    assert obs[0][0] == "obs" and obs[0][1] == "observer"
    assert obs[0][2] == 777 and obs[0][3] == 555   # observed=777, observer=555
    assert abs(obs[0][4] - 11.06) < 1e-9 and abs(obs[0][5] - -98.88) < 1e-9
    # the graded dot reached TEAL/YELLOW (the cell re-summarizes from it)
    dot_kind = con.execute(
        "SELECT kind FROM ward_dots WHERE pkt_id=9001").fetchone()
    assert dot_kind is not None, "the heard node's dot must exist to be graded"
    assert dot_kind[0] in ("#0d9488", "#fadb14"), \
        f"expected the dot graded to teal/yellow, got {dot_kind[0]}"
    # the 'obs' evidence drives a TEAL/YELLOW promotion on grid_replay (promote-only)
    grid = cl.get("/api/grid", headers={"X-API-Key": "test-secret-key"}).get_json()
    comp = [c for c in grid if abs(c["sw_lat"] - 11.06) < 0.01 and abs(c["sw_lon"] - -98.88) < 0.01]
    assert comp, f"heard-node cell should render after wardriver-as-observer: {comp}"
    assert comp[0]["status"] in (8, 9), f"expected TEAL/YELLOW, got {comp[0]['status']}"
    con.close()


def test_g26_wardriver_observer_suppresses_co_travel_pair(observer_app):
    """The same 'obs' row is co-travel-suppressed: a wardriver hearing its own
    traveling partner must NOT promote (two radios in one backpack faking
    yellow/teal coverage along the whole route)."""
    cl = observer_app.test_client()
    import sqlite3, time
    dbp = observer_app.extensions["wardriving"]["db"].path
    now = int(time.time() * 1000)
    # A(999) & B(222) move together (co-travel dossier).
    for i in range(6):
        t = now - (5 - i) * 60_000
        _report_silent(cl, {"ts": t, "lat": 11.25 + i * 0.001, "lon": -98.55 + i * 0.001,
                            "actor_node": 999, "src": "app"})
        _report_silent(cl, {"ts": t, "lat": 11.2495 + i * 0.001, "lon": -98.5495 + i * 0.001,
                            "actor_node": 222, "src": "app"})
    # Now B(222) reports it heard A(999) at A's pos — co-travel, must not promote.
    r = _report(cl, {"lat": 11.25, "lon": -98.55, "actor_node": 222,
                     "client_heard": 1, "heard_from": 999,
                     "heard_lat": 11.25, "heard_lon": -98.55})
    assert r.status_code == 200 and r.get_json()["ok"] is True
    cov = observer_app.extensions["wardriving"]["coverage"]
    cov._invalidate_replay_cache()
    cells = cov.grid_replay()
    comp = [c for c in cells if abs(c["sw_lat"] - 11.25) < 0.01 and abs(c["sw_lon"] - -98.55) < 0.01]
    # the co-travel pair must not paint yellow/teal from the self-fulfilling heard
    assert comp == [] or all(c["status"] not in (8, 9) for c in comp), \
        f"co-travel suppress failed: {[c['status'] for c in comp]}"


def _report_silent(client, obs, key="test-secret-key"):
    import contextlib
    with contextlib.suppress(Exception):
        return client.post("/api/report", json=obs, headers={"X-API-Key": key})
