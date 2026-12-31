# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Smart-ping DECISION CORE — real assertions, no radio.

The simulated matrix in ``test_smart_ping_sim.py`` proves every requirement has a
scenario and every scenario maps to a requirement (meta-tests, green).  This file
drives the *shipped* decision functions (extracted verbatim from ``app.js``) and
the telemetry decoder (from ``radio.js``) through those scenarios, replacing the
"skip until implemented" placeholders with executable coverage:

  R1 refresh non-green / aging-green   R2 skip full-green
  R3 discovery floor in all-unknown    R4/R5 chUtil gate (pause/resume/fail-open)
  interval floor + legacy fixed mode
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

CLIENT = Path(__file__).resolve().parents[1] / "wardriving" / "static" / "client"
APP_JS = CLIENT / "app.js"
RADIO_JS = CLIENT / "radio.js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")


def _extract(path, marker):
    src = path.read_text(encoding="utf-8")
    start = src.index(marker)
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


def _fn(name):
    return _extract(APP_JS, f"function {name}")


def _dot_consts():
    """The DOT_* colour + status constants — skipDotStyle references them."""
    src = APP_JS.read_text(encoding="utf-8")
    out = [ln for ln in src.splitlines() if re.match(r'^const DOT_[A-Z_]+ += "#', ln)]
    m = re.search(r"const DOT_PENDING[\s\S]*?;", src)
    if m:
        out.append(m.group(0))
    return "\n".join(out)


def _harness():
    """Everything the assertions need, using the real shipped functions."""
    return "\n".join([
        _dot_consts(),                                # DOT_* colours + statuses
        _extract(RADIO_JS, "class ProtoReader"),      # decoder dependency
        _extract(RADIO_JS, "function decodeTelemetry"),
        _fn("smartGateNext"),
        _fn("smartGateBlocks"),
        _fn("cellNeedsRefresh"),
        _fn("cellsNeedRefresh"),
        _fn("smartPingDecision"),
        _fn("classifySkip"),       # skip classification (2026-11-29 three-way fix)
        _fn("_smartPingRaw"),
        _fn("cellRank"),
        _fn("backoffDelayMs"),
        _fn("latLonToCell"),
        _fn("cellProvenTs"),
        _fn("smartCellsFromGrid"),
        _fn("smartCellsContext"),
        _fn("skipDotStyle"),
        _fn("nextSmartCfg"),
    ])


