# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""On-air anonymous session token (kanban t_861750f8, Gregory 2026-12-24).

Privacy: the v0/v1 survey text body gains an OPTIONAL 4th
field — ``0|lat|lon|<tok>`` — carrying a session-generated anonymous token so
the server can correlate one client session's pings WITHOUT treating the
on-air node identity as the correlation key. The token is inert to anything
that does not understand it: 3-field bodies parse byte-identically, garbage
4th fields still reject the whole body, and the v2 ``2|<guid>`` contract is
a separate interface the extension never touches.

Coverage map (GATES.anon-token.md):
  G1  3-field bodies (``0|`` / ``1|``) parse exactly as before, token None
  G2  4-field bodies capture the token (coords + rf fields unchanged)
  G3  garbage 4th field rejects the whole body (anchored match)
  G4  v2 ``2|<guid>`` contract untouched; no token leaks into the v2 path
  G5  migration adds ``observations.anon_token`` idempotently (nullable)
  G6  token persists on the stored observation (coverage INSERT)
  G7  REST /api/report accepts + stores; rejects bad tokens; absent = NULL
  G8  ack/tapback path keys on pkt_id, never on the body
  G9  client mints a fresh token per session; send path carries it
  G10 client heard-text parser tolerates both shapes
"""
import base64
import json
import shutil
import subprocess
import textwrap
import threading
from pathlib import Path

import pytest

from tests.test_ingest import CollectSink

ROOT = Path(__file__).resolve().parents[1]
RADIO_JS = ROOT / "wardriving" / "static" / "client" / "radio.js"
APP_JS = ROOT / "wardriving" / "static" / "client" / "app.js"

TOK = "".join(map(chr, [97, 49, 66, 50, 99, 51]))


@pytest.fixture(autouse=True)
def _fast_tx(monkeypatch):
    """Outbound tapback sends are queued; tests must not wait the real gaps."""
    monkeypatch.setenv("WARD_TX_GAP_MS", "0")
    monkeypatch.setenv("WARD_RESPONSE_DELAY_MS", "0")


@pytest.fixture
def serial_ingest():
    """SerialIngest against a CollectSink + fake interface (test_ingest pattern)."""
    from wardriving.ingest import SerialIngest
    sink = CollectSink()

    class FakeIface:
        class MyInfo:
            my_node_num = 0x0001
        myInfo = MyInfo()

        def __init__(self):
            self.sent = []

        def _sendPacket(self, mp, dest, wantAck=False):
            self.sent.append((int(dest), int(mp.channel), bytes(mp.decoded.payload)))

    ing = SerialIngest(sink, threading.Event(), "/dev/ttyUSB0")
    ing.iface = FakeIface()
    return ing, sink


@pytest.fixture
def node_bin():
    nb = shutil.which("node")
    if not nb:
        pytest.skip("node not available; skipping client JS tests")
    return nb


def _parse_json_out(stdout):
    """Extract the JSON object from node stdout. clientLog `[client]` lines
    are stripped, but a log line can RACE onto the same line as the JSON
    (console output vs process.stdout.write), so parse with raw_decode from
    the first `{` instead of json.loads on the whole blob."""
    out = "\n".join(l for l in stdout.splitlines() if not l.startswith("[client]"))
    i = out.find("{")
    if i < 0:
        raise AssertionError(f"no JSON object in node output: {out[-400:]!r}")
    return json.JSONDecoder().raw_decode(out, i)[0]


def _run_radio(node_bin, expr):
    """Evaluate `expr` in node with radio.js imported by CONTENT (base64 data
    URL — the test_radio.py pattern, so a space in the repo path can't break
    the ESM specifier). `expr` is an async IIFE body and is always awaited
    (a bare Promise would stringify to `{}`)."""
    b64 = base64.b64encode(RADIO_JS.read_text(encoding="utf-8").encode()).decode()
    src = textwrap.dedent(f"""
        const mod = await import('data:text/javascript;base64,{b64}');
        const radio = mod;
        const value = await (async () => {{ {expr} }})();
        process.stdout.write(JSON.stringify(value));
    """)
    p = subprocess.run([node_bin, "--input-type=module", "-e", src],
                       capture_output=True, text=True, timeout=90)
    if p.returncode != 0:
        raise AssertionError(f"node failed: {p.stderr[-800:]}")
    return _parse_json_out(p.stdout)


def _run_script(node_bin, script):
    p = subprocess.run([node_bin, "--input-type=module", "-e", script],
                       capture_output=True, text=True, timeout=90)
    if p.returncode != 0:
        raise AssertionError(f"node failed: {p.stderr[-800:]}")
    return _parse_json_out(p.stdout)


def _text_packet(text, frm=700000001, ch=1):
    return {"from": frm, "channel": ch,
            "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": text},
            "rxRssi": -51.0, "rxSnr": 6.5, "hopStart": 1}


# ── G1/G2/G3: server RF parse of the v0/v1 coordinate contract ────────────

def test_g1_three_field_body_parses_exactly_as_before(serial_ingest):
    ing, sink = serial_ingest
    ing._handle(_text_packet("0|10.9651384|-98.7781893"))
    ing._handle(_text_packet("1|10.9700000|-98.7800000", frm=700000002))
    assert len(sink.obs) == 2
    o = sink.obs[0]
    assert abs(o["lat"] - 10.9651384) < 1e-6 and abs(o["lon"] + 98.7781893) < 1e-6
    assert o["src"] == "rf" and o["actor_node"] == 700000001
    assert o["portnum"] == "TEXT_MESSAGE_APP" and o["channel"] == 1
    assert o.get("anon_token") is None, "3-field body must carry no token"
    assert o["contract_v"] == "0"
    o2 = sink.obs[1]
    assert abs(o2["lat"] - 10.97) < 1e-6 and o2.get("anon_token") is None


def test_g2_four_field_body_captures_token(serial_ingest):
    ing, sink = serial_ingest
    ing._handle(_text_packet(f"0|10.9651384|-98.7781893|{TOK}"))
    assert len(sink.obs) == 1
    o = sink.obs[0]
    # coords + rf fields byte-identical to the 3-field parse
    assert abs(o["lat"] - 10.9651384) < 1e-6 and abs(o["lon"] + 98.7781893) < 1e-6
    assert o["src"] == "rf" and o["actor_node"] == 700000001
    assert o["portnum"] == "TEXT_MESSAGE_APP" and o["channel"] == 1
    assert o["anon_token"] == TOK
    # v1 prefix carries the token too, with the wire charset
    ing._handle(_text_packet("1|10.9700000|-98.7800000|zz9-__YY", frm=700000002))
    assert sink.obs[1]["anon_token"] == "zz9-__YY"
    # the 32-char cap is inclusive
    tok32 = "A" * 16 + "b" * 16
    ing._handle(_text_packet(f"0|10.9800000|-98.7900000|{tok32}", frm=700000003))
    assert sink.obs[2]["anon_token"] == tok32


def test_g3_garbage_fourth_field_rejects_whole_body(serial_ingest):
    ing, sink = serial_ingest
    for bad in (
        "0|10.96|-98.77|has space",        # charset violation
        "0|10.96|-98.77|" + "x" * 33,      # over the 32-char cap
        "0|10.96|-98.77|",                 # empty 4th field
        "0|10.96|-98.77|tok|extra",        # 5 fields
        "0|10.96|-98.77|tok trail",        # space inside
        "0|10.96|-98.77|tök",              # non-ASCII
    ):
        sink.obs.clear()
        ing._handle(_text_packet(bad))
        assert sink.obs == [], f"garbage body must be rejected wholesale: {bad!r}"


# ── G4: v2 guid contract untouched ─────────────────────────────────────────

def test_g4_v2_guid_contract_untouched(tmp_path):
    from tests.test_ingest_guid_v2 import GUID, _guid_ingest, _v2_packet
    ing, sink = _guid_ingest(tmp_path)
    assert ing.guid_registry.register("cid1", GUID, 10.1234567, -98.7654321)
    ing._handle(_v2_packet(GUID))
    assert len(sink.obs) == 1
    o = sink.obs[0]
    assert o["contract_v"] == "2" and o["survey_guid"] == GUID
    assert o.get("anon_token") is None, "the v2 path never carries a v0 token"
    # `2|<guid>|tok` is neither a v0 match (leading '2') nor a valid guid body
    # -> dropped, never misparsed as v0-with-token.
    sink.obs.clear()
    ing._handle({"from": 700000003, "channel": 1,
                 "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": f"2|{GUID}|{TOK}"}})
    assert sink.obs == []


# ── G5: migration ──────────────────────────────────────────────────────────

def test_g5_anon_token_migration_idempotent(tmp_path):
    from wardriving.db import DB
    p = str(tmp_path / "mig.db")
    db1 = DB(p)
    with db1.conn() as c:
        cols = [r[1] for r in c.execute("PRAGMA table_info(observations)")]
    assert cols.count("anon_token") == 1
    db1.close()
    # Re-open the same file: _migrate() must skip the ALTER (idempotent),
    # not fail and not duplicate the column.
    db2 = DB(p)
    with db2.conn() as c:
        cols2 = [r[1] for r in c.execute("PRAGMA table_info(observations)")]
    assert cols2.count("anon_token") == 1
    db2.close()


# ── G6: storage ────────────────────────────────────────────────────────────

def test_g6_token_persists_on_the_observation(coverage):
    coverage.add_observation({"src": "rf", "lat": 10.96, "lon": -98.77,
                              "actor_node": 700000001, "pkt_id": 0x77,
                              "anon_token": TOK})
    coverage.add_observation({"src": "rf", "lat": 10.97, "lon": -98.78,
                              "actor_node": 700000001, "pkt_id": 0x78})
    with coverage.db.conn() as c:
        rows = {r["pkt_id"]: r["anon_token"]
                for r in c.execute("SELECT pkt_id, anon_token FROM observations")}
    assert rows.get(0x77) == TOK
    assert rows.get(0x78) is None, "absent token = NULL (zero read impact)"


# ── G7: REST /api/report ───────────────────────────────────────────────────

def _register(client):
    r = client.post("/api/clients", headers={"X-API-Key": "test-secret-key"},
                    json={"name": "anon-token-test"})
    assert r.status_code == 200, r.get_json()
    return r.get_json()["secret"]


def test_g7_report_accepts_and_stores_token(app):
    c = app.test_client()
    secret = _register(c)
    db = app.extensions["wardriving"]["db"]

    r = c.post("/api/report", headers={"X-API-Key": secret},
               json={"lat": 43.05, "lon": -78.90, "actor_node": 0x22,
                     "anon_token": TOK})
    assert r.status_code == 200, r.get_json()
    with db.conn() as cn:
        row = cn.execute("SELECT anon_token FROM observations "
                         "ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None and row["anon_token"] == TOK

    # absent token -> 200 + NULL (today's behavior unchanged)
    r = c.post("/api/report", headers={"X-API-Key": secret},
               json={"lat": 43.06, "lon": -78.91, "actor_node": 0x22})
    assert r.status_code == 200, r.get_json()
    with db.conn() as cn:
        row = cn.execute("SELECT anon_token FROM observations "
                         "ORDER BY id DESC LIMIT 1").fetchone()
    assert row is not None and row["anon_token"] is None


def test_g7_report_rejects_bad_tokens(app):
    c = app.test_client()
    secret = _register(c)
    for bad in ("x" * 33, "has space", "tab\ttok", 12345, ["a1B2c3"]):
        r = c.post("/api/report", headers={"X-API-Key": secret},
                   json={"lat": 43.07, "lon": -78.92, "actor_node": 0x22,
                         "anon_token": bad})
        assert r.status_code == 400, (bad, r.status_code, r.get_json())
        assert "bad_anon_token" in r.get_data(as_text=True), bad


# ── G8: ack/tapback keys on pkt_id, never on the body ─────────────────────

def test_g8_tapback_reply_targets_pkt_id_on_tokenized_body():
    from tests.test_tapback import FakeIface, FakeSink, _ing, _pos_packet, _settle
    iface, sink = FakeIface(), FakeSink()
    ing = _ing(sink, iface)
    pkt_id = 0x3333
    ing._handle(_pos_packet(pkt_id=pkt_id,
                            latlon=f"0|10.96|-98.77|{TOK}", channel=1))
    _settle()
    reactions = [mp for mp, _dest in iface.sent
                 if getattr(mp.decoded, "emoji", 0) == 1]
    assert reactions, "tapback must still fire on a tokenized 4-field body"
    assert all(mp.decoded.reply_id == pkt_id for mp in reactions), (
        "the ack/reaction path keys on pkt_id — a tokenized body must not "
        f"change which packet the reaction references: {reactions}")
    assert sink.obs and sink.obs[0].get("anon_token") == TOK


# ── G9: client session minting + send path (node) ─────────────────────────

def test_g9_mint_shape_and_formatting(node_bin):
    out = _run_radio(node_bin, """
      const t = radio.mintAnonToken();
      return {
        shape: /^[0-9a-f]{6}$/.test(t),
        unique: t !== radio.mintAnonToken(),
        three: radio.formatPositionText(10.96, -98.77),
        four: radio.formatPositionText(10.96, -98.77, "a1B2c3"),
        sanitize: radio.formatPositionText(1, 2, "a b!c"),
        truncate: radio.formatPositionText(1, 2, "x".repeat(40)),
        emptyTok: radio.formatPositionText(1, 2, "!!!"),
        nullTok: radio.formatPositionText(1, 2, null),
      };
    """)
    assert out["shape"] is True
    assert out["unique"] is True
    assert out["three"] == "0|10.9600000|-98.7700000"       # byte-identical v0
    assert out["four"] == "0|10.9600000|-98.7700000|a1B2c3"
    assert out["sanitize"] == "0|1.0000000|2.0000000|abc"   # wire-safe only
    assert out["truncate"] == "0|1.0000000|2.0000000|" + "x" * 32
    assert out["emptyTok"] == "0|1.0000000|2.0000000"       # degrades to v0
    assert out["nullTok"] == "0|1.0000000|2.0000000"


def test_g9_encoded_frame_carries_token(node_bin):
    out = _run_radio(node_bin, """
      const withTok = new TextDecoder("latin1")
        .decode(radio.encodeSendTextPacket(10.96, -98.77, 0x1234, 2, "a1B2c3"));
      const noTok = new TextDecoder("latin1")
        .decode(radio.encodeSendTextPacket(10.96, -98.77, 0x1234, 2));
      return {
        hasTok: withTok.includes("0|10.9600000|-98.7700000|a1B2c3"),
        has3: noTok.includes("0|10.9600000|-98.7700000"),
        noLeak: !noTok.includes("a1B2c3"),
      };
    """)
    assert out == {"hasTok": True, "has3": True, "noLeak": True}


def test_g9_session_lifecycle_and_send_path(node_bin):
    """connect() mints a fresh per-session token; the survey ping carries it;
    disconnect() clears it; the next connect() mints a NEW one. Drives the
    real createRadioClient() over a fake Web Serial port (the read loop ends
    immediately; the send path is captured by stubbing sendRaw)."""
    out = _run_radio(node_bin, """
      const fakePort = {
        open: async () => {},
        close: async () => {},
        writable: { getWriter: () => ({
          write: async () => {}, releaseLock: () => {},
        }) },
        readable: { getReader: () => ({
          read: async () => ({ done: true, value: undefined }),
          releaseLock: () => {}, cancel: async () => {},
        }) },
      };
      Object.defineProperty(globalThis, "navigator", {
        value: { serial: { requestPort: async () => fakePort }, userAgent: "" },
        configurable: true, writable: true,
      });
      const c = radio.createRadioClient();
      const before = c.anonToken;
      await c.connect("serial");
      const tok1 = c.anonToken;
      const captured = [];
      c.sendRaw = async (b) => { captured.push(Array.from(b)); };
      let sendErr = null, id = null;
      try { id = await c.sendPositionTextWithAck(10.96, -98.77, 2); }
      catch (e) { sendErr = String((e && e.name) || e); }
      const body = captured.length
        ? new TextDecoder("latin1").decode(new Uint8Array(captured[0])) : "";
      await c.disconnect();
      const cleared = c.anonToken;
      await c.connect("serial");
      const tok2 = c.anonToken;
      return { before, tok1, tok2, cleared, sendErr,
               shape: /^[0-9a-f]{6}$/.test(tok1 || "") && /^[0-9a-f]{6}$/.test(tok2 || ""),
               fresh: tok1 !== tok2,
               bodyHasTok: !!tok1 && body.includes("0|10.9600000|-98.7700000|" + tok1) };
    """)
    assert out["sendErr"] is None, f"send blocked: {out}"
    assert out["before"] is None
    assert out["shape"] is True
    assert out["fresh"] is True, f"token must be re-minted per session: {out}"
    assert out["cleared"] is None
    assert out["bodyHasTok"] is True, f"sent body must carry the session token: {out}"


# ── G10: client heard-text parser tolerates both shapes ───────────────────

def test_g10_heard_text_regex_tolerates_token(node_bin):
    """The app.js heard-text regex (extracted verbatim from the live source,
    exactly like the recon-parity harness does) must accept 3-field bodies
    unchanged and capture the optional 4th field; garbage stays rejected."""
    line = next(l.strip() for l in APP_JS.read_text(encoding="utf-8").splitlines()
                if l.strip().startswith("const WARD_POS_RE"))
    script = f"""
{line}
const out = {{
  three: (() => {{ const m = WARD_POS_RE.exec("0|10.96|-98.77");
    return m ? [m[1], m[2], m[3], m[4] ?? null] : null; }})(),
  four: (() => {{ const m = WARD_POS_RE.exec("0|10.96|-98.77|a1B2c3");
    return m ? [m[1], m[2], m[3], m[4]] : null; }})(),
  v1tok: (() => {{ const m = WARD_POS_RE.exec("1|10.96|-98.77|a-b_C9");
    return m ? m[4] : null; }})(),
  garbage: WARD_POS_RE.exec("0|10.96|-98.77|has space") === null,
  toolong: WARD_POS_RE.exec("0|10.96|-98.77|" + "x".repeat(33)) === null,
  empty4: WARD_POS_RE.exec("0|10.96|-98.77|") === null,
  five: WARD_POS_RE.exec("0|10.96|-98.77|tok|extra") === null,
  v2untouched: WARD_POS_RE.exec("2|ab12cd34ef56ab12cd34ef56ab12cd34") === null,
}};
process.stdout.write(JSON.stringify(out));
"""
    out = _run_script(node_bin, script)
    assert out["three"] == ["0", "10.96", "-98.77", None]
    assert out["four"] == ["0", "10.96", "-98.77", "a1B2c3"]
    assert out["v1tok"] == "a-b_C9"
    for k in ("garbage", "toolong", "empty4", "five", "v2untouched"):
        assert out[k] is True, k


# ── G11: synthetic on-air decode stand-in (kanban requirement 8a) ─────────

def test_g11_synthetic_decoded_packet_to_stored_row(tmp_path):
    """The full ingest path with a synthetic DECODED TEXT_MESSAGE packet
    carrying the 4-field body, through to a STORED ROW with anon_token —
    the on-air stand-in for live radio decode (the FIELD gate, see the
    ABANDON line in GATES.anon-token.md)."""
    from wardriving.coverage import CoverageEngine
    from wardriving.db import COV_RX, DB
    from wardriving.ingest import SerialIngest
    db = DB(str(tmp_path / "ingest.db"))
    cov = CoverageEngine(db)

    class DbSink:
        def on_observation(self, obs, record_only=False):
            cov.add_observation(obs)
            return COV_RX
        def on_server_ack(self, obs):
            pass
        def on_node(self, node):
            pass
        def cell_has_proven(self, lat, lon):
            return False

    class FakeIface:
        class MyInfo:
            my_node_num = 0x0001
        myInfo = MyInfo()
        channels = []
        localNode = None
        def _generatePacketId(self):
            return 7
        def _sendPacket(self, mp, dest, wantAck=False, **kw):
            pass

    ing = SerialIngest(DbSink(), threading.Event(), "/dev/ttyUSB0")
    ing.iface = FakeIface()
    ing._handle({"from": 700000009, "channel": 1, "id": 0x4242,
                 "decoded": {"portnum": "TEXT_MESSAGE_APP",
                             "text": f"0|10.9651384|-98.7781893|{TOK}"},
                 "rxRssi": -51.0, "rxSnr": 6.5, "hopStart": 1})
    with db.conn() as c:
        row = c.execute("SELECT anon_token, lat, lon, pkt_id FROM observations "
                        "ORDER BY id DESC LIMIT 1").fetchone()
    db.close()
    assert row is not None, "synthetic tokenized packet must reach a stored row"
    assert row["anon_token"] == TOK
    assert abs(row["lat"] - 10.9651384) < 1e-6
    assert abs(row["lon"] + 98.7781893) < 1e-6
    assert row["pkt_id"] == 0x4242, "the ack join key (pkt_id) rides along"