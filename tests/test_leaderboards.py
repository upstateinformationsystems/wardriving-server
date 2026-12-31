# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Metric leaderboards: explored / confirmed / recon. Pins math + layout + API."""
from wardriving.community import compute_metric_boards


def _node(db, num, short):
    with db.conn() as c:
        c.execute("INSERT INTO nodes (node_num, short_name, long_name) VALUES (?,?,?)",
                  (num, short, short + " long"))


def _obs(db, src, actor=None, listener=None, role=None, lat=None, lon=None, ts=1):
    with db.conn() as c:
        c.execute(
            "INSERT INTO observations (ts, src, actor_node, listener_node, "
            "observer_role, lat, lon) VALUES (?,?,?,?,?,?,?)",
            (ts, src, actor, listener, role, lat, lon))


# distinct cells (>= ~1.1 km apart) so cells never collide
PTS = [(10.00, -98.00), (10.02, -98.00), (10.04, -98.00),
       (10.06, -98.00), (10.08, -98.00), (10.10, -98.00)]


def _seed_board(db):
    # A=1001 "Abc6": 3 explored cells, confirmed(rf) on 2 of them, recon fwd 10
    for n, s in ((1001, "Abc6"), (1002, "Bcjt"), (1003, "Jdjy"), (1004, "Jsbe")):
        _node(db, n, s)
    for i in range(3):
        _obs(db, "app", actor=1001, lat=PTS[i][0], lon=PTS[i][1], ts=10 + i)
    _obs(db, "rf", actor=1001, listener=2000000001, role="server",
         lat=PTS[0][0], lon=PTS[0][1], ts=11)
    _obs(db, "rf", actor=1001, listener=2000000001, role="server",
         lat=PTS[1][0], lon=PTS[1][1], ts=12)
    # B=1002: 2 explored, 1 confirmed via recon-heard (observer_role recon)
    for i in range(2):
        _obs(db, "app", actor=1002, lat=PTS[i][0], lon=PTS[i][1], ts=20 + i)
    _obs(db, "obs", actor=1002, listener=9999, role="recon",
         lat=PTS[0][0], lon=PTS[0][1], ts=21)
    # C=1003: 1 explored (no confirm). D=1004: 1 explored but only from position
    # with a null role + src app (not confirmed) — ties broken by node_num asc.
    _obs(db, "app", actor=1003, lat=PTS[0][0], lon=PTS[0][1], ts=30)
    _obs(db, "app", actor=1004, lat=PTS[0][0], lon=PTS[0][1], ts=31)
    # recon forwarded: node 5555 observes 10 foreign hearings, node 9999 one.
    _node(db, 5555, "R5555")
    _node(db, 9999, "R9999")
    for i in range(10):
        _obs(db, "obs", actor=8888, listener=5555, role="recon",
             lat=PTS[i % 6][0], lon=PTS[i % 6][1], ts=100 + i)


def _val(db, board, node):
    """A node's true value on a board even if it falls outside the shown slice."""
    j = compute_metric_boards(db, me=node, boards=[board])
    return j["boards"][board]["you"]["value"]


def test_metric_math(db):
    _seed_board(db)
    b = compute_metric_boards(db)["boards"]
    # explored distinct cells: A=3, B=2, C=1, D=1 (C before D via node_num asc)
    assert _val(db, "explored", 1001) == 3
    assert _val(db, "explored", 1002) == 2
    assert _val(db, "explored", 1003) == 1
    assert _val(db, "explored", 1004) == 1
    assert _val(db, "confirmed", 1001) == 2      # two rf hearings, 2 distinct cells
    assert _val(db, "confirmed", 1002) == 1      # recon-heard once (observer confirm)
    assert _val(db, "confirmed", 1003) == 0      # app-only never confirmed
    assert _val(db, "confirmed", 1004) == 0
    assert _val(db, "recon", 5555) == 10         # forwarded 10 recon observations
    assert _val(db, "recon", 1001) == 0
    # ranks strictly descending by value across the displayed slice
    for key in ("explored", "confirmed", "recon"):
        vals = [r["value"] for r in b[key]["rows"]]
        assert vals == sorted(vals, reverse=True), key
    # a recon-heard foreign node (8888) legitimately shows up on explored
    assert _val(db, "explored", 8888) >= 1


def test_layout_rule(db):
    # 7 nodes with distinct explored counts so we can place "you" precisely.
    for i in range(7):
        _node(db, 2000 + i, "N%d" % i)
        for j in range(7 - i):        # node 2000 has most, ... 2006 has 1
            _obs(db, "app", actor=2000 + i, lat=10.0 + j * 0.02, lon=-98.0, ts=i)
    # you = rank 3 (in top 5) -> show 5 rows including a flagged you
    b = compute_metric_boards(db, me=2002)["boards"]["explored"]
    assert b["you"]["rank"] == 3 and b["you"]["present"] is True
    assert len(b["rows"]) == 5 and b["rows"][2]["you"] is True
    # you = rank 7 (outside top 5) -> 4 rows + a you row carrying the real rank
    b = compute_metric_boards(db, me=2006)["boards"]["explored"]
    assert b["you"]["rank"] == 7
    assert len(b["rows"]) == 5 and b["rows"][4]["you"] is True and b["rows"][4]["rank"] == 7
    assert all(r["rank"] <= 4 for r in b["rows"][:4])
    # no identity -> plain top 5, nobody flagged
    b = compute_metric_boards(db)["boards"]["explored"]
    assert len(b["rows"]) == 5 and all(r["you"] is False for r in b["rows"])


def test_endpoint(client, app):
    db = app.extensions["wardriving"]["db"]
    _seed_board(db)
    r = client.get("/api/leaderboards?me=1001")
    assert r.status_code == 200
    j = r.get_json()
    assert j["ok"] is True
    assert set(j["boards"]) == {"explored", "confirmed", "recon"}
    assert j["boards"]["explored"]["you"]["node"] == 1001
    # subset + bad me handled gracefully
    assert set(client.get("/api/leaderboards?boards=recon").get_json()["boards"]) == {"recon"}
    assert client.get("/api/leaderboards?me=notanumber").status_code == 200


def _all(board):
    """Every ranked node, not just the displayed slice, for value assertions."""
    # rows may only show top-4/5; recompute the full board via a helper board call
    from wardriving.community import _ranked, _node_labels  # internal, test-only
    return board["rows"]