JS = _harness() + r"""
// ── minimal protobuf encoder for a Telemetry{deviceMetrics} payload ──
function varint(n){const b=[];while(n>127){b.push((n&127)|128);n=Math.floor(n/128);}b.push(n);return b;}
function tag(f,w){return varint((f<<3)|w);}
function f32(x){const b=new Uint8Array(4);new DataView(b.buffer).setFloat32(0,x,true);return Array.from(b);}
function ld(f,a){return tag(f,2).concat(varint(a.length),a);}
const dm=[].concat(tag(1,0),varint(88),tag(2,5),f32(4.02),tag(3,5),f32(42.5),tag(4,5),f32(7.25),tag(5,5),f32(1));
const payload=new Uint8Array([].concat(tag(1,5),f32(0),ld(2,dm)));

const cfg={intervalFloorMs:20000,discoveryFloorMs:60000,agingWindowMs:1800000,
           pauseThresholdPct:25,resumeThresholdPct:18,staleAfterMs:300000};
const NOW=1700000000000;
const R={};
const CELL_RANK={0:0,3:1,2:1,6:1,7:1,5:2,1:3};
let smartBackoff={step:0,ax:null,ay:null,lastRank:null,lastPollRank:null};
// wait defaults to the discovery floor (= one ladder step) unless a call passes one.
function d(sinceMs,current,gate,now,backoffMs){return smartPingDecision(
  {smartEnabled:true,nowMs:now||NOW,lastPingAtMs:(now||NOW)-sinceMs,gateBlocks:!!gate,
   current:current,cfg:cfg,backoffMs:(backoffMs==null?60000:backoffMs)});}

// R1: the cell we are IN is known non-green -> follows the ladder: wait, then ping
R.R1_nongreen=d(25000,{green:false});        // < ladder wait -> skip (refresh)
R.R1_nongreen_due=d(60000,{green:false});    // >= ladder wait -> ping (refresh)
// GREEN that has aged is re-proven; fresh green is skipped
R.R1_aging=d(25000,{green:true,greenTs:NOW-1800001});
// R1: a fresh green cell does NOT need a refresh
R.fresh_green=cellNeedsRefresh({green:true,greenTs:NOW},cfg,NOW);
// R2 skip green even far past the discovery floor
R.R2_fullgreen=d(120000,{green:true,greenTs:NOW-1000});
// R3 unknown cell (no grid row): before the discovery floor -> hold
R.R3_unknown_hold=d(25000,null);
// R3 unknown cell: at/after the discovery floor -> ping
R.R3_unknown_ping=d(60000,null);
// floor: too soon -> hold
R.floor=d(5000,{green:false});
// gate: utilization blocks a refreshable cell
R.gate_blocks=d(25000,{green:false},true);
// legacy fixed mode (feature flag off)
R.fixed_due=smartPingDecision({smartEnabled:false,nowMs:NOW,lastPingAtMs:NOW-20000,cfg:cfg});
R.fixed_soon=smartPingDecision({smartEnabled:false,nowMs:NOW,lastPingAtMs:NOW-9999,cfg:cfg});

// gate hysteresis: one transition, no flap
let g={paused:false,lastPct:null,lastTs:null};const seq=[10,25,24,26,17.9];
R.hysteresis=seq.map(v=>{g=smartGateNext(g,v,cfg,NOW);return g.paused;});
// fail-open: never seen / stale
R.blocks_never=smartGateBlocks({paused:true,lastTs:null},cfg,NOW);
R.blocks_stale=smartGateBlocks({paused:true,lastTs:NOW-400000},cfg,NOW);
R.blocks_fresh=smartGateBlocks({paused:true,lastTs:NOW},cfg,NOW);
// NaN reading leaves the gate state untouched
const g0={paused:false,lastPct:null,lastTs:null};
R.nan_state=smartGateNext(g0,NaN,cfg,NOW);

// telemetry decode
const t=decodeTelemetry(payload);
R.tel=t;

// ── O5: client cell math + real grid context ─────────────────────────
const LAT=43.0, LON=-78.8, SZ=300;
R.cell_xy=latLonToCell(LAT,LON,SZ);
function idxFor(cells){const m=new Map();for(const c of cells)m.set(c.x+","+c.y,c);return m;}
const [bx,by]=latLonToCell(LAT,LON,SZ);
const full=[];for(let dx=-1;dx<=1;dx++)for(let dy=-1;dy<=1;dy++)full.push({x:bx+dx,y:by+dy,green:true,proven_ts:NOW});
// all-green fresh 3x3 -> current cell green -> covered (skip)
R.o5_allgreen=smartCellsFromGrid(LAT,LON,SZ,idxFor(full));
R.o5_allgreen_dec=smartPingDecision({smartEnabled:true,nowMs:NOW,lastPingAtMs:NOW-120000,gateBlocks:false,current:R.o5_allgreen.current,cfg:cfg});
// a NON-GREEN NEIGHBOUR must NOT force a ping: current is green -> covered
const mixed=full.map(c=>({x:c.x,y:c.y,green:c.green,proven_ts:c.proven_ts}));mixed[0].green=false;
R.o5_mixed=smartCellsFromGrid(LAT,LON,SZ,idxFor(mixed));
R.o5_mixed_dec=smartPingDecision({smartEnabled:true,nowMs:NOW,lastPingAtMs:NOW-25000,gateBlocks:false,current:R.o5_mixed.current,cfg:cfg});
// AGING green current cell -> ping (old green re-proves; new green skips)
const aging=full.map(c=>({x:c.x,y:c.y,green:true,proven_ts:NOW-1800001}));
R.o5_aging=smartCellsFromGrid(LAT,LON,SZ,idxFor(aging));
R.o5_aging_dec=smartPingDecision({smartEnabled:true,nowMs:NOW,lastPingAtMs:NOW-25000,gateBlocks:false,current:R.o5_aging.current,cfg:cfg});
// current cell NON-green although every neighbour is green -> refresh (ping)
const curBad=full.map(c=>({x:c.x,y:c.y,green:true,proven_ts:NOW}));curBad[4].green=false;
R.cur_nongreen=d(25000,smartCellsFromGrid(LAT,LON,SZ,idxFor(curBad)).current);
R.cur_nongreen_due=d(60000,smartCellsFromGrid(LAT,LON,SZ,idxFor(curBad)).current);
// current cell GREEN with a non-green neighbour -> covered (no ping)
R.cur_green=d(25000,smartCellsFromGrid(LAT,LON,SZ,idxFor(mixed)).current);
// empty grid -> unknown (no current cell)
R.o5_empty=smartCellsFromGrid(LAT,LON,SZ,idxFor([]));
// a far cell is outside the 3x3 scope -> unknown
R.o5_far=smartCellsFromGrid(LAT,LON,SZ,idxFor([{x:bx+5,y:by+5,green:false,proven_ts:0}]));
// toggle: pure copy-with-enabled keeps other fields
R.tg_on=nextSmartCfg({enabled:false,intervalFloorMs:20000},true);
R.tg_off=nextSmartCfg({enabled:true,intervalFloorMs:20000},false);
R.tg_nomutate=(function(){const c={enabled:false};nextSmartCfg(c,true);return c.enabled;})();

// ── no-grid-data fallback + context gridHasData ──────────────────────
R.nodata_hold=smartPingDecision({smartEnabled:true,nowMs:NOW,lastPingAtMs:NOW-5000,gateBlocks:false,cells:[],hasCells:false,gridHasData:false,cfg:cfg});
R.nodata_ping=smartPingDecision({smartEnabled:true,nowMs:NOW,lastPingAtMs:NOW-60000,gateBlocks:false,cells:[],hasCells:false,gridHasData:false,cfg:cfg});
R.nodata_gate=smartPingDecision({smartEnabled:true,nowMs:NOW,lastPingAtMs:NOW-20000,gateBlocks:true,cells:[],hasCells:false,gridHasData:false,cfg:cfg});
R.data_blank_hold=smartPingDecision({smartEnabled:true,nowMs:NOW,lastPingAtMs:NOW-25000,gateBlocks:false,cells:[],hasCells:false,gridHasData:true,cfg:cfg});
let _smartCellProvider=null,_clientLat=null,_clientLon=null,_gridIndex=null,_gridCellSize=null;
R.ctx_nodata=smartCellsContext();
_clientLat=43.0;_clientLon=-78.8;_gridCellSize=300;
const _gi=new Map();const _gc=latLonToCell(43.0,-78.8,300);_gi.set(_gc[0]+","+_gc[1],{green:true,proven_ts:NOW});
_gridIndex=_gi;
R.ctx_data=smartCellsContext();

// ── cellProvenTs fallback (the "green always looks ancient" bug) ─────
R.prov_present=cellProvenTs({last_proven_ts:5,last_ts:9});
R.prov_fallback=cellProvenTs({last_ts:9});
R.prov_null=cellProvenTs({last_proven_ts:null,last_ts:9});
R.prov_none=cellProvenTs({});
R.prov_undefined=cellProvenTs(undefined);

// ── skip-dot style (the coloured dot painted on a smart skip) ────────
R.sd_covered=skipDotStyle("covered");
R.sd_util=skipDotStyle("utilization");
R.sd_floor=skipDotStyle(classifySkip("floor",true));
R.sd_unknown=skipDotStyle(classifySkip("unknown",true));
R.sd_nodata=skipDotStyle(classifySkip("fixed-nodata",true));
R.sd_off=skipDotStyle(classifySkip("covered",false));

// ── session-start: a fresh load/connect re-proves the cell ONCE at the ramp base ──
const _ss=(since,gate,sessionStart)=>smartPingDecision({smartEnabled:true,nowMs:NOW,
  lastPingAtMs:NOW-since,gateBlocks:!!gate,current:{green:true,greenTs:NOW},
  cfg:cfg,backoffMs:20000,sessionStart:!!sessionStart});
R.ss_on=_ss(25000,false,true);      // green+FRESH but sessionStart -> ping at the ramp base
R.ss_off=_ss(25000,false,false);    // no sessionStart -> covered (unchanged)
R.ss_gated=_ss(25000,true,true);    // chUtil gate still wins -> utilization
R.ss_floor=_ss(5000,false,true);    // before the interval floor -> hold

console.log(JSON.stringify(R));
"""


@pytest.fixture(scope="module")
def results():
    out = subprocess.run([NODE, "-e", JS], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_decode_telemetry_fields(results):
    t = results["tel"]
    assert t["batteryLevel"] == 88
    assert abs(t["channelUtilization"] - 42.5) < 1e-3
    assert abs(t["airUtilTx"] - 7.25) < 1e-3
    assert abs(t["voltage"] - 4.02) < 1e-3


def test_r1_refresh_nongreen_and_aging_green(results):
    # rule: ping where the cell we are IN is not green, or green but old
    # non-green now FOLLOWS THE LADDER: wait, then ping
    assert results["R1_nongreen"] == {"ping": False, "reason": "refresh", "skip": "pending"}
    assert results["R1_nongreen_due"] == {"ping": True, "reason": "refresh", "skip": "none"}
    # old green is re-proven (so it can turn into new green and then skip)
    assert results["R1_aging"] == {"ping": True, "reason": "refresh", "skip": "none"}
    assert results["fresh_green"] is False


def test_r2_skip_full_green(results):
    assert results["R2_fullgreen"] == {"ping": False, "reason": "covered", "skip": "covered"}


def test_session_start_pings_once_at_the_ramp_base(results):
    # A fresh page load / fresh device connection re-proves the cell we are in with
    # ONE poll at the ramp base, even when it is green+fresh (user 2026-10-06). The
    # chUtil gate and the interval floor still apply.
    assert results["ss_on"] == {"ping": True, "reason": "session-start", "skip": "none"}
    assert results["ss_off"] == {"ping": False, "reason": "covered", "skip": "covered"}
    assert results["ss_gated"] == {"ping": False, "reason": "utilization", "skip": "utilization"}
    assert results["ss_floor"] == {"ping": False, "reason": "floor", "skip": "pending"}


def test_r3_discovery_floor_in_unknown_area(results):
    assert results["R3_unknown_hold"] == {"ping": False, "reason": "unknown", "skip": "pending"}
    assert results["R3_unknown_ping"] == {"ping": True, "reason": "discovery", "skip": "none"}


def test_interval_floor_holds(results):
    assert results["floor"] == {"ping": False, "reason": "floor", "skip": "pending"}


def test_gate_blocks_refresh(results):
    assert results["gate_blocks"] == {"ping": False, "reason": "utilization", "skip": "utilization"}


def test_legacy_fixed_mode(results):
    assert results["fixed_due"] == {"ping": True, "reason": "fixed", "skip": "none"}
    assert results["fixed_soon"] == {"ping": False, "reason": "fixed", "skip": "none"}


def test_gate_hysteresis_and_fail_open(results):
    assert results["hysteresis"] == [False, True, True, True, False]   # no flap
    assert results["blocks_never"] is False                           # fail open
    assert results["blocks_stale"] is False                           # stale -> fail open
    assert results["blocks_fresh"] is True


def test_nan_reading_is_ignored(results):
    assert results["nan_state"] == {"paused": False, "lastPct": None, "lastTs": None}


# ── O5: client grid context ───────────────────────────────────────────
def test_o5_client_cell_math_matches_server(results):
    """The client's latLonToCell must agree with coverage.latlon_to_cell, or the
    client would read the wrong cell's state (keys drift)."""
    from wardriving import coverage
    assert results["cell_xy"] == list(coverage.latlon_to_cell(43.0, -78.8, 300))


def test_o5_all_green_skips(results):
    assert results["o5_allgreen"]["hasCells"] is True
    assert len(results["o5_allgreen"]["cells"]) == 9          # 3x3 neighbours
    assert results["o5_allgreen_dec"] == {"ping": False, "reason": "covered", "skip": "covered"}


def test_o5_neighbour_state_does_not_force_a_ping(results):
    # a non-green NEIGHBOUR must not force a ping when the cell we are in is green+fresh
    assert results["o5_mixed"]["hasCells"] is True
    assert results["o5_mixed_dec"] == {"ping": False, "reason": "covered", "skip": "covered"}
    # an AGING green current cell -> ping (re-prove it; once fresh it will skip)
    assert results["o5_aging_dec"] == {"ping": True, "reason": "refresh", "skip": "none"}


def test_o5_current_cell_governs(results):
    # current cell non-green -> follows the ladder (wait, then ping)
    assert results["cur_nongreen"] == {"ping": False, "reason": "refresh", "skip": "pending"}
    assert results["cur_nongreen_due"] == {"ping": True, "reason": "refresh", "skip": "none"}
    # current cell green with a non-green neighbour -> skip
    assert results["cur_green"] == {"ping": False, "reason": "covered", "skip": "covered"}


def test_o5_empty_and_far_are_unknown(results):
    assert results["o5_empty"]["hasCells"] is False
    assert results["o5_empty"]["cells"] == []
    assert results["o5_empty"]["current"] is None
    assert results["o5_far"]["hasCells"] is False                # outside 3x3 scope
    assert results["o5_far"]["current"] is None


def test_toggle_copy_with_enabled(results):
    assert results["tg_on"]["enabled"] is True
    assert results["tg_on"]["intervalFloorMs"] == 20000        # other fields kept
    assert results["tg_off"]["enabled"] is False
    assert results["tg_nomutate"] is False                     # pure: source untouched


# ── UI presence (static check, no DOM) ────────────────────────────────
def test_smart_toggle_present_and_wired():
    html = (CLIENT / "index.html").read_text(encoding="utf-8")
    assert 'id="smartToggle"' in html
    assert 'id="slblFixed"' in html and 'id="slblSmart"' in html
    js = APP_JS.read_text(encoding="utf-8")
    assert "function setSmartEnabled(" in js
    assert 'smartToggleEl.addEventListener("click"' in js
    assert "updateSmartToggleUI();" in js


# ── no-grid-data fallback ─────────────────────────────────────────────
def test_nodata_falls_back_to_fixed_interval(results):
    assert results["nodata_hold"] == {"ping": False, "reason": "fixed-nodata", "skip": "pending"}
    assert results["nodata_ping"] == {"ping": True, "reason": "fixed-nodata", "skip": "none"}


def test_nodata_is_still_gated(results):
    # the chUtil gate is checked BEFORE the no-data fallback
    assert results["nodata_gate"] == {"ping": False, "reason": "utilization", "skip": "utilization"}


def test_grid_present_but_blank_uses_discovery(results):
    # grid loaded elsewhere -> a blank area still uses the discovery floor
    assert results["data_blank_hold"] == {"ping": False, "reason": "unknown", "skip": "pending"}


def test_context_grid_has_data_flag(results):
    assert results["ctx_nodata"]["gridHasData"] is False
    assert results["ctx_nodata"]["hasCells"] is False
    assert results["ctx_data"]["gridHasData"] is True
    assert results["ctx_data"]["hasCells"] is True


def test_skip_dot_style(results):
    """Classification-driven paint (2026-11-29 three-way fix): black=covered,
    white=utilization; pending waits (floor/unknown/no-data) and smart-OFF
    classify to NO dot — the old pink catch-all is what the field report hit."""
    assert results["sd_covered"] == {"status": "skipped", "color": "#000000", "stroke": "#ffffff"}
    assert results["sd_util"] == {"status": "congested", "color": "#ffffff", "stroke": "#333333"}
    for k in ("sd_floor", "sd_unknown", "sd_nodata"):
        assert results[k] is None               # pending -> no dot
    assert results["sd_off"] is None                # not under Smart -> no dot


def test_skip_dot_present_and_wired():
    js = APP_JS.read_text(encoding="utf-8")
    assert "const DOT_BLACK" in js and "const DOT_WHITE" in js and "const DOT_PINK" in js
    assert "DOT_SKIPPED" in js and "DOT_CONGESTED" in js and "DOT_SKIP_OTHER" in js
    assert "function addSkipDot(" in js and "addSkipDot(_st);" in js   # wired into smartTick
    assert "stroke: style.stroke" in js                               # per-dot outline
    assert '["coalesce", ["get", "stroke"], "#ffffff"]' in js         # data-driven stroke colour
    html = (CLIENT / "index.html").read_text(encoding="utf-8")
    assert "skipped: cell already fully green" in html
    assert "skipped: channel congested" in html and "skipped: other reason" in html


def test_cell_proven_ts_fallback(results):
    """Regression: /api/grid's replay path omitted last_proven_ts, so every green
    cell got greenTs=0 and looked infinitely old -> Smart never skipped."""
    assert results["prov_present"] == 5       # prefers last_proven_ts
    assert results["prov_fallback"] == 9      # falls back to last_ts
    assert results["prov_null"] == 9          # null last_proven_ts -> last_ts
    assert results["prov_none"] == 0
    assert results["prov_undefined"] == 0
