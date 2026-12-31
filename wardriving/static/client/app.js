// Wardriving client — main app module.
// Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
// GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
import { createRadioClient, hasSerial, hasBluetooth, provisionWardrivingCmd, canProvision, clientLog, loraEquivalenceCheck, LORA_REF, effectiveChannelNum, radioSettingsCheck, radioSettingsScreenText, locationSendDecision, WARD_CHANNEL_MISSING, SURVEY_CONTRACT_V, mintSurveyGuid } from "./radio.js";
import {
  THEMES, TILE_SETS, getThemePref, setThemePref, getTilePref, setTilePref,
  activeTileSet, resolveTheme, applyTheme,
} from "./theme.js";
import { createLadderRefresher, LADDER_REFRESH_TTL_MS } from "./ladder.js";

const $ = (id) => document.getElementById(id);

// ── Survey TX mode engine (design: docs/WARDDRIVING_MODES.md §3) ─────────
// Governs the shared-PSK broadcast position the client sends. Every mode still
// decodes RX; the modes only differ in whether/how often we TX automatically.
//   active  – keep broadcasting a want_ack position on an interval (default 20 s)
//   passive – no AUTO TX; the radio just listens/decodes unless you press Ping now
// The auto-poll timer runs ONLY in active mode and is cleared in passive, so
// passive never auto-transmits. "Ping now" is a universal one-shot manual probe
// available in ANY mode — that is what the former standalone "Manual" mode folded
// into (kept as the button, not a mode).
let _surveyPing = null;          // user-supplied "send one broadcast" fn (set on connect)
const SURVEY_KEY = "wardriving-surveymode";
const SURVEY_INTERVAL_KEY = "wardriving-surveyinterval";
const survey = {
  mode: ["active", "passive"].includes(localStorage.getItem(SURVEY_KEY))
    ? localStorage.getItem(SURVEY_KEY)
    : "active",   // legacy/unknown persisted value (e.g. old "manual") -> active
  intervalMs: Math.max(2000, parseInt(localStorage.getItem(SURVEY_INTERVAL_KEY) || "20000", 10) || 20000),
  timer: null,
  nextDue: 0,     // epoch-ms of the next auto poll (active mode only)
};
function surveyStop() {
  if (survey.timer) { clearInterval(survey.timer); survey.timer = null; }
  survey.nextDue = 0;
}
function surveyArm() {
  surveyStop();
  if (survey.mode !== "active" || !_surveyPing) {
    // Log WHY the poll didn't arm — a silent no-op here looks like "the client
    // isn't sending" with nothing in the journal to explain it.
    clientLog("survey-arm-skip", `mode=${survey.mode} ping=${!!_surveyPing}`);
    return;
  }
  clientLog("survey-arm", `mode=${survey.mode} interval=${survey.intervalMs}ms`);
  survey.nextDue = Date.now() + survey.intervalMs;
  survey.timer = setInterval(() => {
    if (!_surveyPing) return;
    if (typeof smartCfg !== "undefined" && smartCfg.enabled) {
      survey.nextDue = Date.now() + survey.intervalMs;
      smartTick(Date.now());
      if (typeof updateSurveyCountdown === "function") updateSurveyCountdown();
      return;
    }
    survey.nextDue = Date.now() + survey.intervalMs;
    _surveyPing();
  }, survey.intervalMs);
  updateSurveyCountdown();
}
// Live countdown to the next auto position poll (active mode). Runs once per
// second; passive shows no countdown (no auto timer). Reflects phone-GPS-driven
// client position (the phone, not the radio, is the position source).
let _surveyCdTimer = null;
function updateSurveyCountdown() {
  const el = $("surveyCountdown");
  if (!el) return;
  if (survey.mode !== "active") {
    el.textContent = survey.mode === "passive" ? "(no auto ping)" : "";
    return;
  }
  // Show the REAL next poll: under Smart this honours the progressive ladder
  // (e.g. "next poll 180s" while backing off in a non-green cell).
  let next = survey.nextDue;
  if (typeof smartCfg !== "undefined" && smartCfg.enabled && typeof smartNextPollAt === "function")
    next = smartNextPollAt();
  if (!next) { el.textContent = ""; return; }
  const left = Math.max(0, Math.ceil((next - Date.now()) / 1000));
  el.textContent = `· next poll ${left}s`;
}
function startSurveyCountdownTicker() {
  if (_surveyCdTimer) return;
  updateSurveyCountdown();
  // Also run the end-of-poll timeout sweep here (once per second) so a
  // pending dot turns red when its poll cycle elapses with no ack/confirm,
  // regardless of the current survey mode. Late data can still update it.
  _surveyCdTimer = setInterval(() => { updateSurveyCountdown(); reapPendingDots(); }, 1000);
}
function setSurveyMode(mode) {
  if (!["active", "passive"].includes(mode)) mode = "active";
  survey.mode = mode;
  localStorage.setItem(SURVEY_KEY, mode);
  surveyArm();   // active -> start interval; passive -> clear timer
  updateSurveyUI();
}
function updateSurveyUI() {
  const on = survey.mode === "active";
  const sw = $("surveyToggle");
  if (sw) { sw.classList.toggle("on", on); sw.setAttribute("aria-checked", String(on)); }
  const la = $("slblActive"), lp = $("slblPassive");
  if (la) la.classList.toggle("on", on);
  if (lp) lp.classList.toggle("on", !on);
  const status = $("surveyStatus");
  if (status) status.textContent = survey.mode;
  updateSurveyCountdown();
  renderStatusPill();   // survey on/off segment
}
function manualPing() {
  if (!_surveyPing) { setRadioStatus?.("radio not connected — nothing pings", "err"); return; }
  _surveyPing();   // send exactly one broadcast + want_ack
  // Distinct log so a FIELD journal shows a manual ping explicitly (otherwise its
  // only trace is a generic send-text-pos + survey-arm, indistinguishable from an
  // auto poll). mode is the mode at press time.
  clientLog("manual-ping", `mode=${survey.mode}`);
  // Re-arm the auto-poll. A manual ping is one-shot for the RADIO but must NOT
  // disable the ACTIVE poll timer (doing so silently stopped new dots after a
  // "Ping now" tap). surveyArm() restarts the interval from now, so the seconds
  // countdown begins again at the start of the poll interval; in passive mode
  // it clears any timer (there is none) and arms nothing.
  surveyArm();
  updateSurveyCountdown();
}

// ── Smart ping (spec docs/SMART_PING.md) ─────────────────────────────
// Opportunity-driven polling: instead of a fixed 20 s broadcast, ping only where
// the map can improve (a non-green or aging-green cell) or, in an all-unknown
// area, on a slower discovery floor — and pause entirely while the radio's
// channel utilization is high. The decision is pure + injectable so the
// simulated suite (tests/test_smart_ping_decision.py) drives it with no radio.
const SMART_CFG_KEY = "wardriving-smartcfg";
function loadSmartCfg() {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem(SMART_CFG_KEY) || "{}") || {}; } catch (e) { saved = {}; }
  return Object.assign({
    enabled: true,               // smart-by-default (Gregory 2026-10-31): ladder backoff
                                 // minimizes unnecessary mesh pings; opt-out still honored
    intervalFloorMs: 20000,
    discoveryFloorMs: 60000,
    backoffCapMs: 3600000,       // 60 min ceiling for the progressive ladder
    agingWindowMs: 1800000,      // 30 min (spec O2)
    pauseThresholdPct: 25,
    resumeThresholdPct: 18,
    staleAfterMs: 300000,
  }, saved);
}
const smartCfg = loadSmartCfg();
let smartGateState = { paused: false, lastPct: null, lastTs: null };
let smartLastPingAt = 0;
let _lastChUtil = null;          // last decoded channelUtilization (%)
let _smartCellProvider = null;   // () => {hasCells, cells:[{green,greenTs}]}

// ── Smart progressive backoff (client v124, user 2026-10-06) ──────────────
// Non-green polling slows geometrically while an area stays unconfirmed and
// snaps back the moment it progresses (or we leave the anchored 3x3 block).
// Ladder: min(intervalFloorMs * 3^step, backoffCapMs) -> 20/60/180/540/1620/3600 s.
// "Green" = BIDIR only (RX/cyan, TX, DISC/purple, DROP/red all follow the ladder).
let smartBackoff = { step: 0, ax: null, ay: null, lastRank: null, lastPollRank: null };
let smartSessionStart = false;   // fresh load/connect -> one re-prove ping at the ramp base
// Ladder order — served by GET /api/ladder so the client ranks/colours cells
// with the SAME order the server promotes with. Defaults mirror the server's
// green_top; applyLadder() overrides them from the response (e.g. teal_top on
// the bench). CLOUD: never hard-code the order again — extend the server module.
let CELL_RANK = { 0: 0, 10: 1, 3: 1, 2: 1, 6: 1, 7: 1, 5: 2, 9: 3, 8: 4, 1: 5 };  // DROP < CO-TRAVEL(skip) < DEAD/TX/DISC/TRACE < RX(cyan) < YELLOW < TEAL < BIDIR(green); yellow < teal (transient pair < parked observer)
let GREEN_SET = { 1: 1, 8: 1 };   // proven/covered: BIDIR(green) + TEAL(observer); cyan RX is NOT proven (keep probing)
function cellRank(status) { return CELL_RANK[status] != null ? CELL_RANK[status] : 0; }
// Ladder refresh (LADDER_REFRESH_POLICY.md): the server is authoritative and
// may hot-switch WARD_LADDER green_top<->teal_top, so an open tab refetches
// /api/ladder on a bounded TTL (LADDER_REFRESH_TTL_MS, 300 s — the only copy
// in the web tree, defined in ladder.js) and force-refetches on reconnect
// signals. CELL_RANK/GREEN_SET hold the last-good ladder; a failed, non-2xx,
// empty, or invalid payload changes nothing and never blanks the map.
const ladderRefresher = createLadderRefresher({
  fetchFn: () => fetch(apiUrl("/ladder")),
  apply: (order, greenSet, name) => {
    const r = {};
    order.forEach((s, i) => { r[s] = i; });
    const g = {};
    greenSet.forEach((s) => { g[s] = 1; });
    CELL_RANK = r; GREEN_SET = g;   // atomic: both fields from one payload
    if (typeof clientLog === "function") clientLog("ladder", `${name} order=${order.join(",")}`);
    if (typeof refreshGrid === "function") refreshGrid(); // repaint under new ranks
  },
  now: () => Date.now(),
  ttlMs: LADDER_REFRESH_TTL_MS,
});
function fetchLadder(force) { return ladderRefresher.fetchLadder(force); }
function backoffDelayMs(cfg) {
  const c = (cfg || (typeof smartCfg !== "undefined" ? smartCfg : {})) || {};
  const base = c.intervalFloorMs || 20000;
  const cap = c.backoffCapMs || 3600000;
  return Math.min(base * Math.pow(3, smartBackoff.step || 0), cap);
}
function backoffResetStep(reason) {
  if (smartBackoff.step) {
    smartBackoff.step = 0;
    if (typeof clientLog === "function") clientLog("backoff-reset", String(reason || ""));
  }
}
// FULL ladder reset — back to the 20 s start (step 0), anchor + cycle rank cleared,
// and the "since last ping" clock zeroed so the next auto poll is a fresh 20 s out.
// Called on a FRESH PAGE LOAD and a FRESH DEVICE CONNECTION. Deliberately NOT on a
// mere device reconnect / background resume: reconnecting must not undo ramp progress
// already earned in a non-green area (user 2026-10-06).
function resetBackoff(reason) {
  smartBackoff = { step: 0, ax: null, ay: null, lastRank: null, lastPollRank: null };
  smartLastPingAt = 0;
  smartSessionStart = true;   // arm one re-prove ping at the ramp base for this session
  if (typeof clientLog === "function") clientLog("backoff-reset", String(reason || ""));
}
// Movement + progress reset. cx,cy = the client's current cell; rank = its status
// rank. Leaving the anchored 3x3 restarts the ratio (new anchor); a rank rise
// (progress toward BIDIR) resets it in place. Drift into an adjacent cell holds.
function backoffTrack(cx, cy, rank) {
  if (cx == null || cy == null) return;
  const b = smartBackoff;
  if (b.ax == null) { b.ax = cx; b.ay = cy; b.lastRank = rank; return; }
  if (Math.abs(cx - b.ax) > 1 || Math.abs(cy - b.ay) > 1) {
    backoffResetStep("moved");
    b.ax = cx; b.ay = cy; b.lastRank = rank; b.lastPollRank = null;
    return;
  }
  if (rank > (b.lastRank == null ? 0 : b.lastRank)) backoffResetStep("progress");
  b.lastRank = rank;
}
// A poll is due in a NON-GREEN cell -> judge the PREVIOUS cycle. If the rank did
// not rise since the last poll, that cycle changed nothing -> step the ladder up.
function backoffStepOnPoll(rank) {
  const b = smartBackoff;
  const cap = smartCfg.backoffCapMs || 3600000;
  if (b.lastPollRank == null) { b.lastPollRank = rank; return; }
  if (rank > b.lastPollRank) {
    backoffResetStep("progress");
  } else if (backoffDelayMs() < cap) {
    b.step = (b.step || 0) + 1;
    if (typeof clientLog === "function")
      clientLog("backoff-grow", "step=" + b.step + " next=" + Math.round(backoffDelayMs() / 1000) + "s");
  }
  b.lastPollRank = rank;
}
// The real epoch-ms of the next auto poll, honouring the ladder + the cell state:
// non-green -> lastPing + backoff; green (BIDIR) -> when it ages out (re-prove).
function smartNextPollAt(nowMs) {
  const now = nowMs == null ? Date.now() : nowMs;
  if (!(typeof smartCfg !== "undefined" && smartCfg.enabled)) return survey.nextDue;
  let ctx = null;
  try { ctx = (typeof smartCellsContext === "function") ? smartCellsContext() : null; } catch (e) { ctx = null; }
  if (!ctx || ctx.gridHasData === false || !ctx.current || !ctx.current.green)
    return (smartLastPingAt || now) + backoffDelayMs();
  return Math.max((ctx.current.greenTs || 0) + smartCfg.agingWindowMs,
                  (smartLastPingAt || 0) + smartCfg.intervalFloorMs);
}

// Hysteresis gate (mirrors the server's metrics.UtilizationGate). Returns the
// next gate state; a null/NaN reading is ignored (state unchanged).
function smartGateNext(state, chUtilPct, cfg, nowMs) {
  const st = state || { paused: false, lastPct: null, lastTs: null };
  const v = Number(chUtilPct);
  if (chUtilPct == null || Number.isNaN(v)) return st;
  const now = nowMs == null ? Date.now() : nowMs;
  const pause = cfg.pauseThresholdPct;
  const resume = Math.min(cfg.resumeThresholdPct, pause);
  let paused = !!st.paused;
  if (!paused && v >= pause) paused = true;
  else if (paused && v <= resume) paused = false;
  return { paused: paused, lastPct: v, lastTs: now };
}
// Whether the gate should hold pings: paused AND the reading is fresh (fail OPEN
// on unknown/stale — never silence the client when we cannot see the channel).
function smartGateBlocks(state, cfg, nowMs) {
  if (!state || state.lastTs == null) return false;
  const now = nowMs == null ? Date.now() : nowMs;
  if (now - state.lastTs > cfg.staleAfterMs) return false;
  return !!state.paused;
}
// A KNOWN cell needs a refresh when it is not green, or is green but aging.
// A missing cell is "unknown" and handled by the discovery floor, not here.
function cellNeedsRefresh(cell, cfg, nowMs) {
  if (!cell) return false;
  if (!cell.green) return true;
  const now = nowMs == null ? Date.now() : nowMs;
  return (now - (cell.greenTs || 0)) > cfg.agingWindowMs;
}
function cellsNeedRefresh(cells, cfg, nowMs) {
  return (cells || []).some(function (c) { return cellNeedsRefresh(c, cfg, nowMs); });
}
// The decision, keyed on the CELL WE ARE IN (not the 3x3), user's rule:
//   not green        -> ping ("refresh")     (uncovered: fill it)
//   green but aging  -> ping ("refresh")     (old green: re-prove it)
//   green and fresh  -> skip  ("covered")    (new green: stop pinging)
//   cell unknown     -> discovery floor (never starve the unknown)
// A ping re-proves the cell we are in, so old green -> new green -> skip: the loop
// self-terminates. Neighbours never force a ping (spec O3 revised 2026-10-06).
// input: {smartEnabled, nowMs, lastPingAtMs, gateBlocks, current, cfg}. current is
// {green, greenTs} for the cell under us, or null when unknown.
// SKIP-DOT CLASSIFICATION (Gregory 2026-11-29 three-way fix; mirrors core
// PingDecision.classify exactly — same enum values, same mapping). The paint
// layer must consume `skip` from the decision, NEVER re-derive a colour from
// the reason string (that drift is what painted PINK breadcrumbs every
// sub-floor tick, and pink-with-smart-OFF on iOS).
//   "none"        -> no dot (smart off / session-start hold)
//   "pending"     -> no dot: countdown merely draining toward an imminent send
//                    (floor / fixed-nodata / refresh-wait / discovery / unknown)
//   "covered"     -> black dot (declined: cell fully verified)
//   "utilization" -> white dot (declined: channel-congestion gate)
function classifySkip(reason, smartEnabled) {
  if (!smartEnabled) return "none";
  if (reason === "covered") return "covered";
  if (reason === "utilization") return "utilization";
  if (reason === "floor" || reason === "fixed-nodata" || reason === "refresh"
      || reason === "discovery" || reason === "unknown") return "pending";
  return "none";   // fixed (smart off), session-start, unknown token
}
function smartPingDecision(input) {
  const cfg = input.cfg || smartCfg;
  const now = input.nowMs == null ? Date.now() : input.nowMs;
  const since = now - (input.lastPingAtMs || 0);
  const dec = _smartPingRaw(input, cfg, now, since);
  // enabled per-call (core parity: smartEnabled ?: cfg.enabled); the only
  // smartEnabled==null callers pass cfg=smartCfg, so the fallback matches.
  const enabled = input.smartEnabled != null ? input.smartEnabled : cfg.enabled;
  dec.skip = dec.ping ? "none" : classifySkip(dec.reason, enabled);
  return dec;
}
function _smartPingRaw(input, cfg, now, since) {
  if (!input.smartEnabled) {
    return { ping: since >= cfg.intervalFloorMs, reason: "fixed" };
  }
  if (input.gateBlocks) return { ping: false, reason: "utilization" };
  // Session-start: a FRESH page load / fresh device connection re-proves the cell we
  // are in with ONE poll at the ramp base — the single case where a green+fresh cell
  // still polls (user 2026-10-06). One-shot; smartTick clears the flag when it fires.
  if (input.sessionStart && since >= cfg.intervalFloorMs)
    return { ping: true, reason: "session-start" };
  // Progressive-ladder wait for non-green cells. Falls back to discoveryFloorMs
  // when the caller passes no backoff (keeps the earlier unit tests valid).
  const wait = (input.backoffMs != null) ? input.backoffMs
    : (cfg.discoveryFloorMs || cfg.intervalFloorMs);
  // No grid data loaded at all -> fall back to the plain fixed interval rather
  // than holding to the slower discovery floor (user's choice). The gate above
  // still applies.
  if (input.gridHasData === false) {
    return { ping: since >= wait, reason: "fixed-nodata" };
  }
  if (since < cfg.intervalFloorMs) return { ping: false, reason: "floor" };
  const cur = input.current;          // the cell we are in, or null when unknown
  if (cur) {
    if (!cur.green) return { ping: since >= wait, reason: "refresh" };  // non-green -> ladder
    if ((now - (cur.greenTs || 0)) > cfg.agingWindowMs)             // old green -> re-prove
      return { ping: true, reason: "refresh" };
    return { ping: false, reason: "covered" };                      // new green -> skip
  }
  return since >= wait                                                // unknown cell -> ladder
    ? { ping: true, reason: "discovery" }
    : { ping: false, reason: "unknown" };
}
// ── Cell context (spec O5): real per-cell green/aging state ───────────
// The SAME server value the map fades on (grid_cells.last_proven_ts) drives the
// decision, so the map and the pinger agree by construction. The client keeps an
// index of the loaded grid cells (built in refreshGrid) keyed "cx,cy".
let _gridIndex = null;        // Map: "cell_x,cell_y" -> {green, proven_ts}
let _gridCellSize = null;     // metres, as reported by the loaded cells
// Delta-sync state (t_4665d77a): cursor + ETag + last-full, per server in
// localStorage. Missing/corrupt → first poll is a full fetch.
const GRID_BACKSTOP_MS = 180000;
let _gridCellsByKey = new Map(); // "cell_x,cell_y" -> raw row (merged set)
let _gridCursor = 0, _gridLastFull = 0, _gridEtag = null;
function gridSyncKey() { return "gridSync_" + (APP_BASE || ""); }
function loadGridSync() {
  try {
    const raw = localStorage.getItem(gridSyncKey());
    if (!raw) return;
    const p = raw.split("|");
    if (p.length !== 3) return;
    _gridCursor = parseInt(p[0], 10) || 0;
    _gridLastFull = parseInt(p[1], 10) || 0;
    _gridEtag = p[2] || null;
  } catch (e) { /* corrupt → full fetch */ }
}
function saveGridSync() {
  try { localStorage.setItem(gridSyncKey(), _gridCursor + "|" + _gridLastFull + "|" + (_gridEtag || "")); } catch (e) {}
}
// Lat/lon -> integer grid cell, mirroring coverage.latlon_to_cell exactly
// (EARTH_R 6371000, fixed GRID_REF_LAT 43) so client keys == server keys.
function latLonToCell(lat, lon, cellSize) {
  const R = 6371000.0, sz = cellSize || 300;
  const mLat = Math.PI * R / 180.0;
  const mLon = Math.PI * R / 180.0 * Math.cos(43.0 * Math.PI / 180.0);
  return [Math.floor(lon * mLon / sz), Math.floor(lat * mLat / sz)];
}
// Proven timestamp for a cell from an /api/grid row: prefer last_proven_ts, fall
// back to last_ts. The replay path (alternate grid sizes) historically omitted
// last_proven_ts, which made every green cell look ancient -> never skip.
function cellProvenTs(c) {
  if (!c) return 0;
  if (c.last_proven_ts != null) return c.last_proven_ts;
  if (c.last_ts != null) return c.last_ts;
  return 0;
}
// Pure: smart context from a position + grid index, scanning the cell under us
// and its 8 neighbours (3x3, spec O3). Known cells contribute green+freshness;
// no known cell at all -> unknown -> the discovery floor (never starve).
function smartCellsFromGrid(lat, lon, cellSize, index) {
  if (lat == null || lon == null || !index) return { hasCells: false, cells: [], current: null };
  const c = latLonToCell(lat, lon, cellSize);
  const cx = c[0], cy = c[1];
  const cells = []; let has = false; let current = null;
  for (let dx = -1; dx <= 1; dx++) {
    for (let dy = -1; dy <= 1; dy++) {
      const cell = index.get((cx + dx) + "," + (cy + dy));
      if (cell) {
        has = true;
        const o = { green: !!cell.green, greenTs: cell.proven_ts || 0, rank: cell.rank || 0 };
        cells.push(o);
        if (dx === 0 && dy === 0) current = o;   // the cell we are in
      }
    }
  }
  return { hasCells: has, cells: cells, current: current };
}
// Context for a smart tick. An injectable override wins (tests); otherwise use
// the phone's position + the loaded grid index.
function smartCellsContext() {
  if (typeof _smartCellProvider === "function") {
    try { return _smartCellProvider() || { hasCells: false, cells: [] }; } catch (e) { return { hasCells: false, cells: [] }; }
  }
  const ctx = smartCellsFromGrid(_clientLat, _clientLon, _gridCellSize, _gridIndex);
  // gridHasData: did we load ANY grid? With no data at all the decision falls
  // back to the plain fixed interval (never hold to the slower discovery floor).
  ctx.gridHasData = !!(_gridIndex && _gridIndex.size > 0);
  return ctx;
}
// ── Smart-ping toggle (UI) ────────────────────────────────────────────
// Pure copy-with-enabled, so the harness tests persistence without a DOM.
function nextSmartCfg(cfg, on) {
  return Object.assign({}, cfg || {}, { enabled: !!on });
}
function updateSmartToggleUI() {
  const sw = $("smartToggle");
  if (!sw) return;
  const on = !!smartCfg.enabled;
  sw.classList.toggle("on", on);
  sw.setAttribute("aria-checked", on ? "true" : "false");
  const lf = $("slblFixed"), ls = $("slblSmart");
  if (lf) lf.classList.toggle("on", !on);
  if (ls) ls.classList.toggle("on", on);
}
// Flip Smart mode, persist it, and re-arm the Active poll under the new decision.
function setSmartEnabled(on) {
  Object.assign(smartCfg, nextSmartCfg(smartCfg, on));   // smartCfg is const -> mutate
  try { localStorage.setItem(SMART_CFG_KEY, JSON.stringify(smartCfg)); } catch (e) {}
  updateSmartToggleUI();
  clientLog("smart-toggle", `enabled=${!!on}`);
  if (typeof survey !== "undefined" && survey.mode === "active") surveyArm();
}
// Evaluate one smart tick and ping iff due; returns the decision (for tests/logs).
function smartTick(nowMs) {
  const now = nowMs == null ? Date.now() : nowMs;
  smartGateState = smartGateNext(smartGateState, _lastChUtil, smartCfg, now);
  const ctx = smartCellsContext();
  // Progressive backoff: movement (leaving the anchored 3x3 restarts the ratio)
  // and progress (a status-rank rise resets it in place) are handled here.
  if (typeof _clientLat === "number" && typeof _clientLon === "number") {
    const _c = latLonToCell(_clientLat, _clientLon, _gridCellSize);
    backoffTrack(_c[0], _c[1], ctx.current ? (ctx.current.rank || 0) : 0);
  }
  const cur = ctx.current;
  const nonGreen = ctx.gridHasData === false || !cur || !cur.green;
  const bcMs = backoffDelayMs();
  const d = smartPingDecision({
    smartEnabled: smartCfg.enabled, nowMs: now, lastPingAtMs: smartLastPingAt,
    gateBlocks: smartGateBlocks(smartGateState, smartCfg, now),
    cells: ctx.cells, hasCells: ctx.hasCells, current: cur,
    gridHasData: ctx.gridHasData, cfg: smartCfg, backoffMs: bcMs,
    sessionStart: smartSessionStart,
  });
  clientLog("smart-tick", "reason=" + d.reason + " ping=" + (d.ping ? 1 : 0) +
    " known=" + (ctx.cells ? ctx.cells.length : 0) + " grid=" + (ctx.gridHasData ? 1 : 0) +
    " step=" + smartBackoff.step + " wait=" + Math.round(bcMs / 1000) + "s");
  if (d.ping) {
    if (d.reason === "session-start") smartSessionStart = false;   // one-shot
    // Judge the cycle just completed: no rank progress -> step the ladder up.
    if (nonGreen) backoffStepOnPoll(cur ? (cur.rank || 0) : 0);
    smartLastPingAt = now;
    if (typeof _surveyPing === "function") _surveyPing();
  }
  else {
    // Show the smart decision on the map: black=covered, white=congested, pink=other.
    const _st = (typeof skipDotStyle === "function") ? skipDotStyle(d.skip) : null;
    if (_st && typeof addSkipDot === "function") addSkipDot(_st);
    // Log the reason AND the dot colour actually painted, so the field watch can
    // confirm the map colour against the decision (checker: scripts/field_skipdot_check.py).
    clientLog("ping-skip", d.reason + " dot=" + (_st ? _st.color : "none"));
  }
  return d;
}

// Send ONE position ping right now, but HONOUR the Smart decision when it is on:
// a radio reconnect / background-resume must not blindly transmit into a cell we
// already know is covered (it burns airtime and looks like a successful poll).
// Manual "Ping now" (manualPing) deliberately stays unconditional — explicit intent.
function surveyPingNow() {
  if (typeof smartCfg !== "undefined" && smartCfg.enabled && typeof smartTick === "function") {
    smartTick(Date.now());
    return;
  }
  if (typeof _surveyPing === "function") _surveyPing();
}

// ── Survey GPS feed ───────────────────────────────────────────────────
// The survey poll needs the PHONE's position (_clientLat/_clientLon) to build
// the `0|lat|lon` message. Before this, that only ever came from the manual
// "Follow me" toggle (followMe, non-persisted → off after every reload), so the
// poll silently never fired: the "client doesn't send" symptom. Feed a
// continuous geolocation watch the moment the radio connects, independent of
// the Follow-me button, so _gpsLocked can arm the TX engine.
let _surveyWatchId = null;
let _lastPollSkipLog = 0;
// id of the most recent survey ping this session transmitted. The heard/ack
// report carries it as pkt_id so the server echoes it into co_travel_pkts and
// the client can promote OUR session dot (dot.ackId == pkt_id) to pink.
let _lastSurveyPacketId = null;
function startSurveyGps() {
  if (_surveyWatchId != null) return;
  if (!navigator.geolocation) { clientLog("gps", "no geolocation API in this browser"); return; }
  clientLog("gps-start", "survey geolocation watch started");
  _surveyWatchId = navigator.geolocation.watchPosition(
    (p) => {
      const wasLocked = _gpsLocked;
      // Point 2: a coarse fix is warned + held (never becomes a session dot).
      if (isImpreciseFix(p.coords.accuracy)) {
        setImpreciseWarning(true);
        clientLog("gps-imprecise", `acc=${p.coords.accuracy}m held`);
      } else {
        setImpreciseWarning(false);
      }
      setLivePosition(p.coords.latitude, p.coords.longitude, p.coords.accuracy);
      if (!wasLocked && _gpsLocked)
        clientLog("gps-locked", `lat=${_clientLat} lon=${_clientLon} acc=${p.coords.accuracy}m`);
    },
    (err) => { clientLog("gps-err", (err && err.message) || String(err)); },
    { enableHighAccuracy: true, maximumAge: 4000 },
  );
}

// ── config ────────────────────────────────────────────────────────────
// WS lives on WARD_WS_PORT (default 8001). When served through a reverse
// proxy (Tailscale serve), the proxy exposes it at APP_BASE+/ws (e.g.
// /ward/ws) so we use that instead of hostname:8001. A ?ws= override wins.
const params = new URLSearchParams(location.search);

// API base is PATH-AWARE so the client works both at /client/ (local) and
// behind a reverse proxy at /ward/client/ → /ward/api/… (Tailscale serve).
// The PWA can launch from the home screen as /ward/client/index.html (manifest
// start_url), so match the LAST "/client" path segment reliably and take
// everything before it as the app base.
const _path = location.pathname.replace(/\/+$/, "");
let APP_BASE = "";
{
  const ci = _path.lastIndexOf("/client");
  if (ci >= 0) APP_BASE = _path.slice(0, ci);
}
loadGridSync(); // after APP_BASE (TDZ-safe) — cursor restore for delta polls
let WS_URL;
// Behind a TLS reverse proxy (Tailscale serve/funnel over https), the WebSocket
// is exposed at APP_BASE+/ws on the same host — e.g. /ws at root, or /ward/ws
// behind a path prefix. Direct access (http on the raw port) uses the real WS port.
const isProxied = location.protocol === "https:" && location.hostname !== "localhost";
if (params.get("ws")) {
  WS_URL = params.get("ws");
} else if (isProxied || APP_BASE) {
  // Behind a proxy: WS lives at APP_BASE+/ws on the same host.
  const proto = location.protocol === "https:" ? "wss" : "ws";
  WS_URL = `${proto}://${location.hostname}${APP_BASE}/ws`;
} else {
  // Direct access: ask the server for its real WS port (single source of
  // truth = WARD_WS_PORT env), so we never hardcode a port that collides.
  const proto = location.protocol === "https:" ? "wss" : "ws";
  WS_URL = `${proto}://${location.hostname}:${window.__WS_PORT__ || 8764}/ws`;
}
// Fetch the canonical WS port from /api/health (fires-and-forgets; the WS
// URL above uses the default until health responds, then a reconnect picks it up).
// Only override to the raw port on DIRECT (non-proxied) access — behind a proxy
// the raw WS port is not reachable publicly, so keep the same-origin /ws URL.
fetch(`${APP_BASE}/api/health`).then((r) => r.json()).then((h) => {
  // Capture the server's grid reference latitude for cell->lonlat rendering.
  // Must match the server's GRID_REF_LAT (coverage.py) or cells render at the
  // wrong longitude outside the founding region. Captured unconditionally
  // (proxied or not); falls back to 43 only until health responds.
  if (h && typeof h.grid_ref_lat === "number") window.__GRID_REF_LAT__ = h.grid_ref_lat;
  if (!isProxied && h && h.ws_port) {
    window.__WS_PORT__ = h.ws_port;
    if (!location.hash.includes("ws=")) {
      const wsProto = location.protocol === "https:" ? "wss" : "ws";
      WS_URL = `${wsProto}://${location.hostname}:${h.ws_port}/ws`;
      // Drop the (wrong-port) socket if it's not yet live; onclose will
      // reconnect with the corrected WS_URL.
      if (typeof ws !== "undefined" && ws && ws.readyState !== WebSocket.OPEN) {
        try { ws.close(); } catch (_e) {}
      }
    }
  }
}).catch(() => {});
function apiUrl(suffix) {
  return `${APP_BASE}/api${suffix}`;
}
// Grid reference latitude for cell->lonlat rendering. Mirrors the server's
// GRID_REF_LAT (coverage.py); captured from /api/health into
// window.__GRID_REF_LAT__. Defaults to 43 (founding region) until health
// responds, so a non-Buffalo region renders correctly once health lands.
function gridRefLat() {
  return (typeof window !== "undefined" && typeof window.__GRID_REF_LAT__ === "number")
    ? window.__GRID_REF_LAT__ : 43;
}

// API key for write endpoints: from ?key= querystring, else localStorage,
// else empty (server rejects writes without a key when auth is on).
// Stored + read LIVE so the in-panel key field works without a reload.
const API_KEY = params.get("key") || localStorage.getItem("wardriving-api-key") || "";
if (params.get("key")) localStorage.setItem("wardriving-api-key", API_KEY);

function getKey() {
  return params.get("key") || localStorage.getItem("wardriving-api-key") || "";
}

function apiHeaders() {
  const h = { "Content-Type": "application/json" };
  const k = getKey();
  if (k) h["X-API-Key"] = k;
  return h;
}

// ── style factory: build a MapLibre style from a tile set ─────────────
function makeStyle(tile) {
  return {
    version: 8,
    // free OpenMapTiles glyphs for the node short-name labels
    glyphs: "https://tiles.openfreemap.org/glyphs/noto_sans/{fontstack}/{range}.pbf",
    sources: {
      base: { type: "raster", tiles: tile.tiles, tileSize: 256, attribution: tile.attribution, minzoom: 0, maxzoom: 20 },
    },
    layers: [{ id: "base", type: "raster", source: "base", minzoom: 0, maxzoom: 20 }],
  };
}

let map = null;
let themeMode = getThemePref();

// Re-create the grid overlay source + layers. Called on every style load
// (initial and after setStyle on theme/tile change) so the grid survives
// style swaps. Guarded so re-entry is safe.
function addGridOverlay() {
  if (!map || map.getSource("grid")) return; // already present
  map.addSource("grid", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
  map.addLayer({
    id: "grid-fill",
    type: "fill",
    source: "grid",
    paint: {
      "fill-color": [
        "match", ["get", "status"],
        1, "#1e7e34",   // BIDIR/GREEN (green)  — server heard: top rung
        5, "#17a2b8",   // RX (cyan)            — ACKED/heard, mid ladder
        2, "#fd7e14",   // TX     (orange) — packet routed into mesh
        3, "#6c757d",   // DEAD   (grey)   — heard but not re-broadcast
        6, "#6f42c1",   // DISC   (purple) — node discovered/answered
        7, "#20c997",   // TRACE  (teal)
        8, "#0d9488",   // OBS_TEAL (teal) — observer-confirmed: between cyan and green
        9, "#fadb14",   // OBS_YELLOW — both parties moving (transient)
        0, "#bd2130",   // DROP   (red)    — nothing heard (coverage gap)
        "#6c757d",
      ],
      // Time-opacity (user 2026-10-11): server computes 1.0 for 30 days after
      // the last report, then linear decay over 30 days to a 10% floor; cells
      // are NEVER dropped from the map — they fade, and new reports restart the
      // ladder. CAPPED at 0.8 (user 2026-10-11): the fill is never fully opaque,
      // so roads and basemap detail keep showing through even the newest cells.
      "fill-opacity": ["min", 0.8, ["coalesce", ["get", "opacity"], 0.10]],
      "fill-outline-color": "rgba(148,163,184,0.45)",
    },
  });
  map.addLayer({
    id: "grid-line",
    type: "line",
    source: "grid",
    paint: { "line-color": "rgba(148,163,184,0.5)", "line-width": 0.6 },
  });

  // Node badges: HTML markers styled as curved-rectangle pills.
    // This bypasses MapLibre 3.6.2's lack of text-background and gives full
    // CSS control for the Android-style badge look.
    // Markers are tracked in _nodeMarkers (array) and recreated on each refresh.
    map._nodeMarkers = [];
    // Stacking (user 2026-10-11): colored dots sit ABOVE every other map
    // element, and the royal-blue LIVE GPS dot sits on top of those.
    // Everything else (route line, topo overlays, boundary, LOS, coverage
    // raster) is inserted below the dots via beforeId — dots must never be
    // painted over.
    map.addSource("client-positions", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
    map.addSource("client-path", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
    // A single royal-blue LIVE position dot that tracks the current location
    // continuously without leaving a breadcrumb. Updated by setLivePosition();
    // breadcrumbs (client-positions) are pushed only at actual poll events.
    map.addSource("live-position", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
    // session dots: above the grid they sit on (inserted last, see below)
    map.addLayer({
    id: "client-positions-fill",
    type: "circle",
    source: "client-positions",
    paint: {
      "circle-color": ["get", "color"],
      "circle-radius": ["interpolate", ["exponential", 1.5], ["zoom"], 8, 4.5, 14, 6],
      "circle-stroke-width": 2,
      // per-dot outline: feature `stroke` if present, else white. White skip dots
      // (congested) carry a dark outline so they never vanish on a pale basemap.
      "circle-stroke-color": ["coalesce", ["get", "stroke"], "#ffffff"],
      "circle-opacity": 1,   // breadcrumbs = full intensity (squares keep heat alpha)
    },
  });
  // thin connecting line = the on-the-ground drive/session route (UNDER dots)
  map.addLayer({
    id: "client-path-line",
    type: "line",
    source: "client-path",
    layout: { "line-cap": "round", "line-join": "round" },
    paint: {
      "line-color": "#3b82f6",
      "line-width": 2.5,
      "line-opacity": 0.55,
      "line-dasharray": [1.5, 1.5],
    },
  }, "client-positions-fill");
  // ── Mesh topology overlays (round-4): neighbor heard-links + a node's
  // repeater-coverage footprint. Sources start empty; populated on demand.
  map.addSource("topo-links", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
  map.addLayer({
    id: "topo-links-line",
    type: "line",
    source: "topo-links",
    layout: { "line-cap": "round", "line-join": "round" },
    paint: {
      // directed link listener→actor; arrow not drawn, but from end is the listener.
      "line-color": ["interpolate", ["linear"], ["get", "count"], 1, "rgba(251,191,36,0.5)", 5, "rgba(251,191,36,0.95)"],
      "line-width": 2,
      "line-opacity": 0.85,
    },
  }, "client-positions-fill");   // UNDER the dots (user stacking rule)
  // Honour the persisted toggle AT LAYER CREATION: MapLibre layers default to
  // visible, and nothing else applies the saved state on load (setNeighborLinks
  // only runs on a button click). With neighborLinksOn defaulting to OFF this
  // keeps the star of node-to-node links hidden until the user opts in — they
  // are stale/synthetic edges (not the device's driven path), so shown on
  // demand only.
  if (map.getLayer("topo-links-line")) {
    map.setLayoutProperty("topo-links-line", "visibility", neighborLinksOn ? "visible" : "none");
  }
  map.addSource("topo-coverage", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
  map.addLayer({
    id: "topo-coverage-fill",
    type: "fill",
    source: "topo-coverage",
    paint: {
      "fill-color": "#f59e0b",
      "fill-opacity": ["interpolate", ["linear"], ["get", "n"], 0, 0.12, 10, 0.4],
      "fill-outline-color": "rgba(255,255,255,0.6)",
    },
  }, "client-positions-fill");
  map.addLayer({
    id: "topo-coverage-line",
    type: "line",
    source: "topo-coverage",
    layout: { "line-join": "round" },
    paint: { "line-color": "#f59e0b", "line-width": 1.6, "line-dasharray": [2, 1.5] },
  }, "client-positions-fill");
  // ── Inferred dead zones (kanban t_2b477a4d): dashed segments between two
  // consecutive fixes where the MeshMonitor gap rule fired (server /api/gaps
  // -> wardriving/gaps.py). Populated on demand by refreshGaps(). UNDER the
  // dots (user stacking rule), like the other overlays.
  map.addSource("gaps", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
  map.addLayer({
    id: "gaps-line",
    type: "line",
    source: "gaps",
    layout: { "line-cap": "round", "line-join": "round" },
    paint: {
      "line-color": "#f43f5e",
      "line-width": 3,
      "line-opacity": 0.9,
      "line-dasharray": [2, 2],
    },
  }, "client-positions-fill");   // UNDER the dots (user stacking rule)
  // Honour the persisted toggle AT LAYER CREATION (house pattern, cf.
  // topo-links-line): MapLibre layers default to visible and nothing else
  // applies the saved state on load.
  if (map.getLayer("gaps-line")) {
    map.setLayoutProperty("gaps-line", "visibility", gapsOn ? "visible" : "none");
  }
  // ── Predicted reach projection (kanban t_23c75ab0, Site-Planner-lite):
  // PREDICTION-ONLY overlay — the server's terrain + link-budget envelope
  // (/api/projection -> wardriving/projection.py). Distinct cyan DASHED ring
  // with a faint fill so it never reads as observed coverage (observed cells
  // stay truth). UNDER the dots (user stacking rule), like the other
  // overlays. Populated on demand by refreshProjection().
  map.addSource("projection", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
  map.addLayer({
    id: "projection-fill",
    type: "fill",
    source: "projection",
    paint: { "fill-color": "#06b6d4", "fill-opacity": 0.07 },
  }, "client-positions-fill");   // UNDER the dots (user stacking rule)
  map.addLayer({
    id: "projection-line",
    type: "line",
    source: "projection",
    layout: { "line-cap": "round", "line-join": "round" },
    paint: {
      "line-color": "#06b6d4",
      "line-width": 2.5,
      "line-opacity": 0.9,
      "line-dasharray": [4, 3],
    },
  }, "client-positions-fill");
  // Honour the persisted toggle AT LAYER CREATION (house pattern, cf.
  // gaps-line): MapLibre layers default to visible and nothing else applies
  // the saved state on load.
  if (map.getLayer("projection-line")) {
    map.setLayoutProperty("projection-line", "visibility", projOn ? "visible" : "none");
    map.setLayoutProperty("projection-fill", "visibility", projOn ? "visible" : "none");
  }
  // ── Coverage route suggestion (kanban t_7c7ba8be, Feature E): dashed
  // orange SUGGESTED path through empty-cell centres + numbered stop dots.
  // Turn-by-turn lives in the Google/Apple Maps app the driver hands off
  // to (spec §1) — this is a suggestion overlay, never a nav engine. UNDER
  // the dots (user stacking rule), like the other overlays. Populated on
  // demand by refreshNav(); nav.js is lazy-imported and NOT service-worker
  // precached (removable posture, cf. observer.py).
  map.addSource("nav-route", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
  map.addLayer({
    id: "nav-route-line",
    type: "line",
    source: "nav-route",
    filter: ["==", ["get", "kind"], "nav-route"],
    layout: { "line-cap": "round", "line-join": "round" },
    paint: {
      "line-color": "#f97316",
      "line-width": 3,
      "line-opacity": 0.9,
      "line-dasharray": [2, 2],
    },
  }, "client-positions-fill");
  map.addLayer({
    id: "nav-route-stop",
    type: "circle",
    source: "nav-route",
    filter: ["==", ["get", "kind"], "nav-stop"],
    paint: {
      "circle-radius": 5,
      "circle-color": "#f97316",
      "circle-stroke-color": "#ffffff",
      "circle-stroke-width": 1.5,
    },
  }, "client-positions-fill");
  // Honour the persisted toggle AT LAYER CREATION (house pattern, cf.
  // projection-line): nothing else applies the saved state on load.
  if (map.getLayer("nav-route-line")) {
    map.setLayoutProperty("nav-route-line", "visibility", navOn ? "visible" : "none");
    map.setLayoutProperty("nav-route-stop", "visibility", navOn ? "visible" : "none");
  }
  // The single royal-blue LIVE position dot. Tracks the current location
  // continuously (GPS follow / report) but NEVER adds a breadcrumb. Added
  // LAST so it is the topmost canvas layer: above the session dots, route
  // line, topo overlays and boundary (user stacking rule 2026-10-11).
  map.addLayer({
    id: "live-position-dot",
    type: "circle",
    source: "live-position",
    paint: {
      "circle-color": "#4169e1",
      "circle-radius": ["interpolate", ["exponential", 1.5], ["zoom"], 8, 6, 14, 8],
      "circle-stroke-width": 2.5,
      "circle-stroke-color": "#ffffff",
      "circle-opacity": 1,
    },
  });
  // hover: pointer cursor only (no popup — popup now on click, below)
  map.on("mousemove", "grid-fill", () => { map.getCanvas().style.cursor = "pointer"; });
  map.on("mouseleave", "grid-fill", () => { map.getCanvas().style.cursor = ""; });

  // ── Click a coverage cell → winning-observation popup (v154) ────────────
  // Mirrors the node-badge popup: STAYS until the user clicks away or ✕. Shows
  // the cell's latest WINNING observation (the top dot that set its status),
  // by which node + on what date. RSSI/SNR shown for non-red; hidden for red
  // (user rule 2026-10-24: "for red no need to share RSSI and SNR").
  const stName = { 0: "DROP", 1: "BIDIR", 2: "TX", 3: "DEAD", 5: "RX", 6: "DISC", 7: "TRACE", 8: "OBS", 9: "OBS", 10: "CO-TRAVEL", 11: "STD" };
  const stColor = { 0: "#bd2130", 1: "#1e7e34", 2: "#fd7e14", 3: "#6c757d", 5: "#17a2b8", 6: "#6f42c1", 7: "#20c997", 8: "#0d9488", 9: "#fadb14", 10: "#ff69b4", 11: "#9db4c0" };
  let cellPopup = null;
  const fmtAgoCell = (ms) => {
    if (ms == null) return "";
    const s = Math.max(0, Math.floor((Date.now() - ms) / 1000));
    if (s < 60) return `${s}s ago`;
    if (s < 3600) return `${Math.floor(s / 60)}m ago`;
    if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
    return `${Math.floor(s / 86400)}d ago`;
  };
  const fmtDateCell = (ms) => {
    if (ms == null) return "—";
    const d = new Date(ms);
    return d.toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" }) +
      " · " + d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
  };
  const hexNode = (nn) => (nn == null ? "—" : "0x" + Number(nn).toString(16).padStart(8, "0").slice(-8));
  const nodeLabelCell = (d) => {
    const s = (d && (d.short_name || d.long_name || "")).trim();
    return s || hexNode(d && d.actor_node);
  };
  const escapeCellHtml = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  async function showCellPopup(e) {
    const f = e.features && e.features[0];
    if (!f) return;
    const st = f.properties.status;
    const px = f.properties.cell_x, py = f.properties.cell_y;
    const pz = f.properties.cell_size ?? (_gridCellSize ?? 300);
    if (cellPopup) { cellPopup.remove(); cellPopup = null; }
    // immediate placeholder popup
    cellPopup = new maplibregl.Popup({ closeButton: true, offset: [0, -8], maxWidth: "260px" })
      .setLngLat(e.lngLat)
      .setHTML(`<b style="color:${stColor[st] ?? "#111"}">${stName[st] ?? st}</b><br><span style="font-size:11px">loading…</span>`)
      .addTo(map);
    try {
      const ch = (gridState.consumedHops !== "" && gridState.consumedHops != null)
        ? "&consumed_hops=" + encodeURIComponent(gridState.consumedHops) : "";
      const r = await fetch(apiUrl(`/grid/cell?x=${px}&y=${py}${pz ? "&size=" + pz : ""}${ch}`));
      const j = await r.json();
      if (!r.ok || j.ok === false) throw new Error((j && j.error) || r.status);
      const w = j.winning || {};
      const isRed = st === 0;
      const ago = fmtAgoCell(w.ts != null ? w.ts : j.last_ts);
      const date = fmtDateCell(w.ts);
      const srcDesc = w.src === "rf" ? "RF hearing · server ear" : (w.src === "app" ? "app report" : (w.src || "?"));
      const ackDesc = w.manual_position ? " · manual pos" : "";
      const node = nodeLabelCell(w);
      // Hops detail (t_fe41818e): consumed relays to the listener (0 = direct,
      // "unknown" = absent), the relaying node, and the dot-to-listener distance.
      const hopsDesc = w.hops != null
        ? (w.hops === 0 ? "direct (0 hops)" : `${w.hops} hop${w.hops === 1 ? "" : "s"} consumed`)
        : "hops unknown";
      const relayDesc = w.relay_node != null ? " · via " + hexNode(w.relay_node) : "";
      const distDesc = w.dist_m != null
        ? ` · ${w.dist_m >= 1000 ? (w.dist_m / 1000).toFixed(1) + " km" : Math.round(w.dist_m) + " m"} to listener` : "";
      const detail = isRed
        ? `<div style="margin:4px 0;font-size:12px;color:#111"><b>${escapeCellHtml(node)}</b><br>${hexNode(w.actor_node)}</div>
           <div style="font-size:11px;color:#222">${srcDesc} · ${date} (${ago})${ackDesc}</div>`
        : `<div style="margin:4px 0;font-size:12px;color:#111"><b>${escapeCellHtml(node)}</b><br>${hexNode(w.actor_node)}</div>
           <div style="font-size:11px;color:#222">${srcDesc} · ${date} (${ago})${ackDesc}</div>
           <div style="font-size:11px;color:#222">RSSI ${w.rssi != null ? w.rssi + " dBm" : "—"} · SNR ${w.snr != null ? w.snr + " dB" : "—"}</div>
           <div style="font-size:11px;color:#444">${hopsDesc}${relayDesc}${distDesc}</div>`;
      cellPopup.setHTML(`<div style="line-height:1.4">
        <b>Coverage · <span style="color:${stColor[st] ?? "#111"}">${stName[st] ?? st}</span></b>
        ${detail}
        <div style="margin-top:4px;font-size:11px;color:#333">${j.sample_count > 10 ? ">10" : j.sample_count} sample(s) in cell</div>
      </div>`);
    } catch (err) {
      cellPopup.setHTML(`<b style="color:#111">Coverage · ${stName[st] ?? st}</b><br><span style="font-size:11px">detail unavailable</span>`);
    }
  }
  map.on("click", "grid-fill", showCellPopup);
  map.on("mouseenter", "grid-fill", () => { map.getCanvas().style.cursor = "pointer"; });
  map.on("mouseleave", "grid-fill", () => { map.getCanvas().style.cursor = ""; });

  // ── Click a session dot → persistent popup describing it (v144) ─────────
  // Mirrors the node-badge popup: STAYS until the user clicks away or ✕.
  map.on("click", "client-positions-fill", (e) => {
    const f = e.features && e.features[0];
    if (!f) return;
    new maplibregl.Popup({ closeButton: true, offset: [0, -10], maxWidth: "240px" })
      .setLngLat(e.lngLat)
      .setHTML(clientDotPopupHTML(f))
      .addTo(map);
  });
  map.on("mouseenter", "client-positions-fill", () => { map.getCanvas().style.cursor = "pointer"; });
  map.on("mouseleave", "client-positions-fill", () => { map.getCanvas().style.cursor = ""; });

  // ── Hover a dead-zone segment → transient tooltip (v178, t_2b477a4d):
  // gap duration + missing-fix estimate. Transient (one reusable popup,
  // removed on mouseleave — mirrors the grid-cell hover cursor pattern).
  let gapsPopup = null;
  map.on("mousemove", "gaps-line", (e) => {
    const f = e.features && e.features[0];
    if (!f) return;
    map.getCanvas().style.cursor = "pointer";
    if (!gapsPopup) {
      gapsPopup = new maplibregl.Popup({ closeButton: false, closeOnClick: false, offset: [0, -8], maxWidth: "240px" });
    }
    gapsPopup.setLngLat(e.lngLat).setHTML(gapTooltipHTML(f.properties)).addTo(map);
  });
  map.on("mouseleave", "gaps-line", () => {
    map.getCanvas().style.cursor = "";
    if (gapsPopup) { gapsPopup.remove(); gapsPopup = null; }
  });
}

function deepLinkCenter() {
  // ?lat= & ?lon= & zoom= — center the map on the given coordinate.
  const la = parseFloat(params.get("lat"));
  const ln = parseFloat(params.get("lon"));
  const z = parseFloat(params.get("zoom"));
  if (!isNaN(la) && !isNaN(ln)) {
    return { center: [ln, la], zoom: isNaN(z) ? 13 : Math.max(2, Math.min(18, z)) };
  }
  return null;
}

function initMap() {
  const tile = activeTileSet();
  const dl = deepLinkCenter();
  map = new maplibregl.Map({
    container: "map",
    style: makeStyle(tile),
    center: dl ? dl.center : [-78.85, 42.97], // default: Erie + Niagara County area
    zoom: dl ? dl.zoom : 11,
  });
  if (dl) map._fitted = true;   // respect an explicit deep link; skip auto-fit
  window.__wardMap = map;   // debug/test hook (harmless)
  // Node summarization is zoom-dependent (clusterMaxZoom): re-group the
  // cached node list on moveend instead of refetching /api/nodes.
  let _nodeReclusterTimer = null;
  map.on("moveend", () => {
    if (!map._lastNodes) return;
    clearTimeout(_nodeReclusterTimer);
    _nodeReclusterTimer = setTimeout(() => renderNodeMarkers(map._lastNodes), 150);
  });

  // Add the grid + node overlays ONCE on first style load, then keep them
  // permanently on top. Theme/tile changes swap only the base source's tiles
  // (setTiles) — they NEVER rebuild the style, so the overlays are never
  // destroyed and the grid persists regardless of theme.
  map.on("style.load", () => {
    if (!map._overlaysAdded) {
      addGridOverlay();
      map._overlaysAdded = true;
    }
    refreshGrid();
    refreshNodes();
    refreshTopology();
    refreshGaps();
    refreshProjection();
    refreshNav();
  });

  // live theme/tile swap: swap the base raster source's tiles only.
  // This keeps the grid/nodes overlay layers in place (never re-added, never lost).
  document.addEventListener("wardriving:theme", () => {
    if (!map) return;
    applyTileSet();
    refreshNodes();   // update node label halo color for the new theme
  });
}

// Called by the tile <select> and on theme change, this swaps ONLY the base
// raster source's tile URLs — the grid/nodes overlay layers stay in place.
// (setTiles replaces the tile URLs of an existing source without rebuilding
// the style, so overlays are never destroyed and never need re-adding.)
function applyTileSet() {
  if (!map) return;
  const t = activeTileSet();
  const base = map.getSource("base");
  if (base && typeof base.setTiles === "function") {
    base.setTiles(t.tiles);
  } else {
    map.setStyle(makeStyle(t));
  }
  const tsName = document.getElementById("tileName");
  if (tsName) tsName.textContent = t.name;
}

// ── Coverage-only mode (F8): server-rendered /tiles raster instead of the
// client-side grid polygons. Faster on low-end devices; no interactivity.
let coverageOnly = localStorage.getItem("wardriving-coverageOnly") === "1";
function setCoverageOnly(on) {
  coverageOnly = !!on;
  localStorage.setItem("wardriving-coverageOnly", coverageOnly ? "1" : "0");
  const btn = document.getElementById("coverageOnlyBtn");
  if (btn) { btn.textContent = coverageOnly ? "🖼 Coverage only: on" : "🖼 Coverage only: off"; btn.classList.toggle("on", coverageOnly); }
  if (!map) return;
  if (coverageOnly) {
    // overlay the server raster on top of the basemap, hide client overlays
    if (!map.getSource("coverage-raster")) {
      map.addSource("coverage-raster", {
        type: "raster", tileSize: 256,
        tiles: [`${APP_BASE}/tiles/{z}/{x}/{y}.png`],
      });
    }
    if (!map.getLayer("coverage-raster")) {
      // UNDER the live GPS dot (stacking rule): the raster must never cover it
      map.addLayer({ id: "coverage-raster", type: "raster", source: "coverage-raster", paint: { "raster-opacity": 0.85 } }, "live-position-dot");
    }
    const hide = ["grid-fill", "grid-line", "cotravel-dots", "client-positions-fill", "client-path-line"];
    for (const id of hide) if (map.getLayer(id)) map.setLayoutProperty(id, "visibility", "none");
  } else {
    const show = ["grid-fill", "grid-line", "cotravel-dots", "client-positions-fill", "client-path-line"];
    for (const id of show) if (map.getLayer(id)) map.setLayoutProperty(id, "visibility", "visible");
    if (map.getLayer("coverage-raster")) map.removeLayer("coverage-raster");
    if (map.getSource("coverage-raster")) map.removeSource("coverage-raster");
  }
  refreshGrid();
}

// ── Mesh topology (round-4): neighbor heard-links + repeater-coverage footprint.
let neighborLinksOn = localStorage.getItem("wardriving-topoLinks") === "1";
let topoLinksData = null;   // last-fetched /api/topology payload
let topoHighlightNode = null; // currently-highlighted node (for its coverage)

function setNeighborLinks(on, opts) {
  neighborLinksOn = !!on;
  if (!opts || !opts.nosave) localStorage.setItem("wardriving-topoLinks", neighborLinksOn ? "1" : "0");
  const btn = document.getElementById("topoLinksBtn");
  if (btn) { btn.textContent = neighborLinksOn ? "🕸 Neighbor links: on" : "🕸 Neighbor links: off"; btn.classList.toggle("on", neighborLinksOn); }
  const info = document.getElementById("topoInfo");
  if (info) info.textContent = neighborLinksOn
    ? "Showing node-to-node heard links. Click a node to highlight its repeater coverage."
    : "Click a node to highlight its repeater coverage footprint.";
  if (map && map.getLayer("topo-links-line")) {
    map.setLayoutProperty("topo-links-line", "visibility", neighborLinksOn ? "visible" : "none");
  }
}

async function refreshTopology() {
  if (!map) return;
  if (!map.getSource("topo-links")) return;
  try {
    const r = await fetch(apiUrl("/topology"));
    const d = await r.json();
    topoLinksData = d;
    const pos = new Map(d.nodes.map(n => [n.node_num, n]));
    const feats = d.links
      .map(l => {
        const a = pos.get(l.from), b = pos.get(l.to);
        if (!a || !b) return null;
        return { type: "Feature",
          geometry: { type: "LineString", coordinates: [[a.lon, a.lat], [b.lon, b.lat]] },
          properties: { from: l.from, to: l.to, count: l.count, best_rssi: l.best_rssi } };
      })
      .filter(Boolean);
    map.getSource("topo-links").setData({ type: "FeatureCollection", features: feats });
    if (topoHighlightNode != null) await highlightNodeCoverage(topoHighlightNode, true);
  } catch (e) {
    // leave empty; don't spam console
  }
}

async function highlightNodeCoverage(nodeNum, isRefresh) {
  if (nodeNum == null) {
    if (map && map.getSource("topo-coverage")) map.getSource("topo-coverage").setData({ type: "FeatureCollection", features: [] });
    topoHighlightNode = null;
    const info = document.getElementById("topoInfo");
    if (info) info.textContent = "Click a node to highlight its repeater coverage footprint.";
    return;
  }
  topoHighlightNode = nodeNum;
  try {
    const r = await fetch(apiUrl("/topology?node=" + nodeNum));
    const d = await r.json();
    const cells = d.coverage_cells || [];
    const name = (topoLinksData && topoLinksData.nodes || d.nodes || [])
      .filter(n => n.node_num === nodeNum).map(n => (n.short_name || n.long_name || "").trim()).find(Boolean) || ("0x" + nodeNum.toString(16));
    const feats = cells.map(c => ({
      type: "Feature",
      geometry: { type: "Polygon", coordinates: [[
        cellToLonLat(c.cell_x, c.cell_y, c.cell_size, gridRefLat()),
        cellToLonLat(c.cell_x + 1, c.cell_y, c.cell_size, gridRefLat()),
        cellToLonLat(c.cell_x + 1, c.cell_y + 1, c.cell_size, gridRefLat()),
        cellToLonLat(c.cell_x, c.cell_y + 1, c.cell_size, gridRefLat()),
        cellToLonLat(c.cell_x, c.cell_y, c.cell_size, gridRefLat()),
      ]] },
      properties: { n: c.sample_count, best_rssi: c.best_rssi },
    }));
    if (map && map.getSource("topo-coverage")) map.getSource("topo-coverage").setData({ type: "FeatureCollection", features: feats });
    const info = document.getElementById("topoInfo");
    if (!isRefresh && info) info.textContent = `Repeater coverage (${name}): heard in ${cells.length} cell${cells.length === 1 ? "" : "s"}.`;
  } catch (e) {
    // ignore
  }
}

// clear the repeater-coverage highlight (e.g. when filters change)
function clearTopoHighlight() {
  highlightNodeCoverage(null, true);
}

// ── Inferred dead zones (kanban t_2b477a4d): the MeshMonitor gap rule runs
// SERVER-side (wardriving/gaps.py, exposed at /api/gaps); the client only
// draws the returned segments as dashed lines. The client has no ride id to
// pass (the Rides UI was removed 2026-10-18 and real observations carry
// ride_id NULL — DEV-db check 2026-12-24), so it uses the ?actor= fallback
// path with this device's own report actor node. Toggleable + persisted
// like the other overlays; refreshed on toggle and on style load (cf.
// Neighbor links — no periodic poll).
let gapsOn = localStorage.getItem("wardriving-gaps") === "1";

function setGaps(on, opts) {
  gapsOn = !!on;
  if (!opts || !opts.nosave) localStorage.setItem("wardriving-gaps", gapsOn ? "1" : "0");
  const btn = document.getElementById("gapsBtn");
  if (btn) { btn.textContent = gapsOn ? "🕳 Dead zones: on" : "🕳 Dead zones: off"; btn.classList.toggle("on", gapsOn); }
  const info = document.getElementById("gapsInfo");
  if (info) info.textContent = gapsOn
    ? "Dashed rose segments = inferred dead zones (gaps between your fixes). Hover one for duration + missing-fix estimate."
    : "Turn on to overlay inferred coverage gaps between this device's fixes.";
  if (map && map.getLayer("gaps-line")) {
    map.setLayoutProperty("gaps-line", "visibility", gapsOn ? "visible" : "none");
  }
  if (gapsOn) refreshGaps();
}

// Human-readable gap duration: 45s / 1m 30s / 30m / 1h / 1h 1m / 2h.
// Pure (no module-level reads) so the node test harness can extract it.
function fmtGapDuration(sec) {
  const s = Math.max(0, Math.round(Number(sec) || 0));
  if (s < 60) return s + "s";
  if (s < 3600) {
    const m = Math.floor(s / 60), r = s % 60;
    return r ? m + "min " + r + "s" : m + "min";
  }
  const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60);
  if (m >= 60) return (h + 1) + "h";
  return m ? h + "h " + m + "min" : h + "h";
}

// Hover-tooltip HTML for one gap segment (pure, node-testable): the gap
// duration + the estimated number of fixes that would have landed in it.
function gapTooltipHTML(p) {
  p = p || {};
  const est = p.missing_est;
  return `<b style="color:#111">🕳 Dead zone</b><br>`
    + `<span style="font-size:12px">gap <b>${fmtGapDuration(p.dt_s)}</b>`
    + ` · ~${est == null ? "?" : est} fix${est === 1 ? "" : "es"} missing</span><br>`
    + `<span style="font-size:11px;color:#555">sender moved ${Math.round(p.dist_m || 0)} m between fixes</span>`;
}

async function refreshGaps() {
  if (!map || !map.getSource("gaps") || !gapsOn) return;
  try {
    const actor = await reportActorNode();
    const r = await fetch(apiUrl("/gaps?actor=" + actor));
    const d = await r.json();
    const feats = [];
    for (const a of (d.actors || [])) {
      for (const g of (a.gaps || [])) {
        feats.push({
          type: "Feature",
          geometry: { type: "LineString", coordinates: [[g.from_lon, g.from_lat], [g.to_lon, g.to_lat]] },
          properties: { dt_s: g.dt_s, missing_est: g.missing_est, dist_m: g.dist_m, actor_node: a.actor_node },
        });
      }
    }
    map.getSource("gaps").setData({ type: "FeatureCollection", features: feats });
    const info = document.getElementById("gapsInfo");
    if (info) {
      info.textContent = feats.length
        ? `${feats.length} dead-zone segment${feats.length === 1 ? "" : "s"} inferred for this device. Hover a dashed segment for details.`
        : "No dead zones inferred yet (need ≥2 fixes at a steady cadence).";
    }
  } catch (e) {
    // leave empty; don't spam console (house pattern, cf. refreshTopology)
  }
}

// ── Predicted reach projection (kanban t_23c75ab0, Site-Planner-lite) ─────
// PREDICTION-ONLY: observed coverage stays truth. The server (/api/projection
// -> wardriving/projection.py) samples the DEM on radials from the map center
// and applies the SAME Fresnel/link-budget math as the LOS tool, answering
// with a reachable envelope. Drawn as a distinct cyan DASHED ring + faint
// fill, clearly labelled predicted/inferred everywhere it appears.
let projOn = localStorage.getItem("wardriving-projection") === "1";

// Pure (no module-level reads) so the node test harness can extract it:
// server ring ([lon,lat] vertices, closed) -> GeoJSON Polygon feature.
function projRingToFeature(ring) {
  if (!Array.isArray(ring) || ring.length < 4) return null;
  return {
    type: "Feature",
    properties: { predicted: true, kind: "projection" },
    geometry: { type: "Polygon", coordinates: [ring] },
  };
}

// Pure: the #projInfo line for a projection response (or null on failure).
function projInfoText(j) {
  if (!j || !j.ok) return "Projection unavailable — elevation service unreachable. Try again later.";
  const s = j.stats || {};
  const km = (s.max_reach_m / 1000).toFixed(1);
  const mean = (s.mean_reach_m / 1000).toFixed(1);
  return `PREDICTED (not observed): reach up to ${km} km, mean ${mean} km across ` +
    `${s.reachable_radials}/${s.total_radials} radials. Terrain + link budget from the map center — ` +
    `observed cells stay truth.`;
}

function setProjection(on, opts) {
  projOn = !!on;
  if (!opts || !opts.nosave) localStorage.setItem("wardriving-projection", projOn ? "1" : "0");
  const btn = document.getElementById("projBtn");
  if (btn) { btn.textContent = projOn ? "🛰 Predicted reach: on" : "🛰 Predicted reach: off"; btn.classList.toggle("on", projOn); }
  const info = document.getElementById("projInfo");
  if (info && !projOn) {
    info.textContent = "Turn on to overlay the PREDICTED reach ring from the map center (terrain + link budget — inferred, never observed).";
  }
  if (map && map.getLayer("projection-line")) {
    map.setLayoutProperty("projection-line", "visibility", projOn ? "visible" : "none");
    map.setLayoutProperty("projection-fill", "visibility", projOn ? "visible" : "none");
  }
  if (projOn) refreshProjection();
}

async function refreshProjection() {
  if (!map || !map.getSource("projection")) return;
  if (!projOn) {
    map.getSource("projection").setData({ type: "FeatureCollection", features: [] });
    return;
  }
  try {
    const c = map.getCenter();
    // Reuse the LOS budget form so the projection answers "the same radio,
    // from here". NaN fields serialize to null -> server falls back to its
    // documented defaults.
    const b = (typeof losReadBudget === "function") ? losReadBudget() : {};
    const q = new URLSearchParams({
      lat: c.lat.toFixed(5), lon: c.lng.toFixed(5),
      ha: String(b.htA ?? 2), hb: String(b.htB ?? 2),
      tx_dbm: String(b.txDbm ?? ""), tx_gain: String(b.txGain ?? ""),
      tx_cable: String(b.txCable ?? ""), rx_gain: String(b.rxGain ?? ""),
      rx_cable: String(b.rxCable ?? ""), rx_sens: String(b.rxSens ?? ""),
      f_mhz: String(b.fMhz ?? ""),
    });
    const j = await (await fetch(apiUrl("/projection?" + q.toString()))).json();
    const f = j && j.ok ? projRingToFeature(j.ring) : null;
    map.getSource("projection").setData({
      type: "FeatureCollection", features: f ? [f] : [],
    });
    const info = document.getElementById("projInfo");
    if (info) info.textContent = projInfoText(j);
  } catch (e) {
    // leave empty; don't spam console (house pattern, cf. refreshGaps)
  }
}

// ── Coverage route suggestion (kanban t_7c7ba8be, Feature E) ──────────────
// CLIENT-SIDE loop through EMPTY coverage cells (spec FR-12): the empties
// come from the /api/grid rows already held in _gridCellsByKey — no new
// server endpoint, no routing service. Waypoints are ordered
// nearest-neighbour in client/nav.js (NO OSRM on this box — must not become
// a dependency) and the product is the HAND-OFF: each hop becomes a
// Google/Apple Maps deep link; the maps app does the turn-by-turn (spec
// §1). nav.js is lazy-imported and deliberately NOT in the service-worker
// precache: delete the file and the rest of the client is unaffected
// (removable posture, cf. observer.py) — the toggle just reports the module
// missing. Refreshed on toggle and on style load (house pattern — no
// periodic re-plan while the driver taps links).
let navOn = localStorage.getItem("wardriving-nav") === "1";
let _navPlan = null;          // last built plan (hop links + gap-ahead chips)
let _navAddedStops = [];      // FR-7 "Add as stop" cells (join the pool)
let _navPlanned = false;      // first-grid-fill re-plan guard (see refreshGrid)

function setNav(on, opts) {
  navOn = !!on;
  if (!opts || !opts.nosave) localStorage.setItem("wardriving-nav", navOn ? "1" : "0");
  const btn = document.getElementById("navBtn");
  if (btn) { btn.textContent = navOn ? "🛣 Coverage route: on" : "🛣 Coverage route: off"; btn.classList.toggle("on", navOn); }
  const info = document.getElementById("navInfo");
  if (info && !navOn) info.textContent = "Turn on to plan a loop through empty cells near you; each hop hands off to your maps app.";
  if (!navOn) {
    _navPlan = null;
    _navAddedStops = [];
    const stopsEl = document.getElementById("navStops");
    if (stopsEl) stopsEl.textContent = "";
    if (map && map.getSource("nav-route")) map.getSource("nav-route").setData({ type: "FeatureCollection", features: [] });
  }
  if (map && map.getLayer("nav-route-line")) {
    map.setLayoutProperty("nav-route-line", "visibility", navOn ? "visible" : "none");
    map.setLayoutProperty("nav-route-stop", "visibility", navOn ? "visible" : "none");
  }
  if (navOn) refreshNav();
}

// FR-10: never a dead button — clipboard API first, visible-text fallback
// (the hand-off links stay tappable either way).
function navCopyLinks(lk) {
  const info = document.getElementById("navInfo");
  const text = "Google Maps: " + lk.google + "\nApple Maps: " + lk.apple;
  const fallback = () => { if (info) info.textContent = "Copy blocked by the browser — the links are: " + text; };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(
      () => { if (info) info.textContent = "Route links copied — paste anywhere."; },
      fallback);
  } else fallback();
}

async function refreshNav() {
  if (!map || !map.getSource("nav-route") || !navOn) return;
  const info = document.getElementById("navInfo");
  let nav;
  try {
    nav = await import("./nav.js");   // lazy + removable (see header above)
  } catch (e) {
    if (info) info.textContent = "Coverage route module (nav.js) unavailable — reload the client.";
    return;
  }
  try {
    const cells = [..._gridCellsByKey.values()];
    const anchor = (typeof _clientLat === "number" && typeof _clientLon === "number")
      ? { lat: _clientLat, lon: _clientLon } : null;
    const plan = nav.navBuildPlan(cells, {
      nowMs: Date.now(),
      anchor,
      forceCells: _navAddedStops,
      greenSet: GREEN_SET,          // live ladder-served green set
      rankOf: cellRank,             // live ladder-served coverage ranks
      agingWindowMs: smartCfg.agingWindowMs,
      refLatDeg: gridRefLat(),
      // FR-7 corridor heading: the client tracks position but NO travel
      // heading (verified 2026-12-25) — the map camera bearing is the
      // documented proxy.
      headingDeg: typeof map.getBearing === "function" ? map.getBearing() : 0,
    });
    _navPlan = plan;
    renderNavPlan(nav, plan);
  } catch (e) {
    // leave empty; don't spam console (house pattern, cf. refreshGaps)
  }
}

function renderNavPlan(nav, plan) {
  const info = document.getElementById("navInfo");
  const stopsEl = document.getElementById("navStops");
  const src = map && map.getSource("nav-route");
  if (!plan || !plan.ok) {
    if (src) src.setData({ type: "FeatureCollection", features: [] });
    if (info) info.textContent = nav.navPlanInfoText(plan);
    if (stopsEl) stopsEl.textContent = "";
    return;
  }
  // Suggested path: straight segments through the ordered stop centres (no
  // OSRM road geometry on this box — the FR-4 nearest-neighbour substitute).
  const feats = [];
  if (plan.ordered.length >= 2) {
    feats.push({
      type: "Feature",
      properties: { kind: "nav-route" },
      geometry: { type: "LineString", coordinates: plan.ordered.map((s) => s.center) },
    });
  }
  plan.ordered.forEach((s, i) => {
    feats.push({
      type: "Feature",
      properties: { kind: "nav-stop", n: i + 1 },
      geometry: { type: "Point", coordinates: s.center },
    });
  });
  if (src) src.setData({ type: "FeatureCollection", features: feats });
  if (info) info.textContent = nav.navPlanInfoText(plan) + " " + nav.NAV_SAFETY_NOTE;
  if (!stopsEl) return;
  const rows = [];
  plan.links.forEach((lk, i) => {
    // Apple takes ONE destination per link (spec §3.1) — the hop's first
    // stop; the driver adds the rest in the Maps app.
    rows.push(`<div>Hop ${i + 1}/${plan.links.length}: ` +
      `<a href="${lk.google}" target="_blank" rel="noopener">➤ Google Maps</a>` +
      ` · <a href="${lk.apple}" target="_blank" rel="noopener"> Apple Maps</a>` +
      ` · <a href="#" data-navcopy="${i}">⧉ Copy links</a></div>`);
  });
  plan.lookahead.forEach((la, i) => {
    const here = { lat: la.center[1], lon: la.center[0] };
    const g = nav.navGoogleDirUrl({ stops: [here] });
    const a = nav.navAppleDirUrl(here);
    rows.push(`<div>👀 Gap ahead ${Math.round(la.distM)} m: ` +
      `<a href="${g}" target="_blank" rel="noopener">➤ Navigate</a>` +
      ` · <a href="${a}" target="_blank" rel="noopener"> Apple</a>` +
      ` · <a href="#" data-navadd="${i}">＋ Add as stop</a></div>`);
  });
  stopsEl.innerHTML = rows.join("");
}

// Delegated actions for the hop rows / gap-ahead chips. Re-reads the fresh
// _navPlan on every click, so indices stay valid after a re-plan.
const navStopsEl = document.getElementById("navStops");
if (navStopsEl) navStopsEl.addEventListener("click", (ev) => {
  const copy = ev.target.closest("[data-navcopy]");
  if (copy) {
    ev.preventDefault();
    const lk = _navPlan && _navPlan.links[parseInt(copy.getAttribute("data-navcopy"), 10)];
    if (lk) navCopyLinks(lk);
    return;
  }
  const add = ev.target.closest("[data-navadd]");
  if (add) {
    ev.preventDefault();
    const la = _navPlan && _navPlan.lookahead[parseInt(add.getAttribute("data-navadd"), 10)];
    if (la && !_navAddedStops.some((c) => c.cell_x === la.cell.cell_x && c.cell_y === la.cell.cell_y)) {
      _navAddedStops.push(la.cell);
      refreshNav();
    }
  }
});

// Convert grid-cell coords (metre offsets from eq/primer) back to lat/lon.
// Mirrors server-side projection (coverage.py): floor(lon*mPerDegLon/size).
const EARTH_R = 6371000;
function cellToLonLat(cx, cy, size, refLat) {
  const mPerDegLat = (Math.PI * EARTH_R) / 180;
  const mPerDegLon = (Math.PI * EARTH_R) / 180 * Math.cos((refLat * Math.PI) / 180);
  const lat = (cy * size) / mPerDegLat;
  const lon = (cx * size) / mPerDegLon;
  return [lon, lat];
}

// Map a lat/lon back to grid-cell coords (metro-offset projection), mirroring
// the server (coverage.py latlon_to_cell at GRID_REF_LAT=43). Used to colour
// each session breadcrumb with the grid square it sits in.
function latlonToCell(lat, lon, size, refLat) {
  const m = 0;
  const mPerDegLat = (Math.PI * EARTH_R) / 180;
  const mPerDegLon = (Math.PI * EARTH_R) / 180 * Math.cos(((refLat ?? 43) * Math.PI) / 180);
  const e = lon * mPerDegLon;
  const n = lat * mPerDegLat;
  return [Math.floor(e / size), Math.floor(n / size)];
}

// Home framing box: Erie + Niagara County (the Buffalo–Niagara Falls corridor
// this mesh actually serves). The auto-fit clamps to it so far-flung relay
// outliers can never zoom the map out past the two home counties.
const HOME_REGION = { lonMin: -79.4, lonMax: -78.2, latMin: 42.3, latMax: 43.6 };

// Home-radius filter (user rule 2026-12-30): only show coverage within
// MAX_HOME_MILES of Buffalo, NY. The live grid accumulates far-flung relay
// outliers (observed: Caribbean, California, Europe cells); dropping anything
// past this radius keeps them off the map, out of the auto-fit, and out of the
// cell counter. Great-circle (haversine) distance from the Buffalo civic center
// to each cell's center.
const HOME_CENTER = { lat: 42.8864, lon: -78.8784 }; // Buffalo, NY
const MAX_HOME_MILES = 100;
function homeRadiusMiles(lat, lon) {
  const R = 3958.8; // Earth radius in miles
  const toRad = (d) => (d * Math.PI) / 180;
  const dLat = toRad(lat - HOME_CENTER.lat);
  const dLon = toRad(lon - HOME_CENTER.lon);
  const a = Math.sin(dLat / 2) ** 2
    + Math.cos(toRad(HOME_CENTER.lat)) * Math.cos(toRad(lat)) * Math.sin(dLon / 2) ** 2;
  return 2 * R * Math.asin(Math.min(1, Math.sqrt(a)));
}
// Keep a cell when its center is within the home radius. Cells we cannot place
// (missing SW corner) are kept, so a data gap never silently drops coverage.
function withinHomeRadius(c) {
  if (!c || c.sw_lat == null || c.sw_lon == null) return true;
  const halfDeg = (c.cell_size != null ? c.cell_size / 2 : 0) / 111320; // meters per degree lat
  const lat = c.sw_lat + halfDeg;
  const lon = c.sw_lon + halfDeg / Math.cos((lat * Math.PI) / 180);
  return homeRadiusMiles(lat, lon) <= MAX_HOME_MILES;
}

// Fit the map to the COVERAGE CORE, not the raw min/max envelope.
// The live mesh accumulates far-flung node/cell outliers (continental relays),
// so a naive fitBounds zooms out to "all of North America" and the real
// coverage becomes sub-pixel invisible. Trim the tails with a TIGHT percentile
// band (the old 2–98 still caught ~40 far-flung relays per side) and clamp the
// result to HOME_REGION, so the view always frames Erie + Niagara County.
// Callable on demand so the user can recover the frame once the camera drifts.
function fitToCoverage(features) {
  if (!map || !features || !features.length) return;
  try {
    const pts = features.map(f => f.geometry.coordinates[0].slice(0, 4)
      .map(p => [p[0], p[1]])).flat();
    const lons = pts.map(p => p[0]).sort((a, b) => a - b);
    const lats = pts.map(p => p[1]).sort((a, b) => a - b);
    const pct = (arr, p) => arr[Math.min(arr.length - 1, Math.floor(arr.length * p))];
    const lonMin = pct(lons, 0.10), lonMax = pct(lons, 0.90);
    const latMin = pct(lats, 0.10), latMax = pct(lats, 0.90);
    const spanLon = lonMax - lonMin;
    const padLon = Math.max(spanLon * 0.12, 0.05);
    const padLat = Math.max((latMax - latMin) * 0.12, 0.05);
    // Clamp to the home Erie + Niagara box. If the coverage sits entirely
    // outside it (degenerate clamp), fall back to the full home box.
    let swLon = Math.max(lonMin - padLon, HOME_REGION.lonMin);
    let swLat = Math.max(latMin - padLat, HOME_REGION.latMin);
    let neLon = Math.min(lonMax + padLon, HOME_REGION.lonMax);
    let neLat = Math.min(latMax + padLat, HOME_REGION.latMax);
    if (neLon <= swLon || neLat <= swLat) {
      swLon = HOME_REGION.lonMin; swLat = HOME_REGION.latMin;
      neLon = HOME_REGION.lonMax; neLat = HOME_REGION.latMax;
    }
    // Never zoom out to a regional view. The 100-mile tolerance keeps sparse
    // relay cells that stretch the extent; fitting ALL of it lands near zoom 9
    // and the real coverage goes sub-pixel-invisible (the Great Lakes shorelines
    // dominate instead — user report 2026-12-31: "sadly here is what I see …
    // something much more zoomed in"). So when the natural fit would fall below
    // MIN_FIT_ZOOM, center the DENSE CORE (median cell) at the floor zoom instead
    // and the dot/line traces stay legible. Compact coverage still fits naturally
    // (its fit zoom is >= the floor). MIN_FIT_ZOOM matches the default camera
    // zoom set in initMap, so the auto-fit can never undo the intended frame.
    const MIN_FIT_ZOOM = 11;
    let cam = null;
    try {
      cam = map.cameraForBounds([[swLon, swLat], [neLon, neLat]], { padding: 60, maxZoom: 13 });
    } catch (_e) {}
    if (cam && cam.zoom < MIN_FIT_ZOOM) {
      map.easeTo({ center: [pct(lons, 0.5), pct(lats, 0.5)], zoom: MIN_FIT_ZOOM, duration: 800 });
    } else {
      map.fitBounds([[swLon, swLat], [neLon, neLat]], { padding: 60, duration: 800, maxZoom: 13 });
    }
  } catch (_e) {}
}

// Wire the "Fit to coverage" button once the map object is available.
document.addEventListener("DOMContentLoaded", () => {
  // Pull the active ladder order (WARD_LADDER) once the module has run, so the
  // client ranks/colours cells exactly as the server promotes them.
  fetchLadder(true);
  renderStatusPill();   // paint the live status pill on first load
  const btn = document.getElementById("fitCoverage");
  if (btn) btn.addEventListener("click", () => {
    const src = map && map.getSource("grid");
    if (!src) return;
    // refit from the current grid features
    const data = src.getData();
    fitToCoverage(data && data.features || []);
  });
});

// Build a cell's polygon ring. Uses the server-provided authoritative SW
// corner (sw_lat/sw_lon) when present, falling back to the local cellToLonLat
// projection. The NE corner is derived from the cell size in metres.
function cellPolygon(c) {
  const sz = c.cell_size ?? 300;
  let sw;
  if (typeof c.sw_lat === "number" && typeof c.sw_lon === "number") {
    sw = [c.sw_lon, c.sw_lat];
  } else {
    sw = cellToLonLat(c.cell_x, c.cell_y, sz, gridRefLat());
  }
  // metres per degree at ref-lat 43 (matches server GRID_REF_LAT)
  const mPerDegLat = (Math.PI * 6371000.0) / 180;
  const mPerDegLon = (Math.PI * 6371000.0) / 180 * Math.cos((43 * Math.PI) / 180);
  const dLat = sz / mPerDegLat, dLon = sz / mPerDegLon;
  const [lon, lat] = sw;
  return [[lon, lat], [lon + dLon, lat], [lon + dLon, lat + dLat], [lon, lat + dLat], [lon, lat]];
}

// Centre of a cell as [lon, lat] — where a co-travel dot is drawn. Same
// projection as cellPolygon so the dot lands inside its own cell.
function cellCenter(c) {
  const sz = c.cell_size ?? 300;
  let sw;
  if (typeof c.sw_lat === "number" && typeof c.sw_lon === "number") {
    sw = [c.sw_lon, c.sw_lat];
  } else {
    sw = cellToLonLat(c.cell_x, c.cell_y, sz, gridRefLat());
  }
  const mPerDegLat = (Math.PI * 6371000.0) / 180;
  const mPerDegLon = (Math.PI * 6371000.0) / 180 * Math.cos((43 * Math.PI) / 180);
  const [lon, lat] = sw;
  return [lon + (sz / mPerDegLon) / 2, lat + (sz / mPerDegLat) / 2];
}

// CO-TRAVEL is DOT evidence, not coverage (user rule 2026-10-25): the pink
// marker is the SESSION's own dot, promoted in place when the server reports
// that its packet (pkt_id == the dot's ackId) traced back to a co-travelling
// partner. There are NO synthetic cell-centre dots, so a prior session's
// co-travel leaves no pink on a fresh map. The cell keeps its true colour —
// the server already excluded the co-travel row from sample_count/rssi/heard.
// RULING 2026-11-28 (Gregory): co-travel is DOT evidence ONLY, never a cell.
// The server no longer serves pure co-travel cells at all (status-10 rung
// retired), so every served row has a real sample and fills normally; the
// isCoTravelOnly guard stays as a cheap belt for a stale server/cache.
const CO_TRAVEL_PINK = "#ff69b4";
function isCoTravelOnly(c) {
  return (c.sample_count ?? 0) === 0 && (c.co_travel_dots ?? 0) > 0;
}

async function refreshGrid(forceFull) {
  if (histViewing) return;   // don't clobber the history view while scrubbing
  // Delta sync (t_4665d77a): routine polls send ?since=<cursor> + If-None-Match
  // and upsert; the periodic FULL backstop (GRID_BACKSTOP_MS) replaces the
  // whole set — a delta can never see freshness decay or aged-out cells.
  const nowMs = Date.now();
  const isDelta = !forceFull && _gridCursor > 0 && (nowMs - _gridLastFull) < GRID_BACKSTOP_MS;
  try {
    let url = apiUrl("/grid" + buildGridQuery());
    if (isDelta) url += (url.includes("?") ? "&" : "?") + "since=" + _gridCursor;
    const pollStarted = Date.now();
    const r = await fetch(url, isDelta && _gridEtag ? { headers: { "If-None-Match": _gridEtag } } : undefined);
    if (r.status === 304) return; // unchanged: keep last-known grid, no rebuild
    let cells = await r.json();
    if (!Array.isArray(cells)) {
      // Server returned a JSON error object ({"ok":false,"error":...}) for a bad
      // filter, e.g. a stale actor id or bad size. Surface it, don't crash.
      throw new Error((cells && cells.error) || `grid ${r.status}`);
    }
    // Home-radius filter: drop cells beyond MAX_HOME_MILES of Buffalo so
    // far-flung relay outliers never reach the store, the map, the fit, or the
    // cell counter. (User rule 2026-12-30.)
    cells = cells.filter(withinHomeRadius);
    if (isDelta) {
      for (const c of cells) _gridCellsByKey.set(c.cell_x + "," + c.cell_y, c);
      _gridCursor = pollStarted; _gridEtag = r.headers.get("ETag") || null;
    } else {
      _gridCellsByKey = new Map(cells.map((c) => [c.cell_x + "," + c.cell_y, c]));
      _gridCursor = pollStarted; _gridLastFull = pollStarted; _gridEtag = null;
    }
    saveGridSync();
    cells = [..._gridCellsByKey.values()]; // render the merged set (delta) or the full set
    const _idx = new Map();
    let _size = null;
    // Co-travel-only cells are dot evidence, not coverage: keep them out of the
    // fill set and let coTravelFeatures() paint the pink dot instead.
    const fillCells = cells.filter((c) => !isCoTravelOnly(c));
    const features = fillCells.map((c) => {
      // Covered per the served ladder (server truth: ladder.py _GREEN_SET):
      // default {BIDIR,TEAL}; RX is NOT proven - keep probing.
      const _green = !!GREEN_SET[c.status];
      const _proven = cellProvenTs(c);
      _idx.set(c.cell_x + "," + c.cell_y, { green: _green, proven_ts: _proven, rank: cellRank(c.status) });
      if (_size == null && c.cell_size != null) _size = c.cell_size;
      return {
      type: "Feature",
      geometry: {
        type: "Polygon",
        coordinates: [cellPolygon(c)],
      },
      properties: {
        status: c.status, n: c.sample_count, q: c.quality ?? 0,
        t: c.last_ts ?? 0, rssi: c.max_rssi, snr: c.max_snr,
        color: cellColor(c), opacity: c.opacity ?? 0.10,
        cell_x: c.cell_x, cell_y: c.cell_y, green: _green, proven_ts: _proven,
      },
    };
    });
    // Smart ping (O5): index the loaded cells so smartCellsContext() can read the
    // real green/freshness state of the cell under us + its neighbours.
    _gridIndex = _idx;
    if (_size != null) _gridCellSize = _size;
    const src = map && map.getSource("grid");
    if (src) src.setData({ type: "FeatureCollection", features });
    // Co-travel is a SESSION-dot promotion, never a synthetic cell-centre layer
    // (user rule 2026-10-25): promote any of OUR dots the server flagged.
    promoteCoTravelDots(cells);
    // Observer-tier promotion (user model 2026-10-28): teal/yellow dots are
    // OUR OWN session dots, promoted in place by pkt_id from the cell lists.
    promoteObservedDots(cells);
    if (features.length && map && !map._fitted) {
      fitToCoverage(features);
      map._fitted = true;
    }
    $("obsCount").textContent = cells.length ? `${cells.length} cells` : "0";
    // Coverage route (t_7c7ba8be): re-plan ONCE when the first grid arrives
    // (style.load can fire before the async grid fetch completes). Guarded
    // so routine polls never re-plan under the driver's fingers.
    if (navOn && !_navPlanned) { _navPlanned = true; refreshNav(); }
  } catch (e) {
    const msg = (e && e.message) ? (String(e.message).length > 40 ? "grid error: " + String(e.message).slice(0, 40) : "grid error: " + e.message) : "grid error";
    $("srv").textContent = msg;
    $("srv").className = "err";
  }
}

// ── node markers (known mesh nodes, online/offline by Meshtastic 2h) ──
let nodePopup = null;
// This-session positions the CLIENT's own node has shared (reports + radio
// packets). Kept client-side only (not persisted) — circles distinct from the
// server-known node badges.
const clientPositions = [];
// Session-dot colours (client-side precursor to the grid cell). A new dot
// starts gray; clientDotStatus() recolours it purple (packets heard at this
// location) or cyan (ack received). Forming the confirmation family with the
// server's cell palette, but dots never take the grid-square colour.
const DOT_GRAY = "#9aa0a6";
const DOT_PURPLE = "#b388ff";
const DOT_CYAN = "#17a2b8";
const DOT_GREEN = "#1e7e34";   // server confirmed over internet (matches RX green)
const DOT_RED = "#bd2130";     // no relay or response (matches status-0 red)
const DOT_BLACK = "#000000";   // smart skip: cell already fully GREEN (covered)
const DOT_WHITE = "#ffffff";   // smart skip: channel CONGESTED (utilization gate)
const DOT_PINK  = "#ff69b4";   // smart skip: any other reason (floor/unknown/no-data)
// Observer tiers (user model 2026-10-28): a pinging client + a recon client
// confirmed each other server-side. Both moving -> YELLOW; either stationary
// (or an independent hop observer) -> TEAL. Same hues as the server StatusPalette.
const DOT_TEAL = "#0d9488";    // either party fixed / independent hop observer
const DOT_YELLOW = "#fadb14";  // both parties moving (transient pair, caution)
const DOT_LIVE = "#4169e1";   // royal blue — the continuous live-position dot
// Per-dot independent status machine. Each packet dot tracks ITS OWN status;
// later data may overwrite an earlier one (green is never downgraded).
let _dotSeq = 0;               // unique id per dot (independent tracking)
// True once a genuine session dot (poll/report/rx) exists — the dashed blue
// route line is drawn ONLY after the first real gray session dot, never off
// heard "radio" position packets (user rule 2026-09-29; see addClientPosition).
let _hasSessionDot = false;
let _clientLat = null;   // current client position (for ack/heard reports)
let _clientLon = null;
// GPS lock gate (user rule 2026-09-29): the phone's FIRST fix on a cold start
// is frequently coarse (cell-triangulated, 100s of m off) before the receiver
// locks. We must not drop a survey dot nor arm the route on an un-locked fix
// — that produced the "wildly far" early dots strung into the dashed route.
// A fix is adopted only when coords.accuracy <= GPS_MAX_ACCURACY_M and it
// holds for GPS_LOCK_FIXES consecutive fixes (stability gate, not a blind
// delay). While not locked, setLivePosition keeps the last good position and
// _surveyPing refuses to poll.
const GPS_MAX_ACCURACY_M = 80;      // metres: dismiss fixes coarser than this
const GPS_LOCK_FIXES = 3;           // consecutive in-range fixes to call it locked
let _gpsFixCount = 0;
let _gpsLocked = false;
let _clientAcc = null;    // metres of the last ACCEPTED fix, for the status pill

// Point 2 (user 2026-10-14): the client shares only PRECISE fixes. A fix whose
// accuracy exceeds GPS_MAX_ACCURACY_M is imprecise — it must be warned about and
// must NOT generate a coverage session. Pure + testable.
function isImpreciseFix(accuracyM) {
  return accuracyM != null && accuracyM > GPS_MAX_ACCURACY_M;
}
// Show/dismiss the on-screen warning (non-blocking banner within .app).
function setImpreciseWarning(show) {
  const el = document.getElementById("precWarning");
  if (el) el.style.display = show ? "block" : "none";
  if (show) clientLog("gps-imprecise", "fix too coarse — position not considered, TX held");
}
// ── Per-dot independent status machine ────────────────────────────────
// Every clientPositions dot tracks ITS OWN status by a unique `id`; later
// data may overwrite an earlier status (green is never downgraded). Colors:
//   gray   = pending  — polled location awaiting resolution (end of poll)
//   purple = rx       — a random packet received here (NEW dot, not recolor)
//   cyan   = related  — the sent positions got an ack (node relayed/responded)
//   green  = confirmed— server node heard us by RF, confirmed over internet
//   red    = none     — no ack and no server-confirm by end of poll (timeout)
//   black  = skipped covered — smart DECLINED to TX: cell already fully green
//   white  = skipped congested — smart DECLINED to TX: channel utilization gate
//   pink   = skipped other — smart DECLINED to TX: interval floor / unknown / no data
const DOT_PENDING = "pending", DOT_RX = "rx", DOT_RELATED = "related",
      DOT_CONFIRMED = "confirmed", DOT_NONE = "none",
      DOT_SKIPPED = "skipped", DOT_CONGESTED = "congested", DOT_SKIP_OTHER = "skip_other",
      DOT_OBS_TEAL = "obs_teal", DOT_OBS_YELLOW = "obs_yellow";
// Strength order for late-data overwrite: green never downgraded; a later
// cyan beats an earlier red; purple outranks a plain gray (its own event).
function _statusRank(s) {
  // Server ladder (green_top): BIDIR(green) is the TOP rung, then TEAL, then
  // YELLOW. Mirrored here so late promotions climb without ever beating green.
  return { [DOT_CONFIRMED]: 6,
           [DOT_SKIPPED]: 5, [DOT_CONGESTED]: 5, [DOT_SKIP_OTHER]: 5,
           [DOT_OBS_TEAL]: 5, [DOT_OBS_YELLOW]: 4,
           [DOT_RELATED]: 3, [DOT_RX]: 2, [DOT_NONE]: 1, [DOT_PENDING]: 0 }[s] ?? 0;
}
const DOT_COLOR = {
  [DOT_PENDING]: DOT_GRAY, [DOT_RX]: DOT_PURPLE,
  [DOT_RELATED]: DOT_CYAN, [DOT_CONFIRMED]: DOT_GREEN, [DOT_NONE]: DOT_RED,
  [DOT_SKIPPED]: DOT_BLACK, [DOT_CONGESTED]: DOT_WHITE, [DOT_SKIP_OTHER]: DOT_PINK,
  [DOT_OBS_TEAL]: DOT_TEAL, [DOT_OBS_YELLOW]: DOT_YELLOW,
};
// ── Session-dot popup content builder (v144) — pure, node-harness tested ─
const _dotWhy = {
  [DOT_PENDING]:   ["Polled",            "waiting for a relay or ack"],
  [DOT_RX]:        ["Radio packet",      "heard RF traffic at this spot"],
  [DOT_RELATED]:   ["Relayed",           "a node acknowledged / repeated it"],
  [DOT_CONFIRMED]: ["Server-confirmed",  "the server ear heard it by RF"],
  [DOT_NONE]:      ["No relay",          "no ack or relay — coverage gap"],
  [DOT_SKIPPED]:   ["Skipped · covered", "cell is already fully green"],
  [DOT_CONGESTED]: ["Skipped · busy",    "channel-utilization gate"],
  [DOT_SKIP_OTHER]:["Skipped · pacing",   "discovery / interval floor"],
  [DOT_OBS_TEAL]:  ["Observer-confirmed", "a recon pair observed each other; a node held its spot"],
  [DOT_OBS_YELLOW]:["Observer-confirmed", "a moving recon pair observed each other (caution)"],
};
const _dotSrc = { report: "position report", rx: "radio packet", radio: "heard position", skip: "smart skip", app: "app report" };
const _dotAgo = (ms) => {
  if (ms == null || ms < 0) return "just now";
  const s = Math.floor(ms / 1000);
  if (s < 60) return s + "s ago";
  if (s < 3600) return Math.floor(s / 60) + "m ago";
  if (s < 86400) return (s / 3600).toFixed(1) + "h ago";
  return Math.floor(s / 86400) + "d ago";
};
function clientDotPopupHTML(f) {
  const p = f.properties || {};
  const st = p.status || DOT_PENDING;
  const [lbl, why] = _dotWhy[st] || ["Dot", ""];
  const c = f.geometry ? f.geometry.coordinates : null;
  // Observer-tier detail (user model 2026-10-28): for a promoted teal/yellow
  // dot, show WHICH node was confirmed (actor) and WHICH node relayed the
  // ping into the recon radio (relay) — "the channel message should show what
  // node relayed the message as seen by the recon node".
  let obs = "";
  if (p.obsActor != null) {
    obs += `<br><span style="font-size:12px;opacity:.9">observed: !${(p.obsActor).toString(16).padStart(8, "0")}</span>`;
    if (p.obsRelay != null) {
      obs += `<br><span style="font-size:12px;opacity:.9">relayed via: !${(p.obsRelay).toString(16).padStart(8, "0")}</span>`;
    }
    if (p.obsHops != null) {
      obs += `<br><span style="font-size:11px;opacity:.6">hops: ${p.obsHops}</span>`;
    }
  }
  return (
    `<b>${lbl}</b> <span style="opacity:.7">· ${_dotAgo(Date.now() - (p.t || Date.now()))}</span><br>` +
    `<span style="font-size:12px;opacity:.9">${why}</span><br>` +
    `<span style="font-size:12px;opacity:.8">source: ${_dotSrc[p.src] || (p.src || "survey point")}</span>` +
    obs +
    (c ? `<br><span style="font-size:11px;opacity:.6">${c[1].toFixed(5)}, ${c[0].toFixed(5)}</span>` : "")
  );
}
// Set one dot's status (looked up by id). Never overwrite green unless the
// new status is itself green; otherwise keep the stronger of old/new.
function _setDotStatus(f, status) {
  if (!f) return false;
  const old = f.properties.status || DOT_PENDING;
  if (_statusRank(status) < _statusRank(old) && old !== DOT_CONFIRMED) return false;
  if (old === DOT_CONFIRMED && status !== DOT_CONFIRMED) return false; // green wins
  f.properties.status = status;
  f.properties.color = DOT_COLOR[status];
  return true;
}
function _commitDot(f) { if (f) commitClientDots(); }

// Recompute the dashed blue session route from the on-map dots (session + skip
// dots; heard "radio" dots are foreign positions and are excluded). Called on
// EVERY client dot: poll/rx/report via addClientPosition, and skip dots via
// addSkipDot. Skips used to bypass this, so with Smart on in a covered cell the
// line never re-drew — the "delayed / missing blue dashed line" (user 2026-10-06).
function refreshSessionPath(sourceTag) {
  const pathSrc = map && map.getSource("client-path");
  if (!pathSrc || !_hasSessionDot || clientPositions.length < 2) return;
  const route = clientPositions.filter((f) => f.properties.src !== "radio");
  if (route.length < 2) {
    if (typeof clientLog === "function")
      clientLog("route-hold", "pts=" + route.length + " via=" + (sourceTag || "report"));
    return;
  }
  pathSrc.setData({
    type: "FeatureCollection",
    features: [{
      type: "Feature",
      geometry: { type: "LineString", coordinates: route.map((f) => f.geometry.coordinates) },
      properties: {},
    }],
  });
  if (typeof clientLog === "function")
    clientLog("route-extend", "pts=" + route.length + " via=" + (sourceTag || "report"));
}

function addClientPosition(lat, lon, sourceTag) {
  if (lat == null || lon == null) return null;
  // Remember the client's own position ONLY for genuine session dots
  // (poll/report/rx, driven by the phone's GPS). A heard "radio" position
  // packet carries a FOREIGN node's coords (line ~1304: pkt.position) and must
  // never overwrite the client's own GPS position — that contamination made
  // survey poll dots appear at foreign nodes and strung them into the route
  // (user 2026-09-30: node-to-node dashed lines "not tied to a dot").
  if (sourceTag !== "radio") { _clientLat = lat; _clientLon = lon; }
  // A new dot starts GRAY (pending) and is tracked independently by its own
  // unique id. onHeard/onAck/WS-heard/timeout later set ONLY this dot's status.
  const f = {
    type: "Feature",
    geometry: { type: "Point", coordinates: [lon, lat] },
    properties: { id: ++_dotSeq, t: Date.now(), src: sourceTag || "report", status: DOT_PENDING, color: DOT_GRAY, ackId: null },
  };
  clientPositions.push(f);
  commitClientDots();
  // A genuine session dot (poll/report/rx) arms the route line. Heard "radio"
  // position packets do NOT arm it — they are no proof the client node itself
  // was there (that's the erroneous pre-session line the rule eliminates).
  if (sourceTag !== "radio") _hasSessionDot = true;
  // Connecting route line through the session points (drawn last, on top).
  // RULE (user, 2026-09-29): do NOT draw the dashed blue route until the first
  // genuine gray session dot exists. Heard "radio" position packets (from the
  // connected node AND foreign nodes) create dots before the client's own
  // poll/report/rx dot, and must never be strung together into the driven
  // route — that produced the erroneous node-to-node/Iowa lines. So the path
  // is only written once a real session dot is on the map, and it connects
  // session dots only (src !== "radio").
  const pathSrc = map && map.getSource("client-path");
  if (pathSrc) { if (typeof refreshSessionPath === "function") refreshSessionPath(sourceTag); }
  return f;
}

// Push the current clientPositions array to the map source (re-render dots).
function commitClientDots() {
  const src = map && map.getSource("client-positions");
  if (src) src.setData({ type: "FeatureCollection", features: clientPositions });
}

// Move the single royal-blue LIVE position dot to (lat, lon). Unlike
// addClientPosition this NEVER adds a breadcrumb and never extends the
// session path — it is the continuous "where am I now" marker, updated on
// GPS follow ticks / report fixes. It still records _clientLat/_clientLon so
// ack/heard postClientFlag and the survey TX engine use the latest position.
// GPS LOCK GATE (user 2026-09-29): accuracy (metres) must be <= GPS_MAX_ACCURACY_M
// and the fix must hold GPS_LOCK_FIXES times before _clientLat/_clientLon are
// advanced — a cold-start first fix is often coarse (100s of m) and must never
// seed a dot. The live dot itself moves on EVERY good-quality fix so the user
// still sees where the phone thinks it is while it converges.
function setLivePosition(lat, lon, accuracyM) {
  if (lat == null || lon == null) return;
  if (accuracyM != null && accuracyM > GPS_MAX_ACCURACY_M) return; // too coarse
  _clientAcc = accuracyM != null ? accuracyM : _clientAcc;   // status-pill readout
  _gpsFixCount = Math.min(_gpsFixCount + 1, GPS_LOCK_FIXES);
  if (_gpsFixCount >= GPS_LOCK_FIXES) _gpsLocked = true;
  if (_gpsLocked) { _clientLat = lat; _clientLon = lon; }
  const src = map && map.getSource("live-position");
  if (src) src.setData({
    type: "FeatureCollection",
    features: [{
      type: "Feature",
      geometry: { type: "Point", coordinates: [lon, lat] },
      properties: {},
    }],
  });
  // Guarded: setLivePosition is extracted and run standalone by the dot
  // regression harnesses, where the pill renderer does not exist.
  if (typeof renderStatusPill === "function") renderStatusPill();   // ±Nft / fix… segment
}

// A randomly received packet → ADD a NEW purple dot at the current client
// location at packet-receipt time. NEVER recolours existing gray dots. Two
// rx events for the same cell within RX_COALESCE_MS are one dot (timestamp
// bumped), so a burst of traffic doesn't stack hundreds of dots on one cell.
let _lastRxAt = 0, _lastRxId = 0;
const RX_COALESCE_MS = 2500;
function addRxDot(lat = _clientLat, lon = _clientLon) {
  if (lat == null || lon == null) return;
  // NEVER let a packet-supplied coordinate become the client's own live
  // position. addRxDot is called on `onHeard` with NO args (defaults to the
  // phone's locked USB position) OR explicitly with a foreign packet's coords
  // (radio.py pkt.position). In the explicit case the dot is a pure "heard"
  // display fact — it must NOT overwrite _clientLat/_clientLon (which would
  // seed the ack/heard flag report from a stale or relayed coordinate) and
  // must NOT arm the driven route (user 2026-10-11 stale-fix contamination).
  // addClientPosition only skips capture/route for sourceTag "radio".
  const explicitForeign = !(lat === _clientLat && lon === _clientLon);
  const src = explicitForeign ? "radio" : "rx";
  const now = Date.now();
  const [cx, cy] = latlonToCell(lat, lon, gridState.size, 43);
  const prev = clientPositions.find((f) => f.properties.id === _lastRxId);
  if (prev && now - _lastRxAt < RX_COALESCE_MS) {
    // Same burst: move the existing rx dot (in case we drifted) + bump stamp.
    prev.geometry.coordinates = [lon, lat];
    prev.properties.t = now;
    commitClientDots();
    return prev;
  }
  const f = addClientPosition(lat, lon, src);
  if (f) { _setDotStatus(f, DOT_RX); _lastRxId = f.properties.id; _lastRxAt = now; }
  return f;
}

// A SMART-PING SKIP dot: a coloured breadcrumb at the current position, drawn when
// Smart declined to transmit. Colour encodes WHY (so the map shows the decision):
//   black = cell already fully green (covered)   white = channel congested
//   pink  = any other skip (interval floor / unknown / no-data)
// OLDEST-COLLAPSE per (cell, colour) (Gregory 2026-11-25): each skip paints at
// its own spot, older dots of the same colour in the cell collapse into the
// newest — one survivor per cell+colour, always at the most recent position.
// Pushed directly (not via addClientPosition) so a skip never arms/extends the
// session ROUTE line — the route stays the actual TX track.
// Pure: the dot style for a skip reason. Returns {status,color} when a skip should be
// shown, else null. Only under Smart (legacy fixed-mode holds are not smart skips).
// Pure: the dot style for a decision's SKIP CLASSIFICATION (Gregory 2026-11-29
// three-way fix). Consumes d.skip — the classification the DECISION ENGINE
// returns (classifySkip, mirrors core PingDecision.classify) — never a colour
// re-derived from the reason string at paint time. "none"/"pending" => null:
// a countdown merely draining toward an imminent send paints NO "declined"
// breadcrumb (that drift was the smart-off pink-dot field report).
function skipDotStyle(skip) {
  if (skip === "covered") return { status: DOT_SKIPPED, color: DOT_BLACK, stroke: "#ffffff" };
  if (skip === "utilization") return { status: DOT_CONGESTED, color: DOT_WHITE, stroke: "#333333" };
  return null;   // "none" | "pending" — no dot
}
function addSkipDot(style, lat = _clientLat, lon = _clientLon) {
  if (!style || lat == null || lon == null) return null;
  const now = Date.now();
  const c = latlonToCell(lat, lon, gridState.size, 43);
  const cell = c[0] + "," + c[1];
  // Oldest-collapse rule (Gregory 2026-11-25, three-way): paint at the skip
  // spot, then collapse OLDER same-status dots in this cell into the new one,
  // so exactly ONE dot per cell+status remains — always at the NEWEST position
  // ("the most recent behavior"), n.skips carrying the folded claim count.
  // Replaces the 30 s move-coalesce that made one dot trail the blue pin.
  const doomed = clientPositions.filter((f) => f.properties.src === "skip" &&
    f.properties.status === style.status &&
    (f.properties.skipCell || (function(){ const k = latlonToCell(f.geometry.coordinates[1], f.geometry.coordinates[0], gridState.size, 43); return k[0] + "," + k[1]; })()) === cell);
  let claims = doomed.reduce((a, f) => a + (f.properties.skips || 1), 0);
  if (doomed.length) {
    const ids = new Set(doomed.map((f) => f.properties.id));
    for (let i = clientPositions.length - 1; i >= 0; i--)
      if (ids.has(clientPositions[i].properties.id)) clientPositions.splice(i, 1);
  }
  const f = {
    type: "Feature",
    geometry: { type: "Point", coordinates: [lon, lat] },
    properties: { id: ++_dotSeq, t: now, src: "skip", status: style.status, color: style.color, stroke: style.stroke, ackId: null, skips: 1 + claims, skipCell: cell },
  };
  clientPositions.push(f);
  commitClientDots();
  _hasSessionDot = true;   // arm + redraw the dashed route on a skip (see refreshSessionPath)
  if (typeof refreshSessionPath === "function") refreshSessionPath("skip");
  return f;
}

// An ack for a sent want_ack positions packet → mark THE dot that sent it cyan
// (related). onAck gives requestId; we recorded it on the dot when sending.
function markDotAcked(requestId) {
  let hit = null;
  for (const f of clientPositions) {
    if (f.properties.ackId === requestId && f.properties.status !== DOT_CONFIRMED) { hit = f; break; }
  }
  // Fallback: if the id didn't stick, confirm the most recent pending dot.
  if (!hit) {
    for (let i = clientPositions.length - 1; i >= 0; i--) {
      const f = clientPositions[i];
      if (f.properties.status === DOT_PENDING) { hit = f; break; }
    }
  }
  if (hit && _setDotStatus(hit, DOT_RELATED)) commitClientDots();
  // Return the dot so the ack report can be filed at the dot's OWN cell —
  // the client may already have driven into the next cell when the ack lands
  // (user 2026-11-01: a cyan poll dot never led to a cyan cell
  // because postClientFlag reported the live position, which had moved north).
  return hit;
}

// An ack receipt is its OWN dot fact at the position where the client was when
// it observed the ack (user 2026-10-14: "position where a client received an
// ack is valuable data to grow the map"). Because it is tied to a SEND (a
// want_ack), it proves the earlier dot -> BOTH that dot (via markDotAcked) and
// this new ack dot promote to cyan/related. Coalesced like rx dots so a burst
// of acks doesn't stack hundreds of dots on one cell. GPS-LOCK GATE: only a
// locked fix is a trustworthy ack position; coarse fixes never seed the dot.
let _lastAckAt = 0, _lastAckId = 0;
const ACK_COALESCE_MS = 2500;
function addAckDot(lat = _clientLat, lon = _clientLon, requestId) {
  if (lat == null || lon == null) return null;
  if (!_gpsLocked) return null;              // GPS floor: never seed from coarse fix
  const now = Date.now();
  // Same burst: reuse the previous ack dot (move + bump stamp) instead of stacking.
  const prev = clientPositions.find((d) => d.properties.id === _lastAckId);
  if (prev && now - _lastAckAt < ACK_COALESCE_MS) {
    prev.geometry.coordinates = [lon, lat];
    prev.properties.t = now;
    if (requestId != null && prev.properties.ackId == null) prev.properties.ackId = requestId;
    if (prev.properties.status !== DOT_CONFIRMED) _setDotStatus(prev, DOT_RELATED);
    commitClientDots();
    _lastAckAt = now;
    return prev;
  }
  const f = addClientPosition(lat, lon, "ack");
  if (!f) return null;
  // tag with the requestId so a later server-ack (pkt_id match) can green it
  if (requestId != null) f.properties.ackId = requestId;
  _setDotStatus(f, DOT_RELATED);
  _lastAckId = f.properties.id; _lastAckAt = now;
  commitClientDots();
  return f;
}

// Server node heard our RF transmission and relays it over the internet (the
// WS "heard" event carries obs.actor_node == our myNodeNum). That is the
// "server confirmed over internet" → green for the matching pending dot(s).
//
// Gate: only a genuine server RF receipt (src="rf") counts as confirmation.
// The server echoes EVERY observation over the WS — including the client's OWN
// /api/report (src="app", actor=our node). Without this gate, a dot would turn
// green from its own report echo with no RF proof, which is why a green dot
// could sit in a purple (unconfirmed) cell and never flip: the cell only goes
// green (RX/BIDIR) when the server actually heard RF there, but the self-echo
// greened the dot regardless.
function isServerRfConfirm(obs) {
  return !!obs && obs.src === "rf";
}

function _dotCellMatches(f, obsLat, obsLon) {
  if (obsLat == null || obsLon == null) return true;
  const [flon, flat] = f.geometry.coordinates;
  const [fx, fy] = latlonToCell(flat, flon, gridState.size, 43);
  const [ox, oy] = latlonToCell(obsLat, obsLon, gridState.size, 43);
  return fx === ox && fy === oy;
}
// Mark the dot(s) this server RF confirmation applies to. When the obs carries
// the mesh packet id (pkt_id == the dot's ackId) we green ONLY that exact dot —
// critical so a delayed confirmation greens the dot that produced the packet,
// not some later dot that happens to be in the same cell. Legacy events without
// a pkt_id fall back to the cell match.
function markDotServerConfirmed(actorNodeNum, obsLat, obsLon, pktId) {
  const pid = (pktId == null || pktId === 0) ? null : (Number(pktId) >>> 0);
  let changed = false;
  for (const f of clientPositions) {
    const p = f.properties;
    if (p.status === DOT_CONFIRMED) continue;            // already green
    if (pid != null) {
      if (p.ackId == null || (Number(p.ackId) >>> 0) !== pid) continue;
    } else if (!_dotCellMatches(f, obsLat, obsLon)) {
      continue;                                          // not at the heard cell
    }
    if (_setDotStatus(f, DOT_CONFIRMED)) changed = true;
  }
  if (changed) commitClientDots();
}

// CO-TRAVEL is DOT evidence, not coverage (user rule 2026-10-25): the pink
// marker is the SESSION's own dot, promoted in place when the server reports
// that its packet (pkt_id == the dot's ackId) traced back to a co-travelling
// partner. There are NO synthetic cell-centre dots, so a prior session's
// co-travel leaves no pink on a fresh map. The cell keeps its true colour —
// the server already excluded the co-travel row from sample_count/rssi/heard.
function markDotCoTravel(pktId) {
  const pid = (pktId == null || pktId === 0) ? null : (Number(pktId) >>> 0);
  if (pid == null) return;
  let changed = false;
  for (const f of clientPositions) {
    const p = f.properties;
    if (p.status === DOT_SKIP_OTHER || p.status === DOT_CONFIRMED) continue;
    if (p.ackId == null || (Number(p.ackId) >>> 0) !== pid) continue;
    if (_setDotStatus(f, DOT_SKIP_OTHER)) changed = true;
  }
  if (changed) commitClientDots();
}

// Cell-based co-travel match: is this session dot inside the given grid cell
// (cell_x/cell_y)? Only the CLIENT's own dots are ever considered — foreign
// "radio"/heard dots never live in clientPositions.
function _dotCellMatchesCoord(f, c) {
  if (!f || !f.geometry || !f.geometry.coordinates) return false;
  const [flon, flat] = f.geometry.coordinates;
  const sz = c.cell_size ?? (_gridCellSize ?? 300);
  const [fx, fy] = latlonToCell(flat, flon, sz, 43);
  return fx === c.cell_x && fy === c.cell_y;
}

// ── Observer-tier promotion (user model 2026-10-28) ──────────────────────
// A teal/yellow dot is the SESSION's OWN dot, promoted in place when the
// server reports that its packet (dot.ackId == pkt_id) was confirmed by a
// paired client + recon client. The server serves per-cell obs_teal_pkts /
// obs_yellow_pkts (mirror of co_travel_pkts) + obs_promotions detail (actor,
// relay node as seen by the recon node, hops) for the dot popup. There are
// NO synthetic cell-centre dots.
function markDotObserved(pktId, status) {
  const pid = (pktId == null || pktId === 0) ? null : (Number(pktId) >>> 0);
  if (pid == null) return false;
  let changed = false;
  for (const f of clientPositions) {
    const p = f.properties;
    if (p.status === DOT_CONFIRMED || p.status === DOT_OBS_TEAL || p.status === DOT_OBS_YELLOW) continue;
    if (p.ackId == null || (Number(p.ackId) >>> 0) !== pid) continue;
    if (_setDotStatus(f, status)) changed = true;
  }
  if (changed) commitClientDots();
  return changed;
}

// Promote every session dot the grid says was observer-confirmed to
// teal/yellow, and attach the popup detail (actor/relay/hops) to the dot.
function promoteObservedDots(cells) {
  if (!Array.isArray(cells)) return;
  for (const c of cells) {
    const teal = c.obs_teal_pkts, yellow = c.obs_yellow_pkts;
    if (Array.isArray(teal)) for (const p of teal) markDotObserved(p, DOT_OBS_TEAL);
    if (Array.isArray(yellow)) for (const p of yellow) markDotObserved(p, DOT_OBS_YELLOW);
    // Popup detail: which node was observed (actor) and which node relayed the
    // ping into the recon radio (relay) — "the channel message should show
    // what node relayed the message as seen by the recon node" (2026-10-28).
    const promos = c.obs_promotions;
    if (!Array.isArray(promos)) continue;
    for (const pr of promos) {
      const pid = (pr.pkt_id == null || pr.pkt_id === 0) ? null : (Number(pr.pkt_id) >>> 0);
      if (pid == null) continue;
      for (const f of clientPositions) {
        const p = f.properties;
        if (p.ackId == null || (Number(p.ackId) >>> 0) !== pid) continue;
        if (pr.actor_node != null) p.obsActor = Number(pr.actor_node) >>> 0;
        if (pr.relay_node != null) p.obsRelay = Number(pr.relay_node) >>> 0;
        if (pr.hops != null) p.obsHops = pr.hops;
      }
    }
  }
}

// Promote every session dot the grid says was co-travel. Runs on each grid
// refresh so late co-travel discovery still turns the right dots pink.
function promoteCoTravelDots(cells) {
  if (!Array.isArray(cells)) return;
  for (const c of cells) {
    const pkts = c.co_travel_pkts;
    if (pkts && pkts.length) {
      for (const p of pkts) markDotCoTravel(p);
    }
    // CELL-BASED promotion (user 2026-10-25): when the server flags this cell
    // as co-travel, EVERY session dot currently in it goes pink too — not just
    // the pkt-id matched ones. A co-traveling pair shares the whole route, so
    // the dots the node placed while travelling together are all co-travel
    // evidence; only its own dots (clientPositions) are painted, never foreign.
    if (c.co_travel) {
      let changed = false;
      for (const f of clientPositions) {
        const p = f.properties;
        if (p.status === DOT_SKIP_OTHER || p.status === DOT_CONFIRMED) continue;
        if (!_dotCellMatchesCoord(f, c)) continue;
        if (_setDotStatus(f, DOT_SKIP_OTHER)) changed = true;
      }
      if (changed) commitClientDots();
    }
  }
  // POPUP NOTICE: when we just pinked a dot for co-travel, surface a one-time
  // notification so the driver learns "you're traveling with a partner" even
  // without staring at the map. Throttled — never spams every 20s grid refresh.
  // Guarded so the isolate-unit extraction (which pulls promoteCoTravelDots but
  // not the popup helpers) still runs.
  if (typeof CO_TRAVEL_POPUP_MS !== "undefined"
      && typeof showCoTravelPopup === "function") {
    const co = cells.find((c) => Array.isArray(c.co_travel_pkts) && c.co_travel_pkts.length);
    if (co) {
      const now = Date.now();
      if (now - (_lastCoTravelPopupAt || 0) >= CO_TRAVEL_POPUP_MS) {
        _lastCoTravelPopupAt = now;
        const dot = clientPositions.find((f) =>
          Array.isArray(co.co_travel_pkts) &&
          co.co_travel_pkts.some((p) => (f.properties.ackId != null && (Number(f.properties.ackId) >>> 0) === p)));
        showCoTravelPopup(co, dot);
      }
    }
  }
}
const CO_TRAVEL_POPUP_MS = 60000;   // at most one popup per minute
let _lastCoTravelPopupAt = 0;
function showCoTravelPopup(cell, dot) {
  if (!map || typeof maplibregl === "undefined") return;
  const lngLat = (dot && dot.geometry && dot.geometry.coordinates)
    ? new maplibregl.LngLat(dot.geometry.coordinates[0], dot.geometry.coordinates[1])
    : (() => { const c = cellCenter(cell); return new maplibregl.LngLat(c[0], c[1]); })();
  const pop = new maplibregl.Popup({ closeButton: true, offset: [0, -10], maxWidth: "260px" })
    .setLngLat(lngLat)
    .setHTML(`<div style="color:#111;font-family:inherit">
        <b style="color:#d81b60">🧪 Possible co-travel</b>
        <div style="font-size:12px;margin-top:4px">A node you're traveling with is right near you &mdash; dots here are marked pink, not coverage.</div>
      </div>`)
    .addTo(map);
  setTimeout(() => { try { pop.remove(); } catch (_e) {} }, 8000);
}

// End-of-poll timeout: any still-pending dot whose poll cycle has elapsed with
// no ack and no server confirm becomes red (no relay or response). Late data
// can still overwrite it later (green/cyan win via _setDotStatus).
//
// Cell parity (user model 2026-10-11): when a dot is reaped (turns red), POST
// it to /api/report (no client flags) so the SERVER records the event too —
// classify() maps "no flags, no RF" to DROP, so the cell shows the red the
// user sees (cell = top recorded dot, no more invisible red).
function postTimeoutReport(f) {
  const coords = f && f.geometry && f.geometry.coordinates;
  if (!coords) return;
  // A reaped "radio" dot is a FOREIGN node's position (node telemetry), never
  // a failed poll at the client's location — must NOT be recorded as a DROP
  // at the foreign coords (user rule 2026-10-24). Guard here too so no
  // lingering radio dot can poison a cell, even if one predates the fix.
  if (f.properties && f.properties.src === "radio") return;
  const lon = coords[0], lat = coords[1];
  if (lat == null || lon == null) return;
  if (!_gpsLocked) return;            // GPS floor: never report an un-locked fix
  const body = { lat, lon, src: "app", app_id: reportAppId(),
                 actor_node: (radioClient && radioClient.myNodeNum) || 0,
                 rssi: null, note: "poll-timeout" };
  fetch(apiUrl("/report"), { method: "POST", headers: apiHeaders(), body: JSON.stringify(body) })
    .catch(() => {});
}

// ── v2 GUID registration (board t_db1a19b3, Gregory 2026-11-28) ──────────
// The INTERNET half of the v2 contract: minted guid + coords are POSTed to
// /api/dots (a `kind:"guid"` row the server's GuidRegistry picks up; dot_id
// keeps the legacy shape `guid:<guid>` so an idempotent replay never double-
// registers). On air ONLY `2|<guid>` ever rides — this POST is the sole place
// the join leaves the device. Offline failure is silent: the guid row resends
// with the next ping's registration only while it stays un-acked; an
// unresolved guid at the server paints nothing (fail-closed, never a wrong
// position). Never throws — survey sends must not depend on registration.
const _guidRegs = new Map();   // guid -> {lat, lon, ts} (bounded below)
function registerSurveyGuid(guid, lat, lon) {
  try {
    _guidRegs.set(guid, { lat, lon, ts: Date.now() });
    if (_guidRegs.size > 400) {   // bound memory on long drives (oldest out)
      const oldest = _guidRegs.keys().next().value;
      _guidRegs.delete(oldest);
    }
    const dots = [];
    for (const [g, v] of _guidRegs) {
      dots.push({ dot_id: "guid:" + g, kind: "guid", ts: v.ts,
                  lat: v.lat, lon: v.lon, guid: g });
    }
    fetch(apiUrl("/dots"), { method: "POST", headers: apiHeaders(),
                             body: JSON.stringify({ dots }) })
      .then((r) => r.ok ? r.json() : null)
      .then((j) => {
        // Drop acked rows from the resend set; failures simply ride next time.
        if (j && Array.isArray(j.acked)) for (const id of j.acked) _guidRegs.delete(String(id).slice(5));
      })
      .catch(() => {});
  } catch (e) { try { clientLog && clientLog("guid-reg-err", String(e && e.message || e)); } catch {} }
}
function reapPendingDots(nowMs = Date.now(), pollMs = survey.intervalMs, graceMs = 8000) {
  let changed = false;
  for (const f of clientPositions) {
    const p = f.properties;
    if (p.status !== DOT_PENDING) continue;
    if (nowMs - p.t >= pollMs + graceMs) {
      if (_setDotStatus(f, DOT_NONE)) {
        changed = true;
        postTimeoutReport(f);       // record the red on the server too
      }
    }
  }
  if (changed) commitClientDots();
}
// Meshtastic Android app node color: golden-angle hash of node ID gives each
// node a distinct hue. Online = vivid saturation (60%), offline = muted (25%).
// Returns a hex #rrggbb color suitable for CSS background.
function nodeBadgeColor(nodeNum, online) {
  const n = (Number(nodeNum) || 0) >>> 0;
  // Golden angle ≈ 137.508° — yields maximally distinct hues for any node set
  const hue = ((n * 137.508) % 360 + 360) % 360;
  const sat = online ? 60 : 25;   // 0..100
  const light = online ? 42 : 38;  // 0..100
  // HSL → RGB (no need for Math.round on small palette)
  const s = sat / 100, l = light / 100;
  const c = (1 - Math.abs(2 * l - 1)) * s;
  const x = c * (1 - Math.abs(((hue / 60) % 2) - 1));
  const m = l - c / 2;
  let r = 0, g = 0, b = 0;
  const h = hue / 60;
  if (h < 1) [r, g, b] = [c, x, 0];
  else if (h < 2) [r, g, b] = [x, c, 0];
  else if (h < 3) [r, g, b] = [0, c, x];
  else if (h < 4) [r, g, b] = [0, x, c];
  else if (h < 5) [r, g, b] = [x, 0, c];
  else [r, g, b] = [c, 0, x];
  const to = (v) => Math.round((v + m) * 255).toString(16).padStart(2, "0");
  return `#${to(r)}${to(g)}${to(b)}`;
}

// Radio-heard FOREIGN node positions update badges rather than place dots
// (user rule 2026-10-24). Cap repaints so a burst of position packets from
// the mesh can't hammer /api/nodes; the existing 30s poll keeps badges fresh.
let _lastNodeRefreshThrottle = 0;
const NODE_REFRESH_MIN_MS = 5000;   // min gap between radio-triggered repaints
function refreshNodesThrottled() {
  const now = Date.now();
  if (now - _lastNodeRefreshThrottle < NODE_REFRESH_MIN_MS) return;
  _lastNodeRefreshThrottle = now;
  refreshNodes();
}

// ── Node summarization (count) ────────────────────────────────────────────
// Mirrors Meshtastic-Android NodeLayers.kt source clustering
// (clusterRadius=50, clusterMinPoints=10, clusterMaxZoom=20) and Apple's
// ClusterBadge count badge. Node badges are HTML maplibregl.Marker elements,
// so MapLibre's built-in GeoJSON source clustering does not apply — grouping
// is done here, client-side, before marker creation. Nodes at EXACTLY the
// same coordinates always stack into one coincident cluster (like Android's
// stackCoincident / the official web client's groupByIdenticalCoords), even
// below min-points and above max-zoom; distance clusters need >= min-points.
const NODE_CLUSTER_RADIUS = 50;    // px, NodeLayers.CLUSTER_RADIUS
const NODE_CLUSTER_MIN_POINTS = 10; // NodeLayers.CLUSTER_MIN_POINTS
const NODE_CLUSTER_MAX_ZOOM = 20;   // NodeLayers.CLUSTER_MAX_ZOOM

function formatClusterCount(n) {
  // point_count_abbreviated semantics: 999 -> "999", 1200 -> "1.2k"
  if (n < 1000) return String(n);
  return (n / 1000).toFixed(1).replace(/\.0$/, "") + "k";
}

// Pure grouping: nodes (positioned only) + a lon/lat -> pixel projector +
// zoom -> [{kind:"cluster"|"single", members, lat, lon, count, coincident}].
// Cluster representative = centroid of its members.
function clusterNodes(nodes, project, zoom, opts) {
  const radius = (opts && opts.radius != null) ? opts.radius : NODE_CLUSTER_RADIUS;
  const minPoints = (opts && opts.minPoints != null) ? opts.minPoints : NODE_CLUSTER_MIN_POINTS;
  const maxZoom = (opts && opts.maxZoom != null) ? opts.maxZoom : NODE_CLUSTER_MAX_ZOOM;
  const positioned = (nodes || []).filter(n => n && n.last_lat != null && n.last_lon != null);
  const groups = [];
  // 1. Exact-coordinate stacking (always, regardless of zoom/min-points).
  const byCoord = new Map();
  const rest = [];
  for (const n of positioned) {
    const key = n.last_lat + "," + n.last_lon;
    if (byCoord.has(key)) byCoord.get(key).push(n);
    else byCoord.set(key, [n]);
  }
  for (const members of byCoord.values()) {
    if (members.length > 1) {
      groups.push({ kind: "cluster", members, lat: members[0].last_lat, lon: members[0].last_lon, count: members.length, coincident: true });
    } else {
      rest.push(members[0]);
    }
  }
  // 2. Distance clustering below max-zoom: Supercluster seed-star semantics.
  //    Walk nodes in id order; each unprocessed node is a seed that gathers
  //    only its own unprocessed neighbours within `radius` px. If seed +
  //    gathered >= minPoints they form ONE cluster (badge at the centroid)
  //    and are consumed — consumed nodes never seed or join again, so
  //    membership is "neighbours of a seed", never transitive chaining
  //    (single-linkage would chain a whole corridor into one badge).
  //    Spatial buckets (cell = radius, 3x3 probe) keep it O(n) for a busy
  //    mesh instead of O(n^2) pairwise scans.
  if (zoom >= maxZoom) {
    for (const n of rest) groups.push({ kind: "single", members: [n], lat: n.last_lat, lon: n.last_lon, count: 1, coincident: false });
    return groups;
  }
  const sorted = [...rest].sort((a, b) => (a.node_num ?? 0) - (b.node_num ?? 0));
  const pts = sorted.map(n => ({ n, x: project(n.last_lon, n.last_lat).x, y: project(n.last_lon, n.last_lat).y }));
  const buckets = new Map();
  pts.forEach((p, i) => {
    const key = Math.floor(p.x / radius) + "," + Math.floor(p.y / radius);
    if (!buckets.has(key)) buckets.set(key, []);
    buckets.get(key).push(i);
  });
  const processed = new Array(pts.length).fill(false);
  for (let i = 0; i < pts.length; i++) {
    if (processed[i]) continue;
    processed[i] = true;
    const cx = Math.floor(pts[i].x / radius), cy = Math.floor(pts[i].y / radius);
    const gathered = [];
    for (let gx = cx - 1; gx <= cx + 1; gx++) for (let gy = cy - 1; gy <= cy + 1; gy++) {
      for (const j of buckets.get(gx + "," + gy) || []) {
        if (j === i || processed[j]) continue;
        const dx = pts[i].x - pts[j].x, dy = pts[i].y - pts[j].y;
        if (dx * dx + dy * dy <= radius * radius) gathered.push(j);
      }
    }
    if (1 + gathered.length >= minPoints) {
      const members = [pts[i].n, ...gathered.map(j => pts[j].n)];
      for (const j of gathered) processed[j] = true;
      const lat = members.reduce((s, m) => s + m.last_lat, 0) / members.length;
      const lon = members.reduce((s, m) => s + m.last_lon, 0) / members.length;
      groups.push({ kind: "cluster", members, lat, lon, count: members.length, coincident: false });
    } else {
      groups.push({ kind: "single", members: [pts[i].n], lat: pts[i].n.last_lat, lon: pts[i].n.last_lon, count: 1, coincident: false });
    }
  }
  return groups;
}

// Single-node popup (details + traceroute) — shared by single badges and
// cluster member-list picks.
function openNodePopup(n) {
  highlightNodeCoverage(n.node_num);
  const online = !!n.online;
  const numHex = "0x" + Number(n.node_num).toString(16).padStart(8, "0");
  const shownAge = (n.pos_age_s != null ? n.pos_age_s : n.age_s);
  const age = shownAge != null ? (shownAge < 60 ? `${shownAge}s` : shownAge < 3600 ? `${Math.floor(shownAge / 60)}m` : `${(shownAge / 3600).toFixed(1)}h`) : "—";
  const ageLabel = n.pos_age_s != null ? "last position" : "last heard";
  const status = online ? '<span class="ok">● online</span>' : '<span class="err">● offline</span>';
  const name = (n.long_name || "").trim() || numHex;
  const shortName = (n.short_name || "").trim();
  const marker = new maplibregl.Popup({ closeButton: true, offset: [0, -8], maxWidth: "260px" })
    .setLngLat([n.last_lon, n.last_lat])
    .setHTML(`
      <div style="line-height:1.5">
        <b>${escapeHtml(name)}</b> ${shortName ? '<span style="opacity:.7">(' + escapeHtml(shortName) + ')</span>' : ""}<br>
        <span style="font-size:11px;opacity:.7">${numHex}</span>
        <div style="margin:4px 0">${status} · ${ageLabel} ${age} ago</div>
        <button id="popTraceroute" data-num="${n.node_num}" style="width:100%;padding:6px;border:0;border-radius:6px;background:#1d7f4f;color:#fff;cursor:pointer;font-size:13px">🔍 Traceroute</button>
        <div id="popTraceMsg" style="font-size:11px;margin-top:4px;min-height:1em"></div>
      </div>
    `)
    .addTo(map);
  setTimeout(() => {
    const btn = document.getElementById("popTraceroute");
    if (btn) btn.onclick = () => runTraceroute(n.node_num, numHex);
  }, 0);
}

// Cluster member list (Android ClusterMembersDialog / Apple coincident-stack
// picker): names come from the already-fetched members — no second lookup.
function openClusterMembers(members, lat, lon) {
  const items = members.map((m, i) => {
    const numHex = "0x" + Number(m.node_num).toString(16).padStart(8, "0");
    const label = (m.long_name || "").trim() || (m.short_name || "").trim() || numHex;
    return `<button data-idx="${i}" style="display:block;width:100%;text-align:left;padding:5px 6px;border:0;border-radius:6px;background:transparent;cursor:pointer;font-size:13px">${escapeHtml(label)} <span style="opacity:.6;font-size:11px">${numHex}${m.online ? "" : " · offline"}</span></button>`;
  }).join("");
  new maplibregl.Popup({ closeButton: true, offset: [0, -8], maxWidth: "260px" })
    .setLngLat([lon, lat])
    .setHTML(`<div style="line-height:1.4"><b>${members.length} nodes</b><div style="max-height:240px;overflow:auto;margin-top:4px">${items}</div></div>`)
    .addTo(map);
  setTimeout(() => {
    document.querySelectorAll("[data-idx]").forEach(btn => {
      btn.onclick = () => openNodePopup(members[Number(btn.dataset.idx)]);
    });
  }, 0);
}

function renderNodeMarkers(nodes) {
  if (!map) return;
  map._lastNodes = nodes;
  if (map._nodeMarkers) map._nodeMarkers.forEach(m => m.remove());
  map._nodeMarkers = [];
  const groups = clusterNodes(nodes, (lon, lat) => map.project([lon, lat]), map.getZoom());
  for (const g of groups) {
    if (g.kind === "cluster") {
      const el = document.createElement("div");
      el.className = "node-badge node-cluster";
      el.style.cssText = `background:#2563eb;opacity:1;border-radius:50%;padding:6px 8px;font-size:12px;font-weight:700;color:#fff;white-space:nowrap;cursor:pointer;box-shadow:0 1px 3px rgba(0,0,0,.4);border:2px solid rgba(255,255,255,.9);line-height:1.3;min-width:22px;text-align:center;`;
      el.textContent = formatClusterCount(g.count);
      el.title = `${g.count} nodes`;
      el.addEventListener("click", (e) => {
        e.stopPropagation();
        // Coincident clusters can never split by zoom; at max-zoom neither
        // can distance clusters — list members instead (Android behavior).
        if (g.coincident || map.getZoom() >= NODE_CLUSTER_MAX_ZOOM) {
          openClusterMembers(g.members, g.lat, g.lon);
        } else {
          map.easeTo({ center: [g.lon, g.lat], zoom: Math.min(map.getZoom() + 2, NODE_CLUSTER_MAX_ZOOM) });
        }
      });
      map._nodeMarkers.push(new maplibregl.Marker({ element: el, anchor: "center" }).setLngLat([g.lon, g.lat]).addTo(map));
      continue;
    }
    const n = g.members[0];
    const short = (n.short_name || "").trim() || (n.long_name || "").trim().split(" ")[0] || n.node_num.toString(16).slice(-4);
    const online = !!n.online;
    const bg = nodeBadgeColor(n.node_num, online);
    const opacity = online ? 1 : 0.6;
    const numHex = "0x" + Number(n.node_num).toString(16).padStart(8, "0");
    const el = document.createElement("div");
    el.className = "node-badge";
    el.style.cssText = `background:${bg};opacity:${opacity};border-radius:10px;padding:2px 7px;font-size:10px;font-weight:700;color:#fff;white-space:nowrap;cursor:pointer;box-shadow:0 1px 3px rgba(0,0,0,.4);border:1.5px solid rgba(255,255,255,.9);line-height:1.3;`;
    el.textContent = short;
    el.title = (n.long_name || "") + " · " + numHex;
    el.addEventListener("click", (e) => { e.stopPropagation(); openNodePopup(n); });
    map._nodeMarkers.push(new maplibregl.Marker({ element: el, anchor: "center" }).setLngLat([n.last_lon, n.last_lat]).addTo(map));
  }
  $("nodeCount").textContent = `${nodes.length} nodes`;
}

async function refreshNodes() {
  try {
    const r = await fetch(apiUrl("/nodes"));
    const nodes = await r.json();
    renderNodeMarkers(nodes);
  } catch (e) {
    $("nodeCount").textContent = "node err";
  }
}

async function runTraceroute(nodeNum, numHex) {
  const msg = document.getElementById("popTraceMsg");
  if (!msg) return;
  msg.textContent = "tracerouting…";
  msg.className = "wait";
  try {
    const r = await fetch(apiUrl("/traceroute?node=" + nodeNum), { headers: apiHeaders() });
    const j = await r.json();
    if (j.ok) {
      const route = (j.route || []).map((n) => "0x" + Number(n).toString(16).padStart(8, "0").slice(-8));
      const snr = j.route_snr || [];
      const path = (route.length ? route.join(" → ") + " → " : "") + numHex;
      const snrLine = snr.length ? ` · ${snr.map((s) => (typeof s === "number" && s > -128 ? s.toFixed(1) + "dB" : "?")).join(" / ")}` : "";
      msg.innerHTML = `✔ route: ${escapeHtml(path)}${escapeHtml(snrLine)}`;
      msg.className = "ok";
    } else if (j.error === "cooldown") {
      msg.textContent = `⏳ cooldown: wait ~${j.wait_s || 30}s (Meshtastic)`;
      msg.className = "wait";
    } else if (j.error === "in_progress") {
      msg.textContent = "traceroute already in progress";
      msg.className = "wait";
    } else if (j.error === "self") {
      msg.textContent = "this is your own node";
      msg.className = "wait";
    } else {
      msg.textContent = (j.message || j.error || "traceroute failed") + (j.error === "no_radio" ? " (no radio connected)" : "");
      msg.className = "err";
    }
  } catch (e) {
    msg.textContent = "traceroute error";
    msg.className = "err";
  }
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

// ── live WebSocket ────────────────────────────────────────────────────
let ws = null;
let wsRetries = 0;
let wsLastMsg = Date.now();
let wsStaleTimer = null;
const WS_MAX_BACKOFF_S = 30;

function wsBackoffMs() {
  // exponential backoff with jitter: 1s, 2s, 4s, ... cap 30s, ±33%
  const base = Math.min(WS_MAX_BACKOFF_S * 1000, 1000 * Math.pow(2, wsRetries));
  return Math.round(base * (0.67 + Math.random() * 0.66));
}

function connectWs() {
  try {
    // P6: ask for batched live events. Old/cached clients never send this and
    // keep receiving one frame per event, so the format change is opt-in.
    const _wsUrl = WS_URL + (WS_URL.includes("?") ? "&" : "?") + "batch=1";
    ws = new WebSocket(_wsUrl);
  } catch (e) {
    $("ws").textContent = "unsupported";
    $("ws").className = "err";
    return;
  }
  ws.onopen = () => {
    wsRetries = 0;
    wsLastMsg = Date.now();
    fetchLadder(true); // socket (re)connect: force ladder refetch, bypassing TTL
    $("ws").textContent = "live";
    $("ws").className = "ok";
    // force-reconnect if we go silent (dead connection) beyond ~2.5 heartbeats
    clearTimeout(wsStaleTimer);
    wsStaleTimer = setTimeout(() => {
      if (ws && ws.readyState === WebSocket.OPEN) {
        $("ws").textContent = "stale — reconnecting";
        $("ws").className = "wait";
        try { ws.close(); } catch (e) {}
      }
      connectWs();
    }, 75000);
  };
  ws.onmessage = (m) => {
    wsLastMsg = Date.now();
    let ev;
    try { ev = JSON.parse(m.data); } catch (e) { return; }
    // P6: batched live events arrive as ONE frame {type:"batch", events:[...]}.
    // Only clients that opt in with ?batch=1 receive this shape, so an already
    // open tab (or a cached older client) keeps getting per-event frames.
    if (ev && ev.type === "batch") {
      for (const e of (ev.events || [])) handleLiveEvent(e);
      return;
    }
    handleLiveEvent(ev);
  };
  function handleLiveEvent(ev) {
    try {
      if (ev.type === "heard") {
        refreshGrid();
        // Server confirmed over internet: when the server RF ear heard a packet
        // from OUR radio node (actor == myNodeNum), that is the "server
        // confirmed" signal → mark the matching pending dot green.
        const obs = ev.obs || {};
        const me = radioClient && radioClient.myNodeNum;
        if (isServerRfConfirm(obs) && me && obs.actor_node != null &&
            ((Number(obs.actor_node) >>> 0) === (Number(me) >>> 0))) {
          markDotServerConfirmed(obs.actor_node, obs.lat, obs.lon, obs.pkt_id);
        }
        // Recon/observer confirm: a DIFFERENT node relayed that it heard OUR
        // ping on the Wardriving channel — our dot is confirmed to exist (the
        // cell the server promotes to teal/yellow for all). Mark our matching
        // pending dot green (same "confirmed" rung; the cell tier is served).
        if (me && obs.actor_node != null &&
            ((Number(obs.actor_node) >>> 0) === (Number(me) >>> 0)) &&
            obs.listener_node != null &&
            ((Number(obs.listener_node) >>> 0) !== (Number(me) >>> 0)) &&
            (obs.observer_role === "recon" || obs.observer_role === "observer" ||
             obs.src === "obs")) {
          markDotServerConfirmed(obs.actor_node, obs.lat, obs.lon, obs.pkt_id);
        }
      }
      if (ev.type === "server_ack") {
        refreshGrid();
        // Unofficial server ACK: the server's RF ear affirmed a report of ours
        // (green-forming tapback). That proves the route to the server is
        // stable → green the exact producing dot(s) by pkt_id (== our ackId).
        const obs = ev.obs || {};
        const me = radioClient && radioClient.myNodeNum;
        if (me && obs.actor_node != null && obs.listener_node != null &&
            ((Number(obs.actor_node) >>> 0) === (Number(me) >>> 0))) {
          markDotServerConfirmed(obs.actor_node, obs.lat, obs.lon, obs.pkt_id);
        }
      }
      if (ev.type === "tapback_direction") {
        // The SERVER chose the glyph (✅ first report greening a cell / 👍
        // subsequent). The observer is only the TRANSMITTER — it never chooses.
        const wardCh = (radioClient && radioClient.channelIndexByName)
          ? radioClient.channelIndexByName("Wardriving") : null;
        if (radioClient && radioClient.isConnected && ev.glyph && ev.reply_id != null) {
          radioClient.sendReaction(ev.glyph, ev.reply_id >>> 0, wardCh)
            .then((id) => clientLog("tapback-relayed",
              `${ev.glyph} reply=0x${(ev.reply_id >>> 0).toString(16)} tx=0x${(id >>> 0).toString(16)} ch=${wardCh ?? "-"}`))
            .catch((e) => clientLog("tapback-relay-err", String((e && e.message) || e)));
        }
      }
    } catch (e) {}
  }
  ws.onclose = () => {
    clearTimeout(wsStaleTimer);
    $("ws").textContent = "reconnecting…";
    $("ws").className = "wait";
    const d = wsBackoffMs();
    wsRetries += 1;
    setTimeout(connectWs, d);
  };
  ws.onerror = () => { $("ws").textContent = "error"; $("ws").className = "err"; };
}

// ── health ────────────────────────────────────────────────────────────
async function checkHealth() {
  try {
    const r = await fetch(apiUrl("/health"));
    const j = await r.json();
    $("srv").textContent = j.ingest_mode;
    $("srv").className = "ok";
  } catch (e) {
    $("srv").textContent = "unreachable";
    $("srv").className = "err";
  }
}

// ── report ────────────────────────────────────────────────────────────
// The actor node on reports is the CONNECTED radio's own node_num (from
// radioClient.myNodeNum), falling back to the map centre without a radio.
async function reportActorNode() {
  if (radioClient && radioClient.myNodeNum) return radioClient.myNodeNum;
  return 0xDEADBEEF >>> 0;   // no radio link yet — keep an identifiable actor
}

// The app_id a report is attributed to: this device's own registered name when
// known, else the shared fallback. Keeping a per-device name lets /client/me
// and the leaderboard tell this wardriver apart from others on the mesh.
function reportAppId() {
  const n = localStorage.getItem("wardriving-device-name");
  return (n && String(n).trim()) ? String(n).trim() : "pwa-client";
}

// Returns {ok, msg} — msg is a human-readable outcome (auth, rate-limit, or
// success) so the UI can show the REAL reason instead of a generic failure.
async function postReport(lat, lon) {
  // GPS floor (user 2026-10-11): never report an un-locked fix. Coarse fixes
  // strayed 40+ km (the lake/ocean cells) and became phantom dots/cells.
  // P33 (US units): message quotes the gate in FEET; the gate constant stays 80 m.
  if (!_gpsLocked) return { ok: false, msg: "no GPS lock — reporting waits for a fix ≤" + Math.round(GPS_MAX_ACCURACY_M * 3.28084) + " ft" };
  try {
    const actor = await reportActorNode();
    const r = await fetch(apiUrl("/report"), {
      method: "POST",
      headers: apiHeaders(),
      body: JSON.stringify({
        // No fabricated rssi/snr/hops on our OWN report: a client cannot
        // measure the signal of its own packet nor the relays it consumed.
        // (2026-10-28, t_fe41818e — hops is consumed relays, NULL = unknown.)
        lat, lon,
        actor_node: actor, src: "app", app_id: reportAppId(),
        antenna: antennaWireValue(),
      }),
    });
    const j = await r.json().catch(() => ({}));
    if (r.status === 401) {
      if (!getKey()) return { ok: false, msg: "auth: add ?key=… or save a key in the panel" };
      return { ok: false, msg: "auth: that key was rejected" };
    }
    if (r.status === 429) return { ok: false, msg: "rate limited — try again in a moment" };
    if (r.status !== 200) return { ok: false, msg: `server error (HTTP ${r.status})` };
    if (j.ok !== true) return { ok: false, msg: "server rejected report" };
    obAfterReport();            // onboarding: first report → "You're on the map ✓"
    refreshGrid();              // repaint grid colors with this client's fresh data now
    return { ok: true, msg: "✓ reported", actor };
  } catch (e) {
    return { ok: false, msg: "report failed (network?)" };
  }
}

// ── Keep screen awake (Phase 2, client keep-awake toggle, user 2026-10-07) ──
// Opt-in toggle in Settings. PRIMARY: Screen Wake Lock API when it exists AND we
// are in a secure context (advisory — may still not stop the OS auto-lock; see
// docs/phone-keep-awake.md). FALLBACK (API absent or non-secure): NoSleep-style
// silent looping <video> shim — best-effort and battery/CPU-hungry on iOS. The
// decision is pure + injectable so the node harness drives it with no radio.
const KEEP_AWAKE_KEY = "wardriving-keepawake";
// Default OFF; the user's saved preference always wins (toggle in Settings).
// Opt-in via the switch; screen lock is advisory-browser-dependent anyway.
function loadKeepAwake() {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem(KEEP_AWAKE_KEY) || "{}") || {}; } catch (e) { saved = {}; }
  return Object.assign({ enabled: false }, saved);
}
const keepAwakeCfg = loadKeepAwake();
let _keepAwakeSentinel = null;   // held WakeLockSentinel (wakeLock mode)
let _keepAwakeVideo = null;      // shim <video> element (video fallback mode)
let _keepAwakeVideoSrc = "data:video/mp4;base64,AAAAIGZ0eXBpc29tAAACAGlzb21pc28yYXZjMW1wNDEAAAAIZnJlZQAAAzhtZGF0AAACRgYF//9C3EXpvebZSLeWLNgg2SPu73gyNjQgLSBjb3JlIDE2NSAtIEguMjY0L01QRUctNCBBVkMgY29kZWMgLSBDb3B5bGVmdCAyMDAzLTIwMjUgLSBodHRwOi8vd3d3LnZpZGVvbGFuLm9yZy94MjY0Lmh0bWwgLSBvcHRpb25zOiBjYWJhYz0wIHJlZj0xIGRlYmxvY2s9MDowOjAgYW5hbHlzZT0wOjAgbWU9ZGlhIHN1Ym1lPTAgcHN5PTEgcHN5X3JkPTEuMDA6MC4wMCBtaXhlZF9yZWY9MCBtZV9yYW5nZT0xNiBjaHJvbWFfbWU9MSB0cmVsbGlzPTAgOHg4ZGN0PTAgY3FtPTAgZGVhZHpvbmU9MjEsMTEgZmFzdF9wc2tpcD0xIGNocm9tYV9xcF9vZmZzZXQ9MCB0aHJlYWRzPTEgbG9va2FoZWFkX3RocmVhZHM9MSBzbGljZWRfdGhyZWFkcz0wIG5yPTAgZGVjaW1hdGU9MSBpbnRlcmxhY2VkPTAgYmx1cmF5X2NvbXBhdD0wIGNvbnN0cmFpbmVkX2ludHJhPTAgYmZyYW1lcz0wIHdlaWdodHA9MCBrZXlpbnQ9MjUwIGtleWludF9taW49MjQgc2NlbmVjdXQ9MCBpbnRyYV9yZWZyZXNoPTAgcmM9Y3JmIG1idHJlZT0wIGNyZj00MC4wIHFjb21wPTAuNjAgcXBtaW49MCBxcG1heD02OSBxcHN0ZXA9NCBpcF9yYXRpbz0xLjQwIGFxPTAAgAAAABNliIQ6EYoAAgdxwABAfjgACA/gAAAABUGaICaUAAAABUGaQCqUAAAABUGaYCqUAAAABUGagCqUAAAABUGaoCqUAAAABUGawCqUAAAABUGa4CqUAAAABUGbAC6UAAAABUGbIC6UAAAABUGbQC6UAAAABUGbYC6UAAAABUGbgC6UAAAABUGboC6UAAAABUGbwC6UAAAABUGb4C6UAAAABUGaAC6UAAAABUGaIC6UAAAABUGaQC6UAAAABUGaYC6UAAAABUGagC6UAAAABUGaoC6UAAAABUGawC6UAAAABUGa4C6UAAADc21vb3YAAABsbXZoZAAAAAAAAAAAAAAAAAAAA+gAAAPoAAEAAAEAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAQAAAAAAAAAAAAAAAAAAQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAIAAAKddHJhawAAAFx0a2hkAAAAAwAAAAAAAAAAAAAAAQAAAAAAAAPoAAAAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAQAAAAAAAAAAAAAAAAAAQAAAAAACAAAAAgAAAAAAJGVkdHMAAAAcZWxzdAAAAAAAAAABAAAD6AAAAAAAAQAAAAACFW1kaWEAAAAgbWRoZAAAAAAAAAAAAAAAAAAAMAAAADAAVcQAAAAAAC1oZGxyAAAAAAAAAAB2aWRlAAAAAAAAAAAAAAAAVmlkZW9IYW5kbGVyAAAAAcBtaW5mAAAAFHZtaGQAAAABAAAAAAAAAAAAAAAkZGluZgAAABxkcmVmAAAAAAAAAAEAAAAMdXJsIAAAAAEAAAGAc3RibAAAAKhzdHNkAAAAAAAAAAEAAACYYXZjMQAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAAACAAIASAAAAEgAAAAAAAAAAQAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAABj//wAAAC5hdmNDAULACv/hABZnQsAK2n4iIhAAAAMAEAAAAwMA8SJqAQAFaM4DnIAAAAAUYnRydAAAAAAAABmAAAAAAAAAABhzdHRzAAAAAAAAAAEAAAAYAAACAAAAABRzdHNzAAAAAAAAAAEAAAABAAAAHHN0c2MAAAAAAAAAAQAAAAEAAAAYAAAAAQAAAHRzdHN6AAAAAAAAAAAAAAAYAAACYQAAAAkAAAAJAAAACQAAAAkAAAAJAAAACQAAAAkAAAAJAAAACQAAAAkAAAAJAAAACQAAAAkAAAAJAAAACQAAAAkAAAAJAAAACQAAAAkAAAAJAAAACQAAAAkAAAAJAAAAFHN0Y28AAAAAAAAAAQAAADAAAABidWR0YQAAAFptZXRhAAAAAAAAACFoZGxyAAAAAAAAAABtZGlyYXBwbAAAAAAAAAAAAAAAAC1pbHN0AAAAJal0b28AAAAdZGF0YQAAAAEAAAAATGF2ZjYyLjEyLjEwMg=="; // silent looping video data-URI

// Pure copy-with-enabled, so the harness tests persistence without a DOM.
function nextKeepAwakeCfg(cfg, on) {
  return Object.assign({}, cfg || {}, { enabled: !!on });
}
// Secure context = HTTPS or loopback (http://localhost / 127.0.0.1 are
// POTENTIALLY TRUSTWORTHY and thus count as secure for Wake Lock).
function keepAwakeSecureContext() {
  try {
    const p = location.protocol;
    const h = location.hostname;
    if (p === "https:") return true;
    if (p === "http:" && (h === "localhost" || h === "127.0.0.1")) return true;
    return false;
  } catch (e) { return false; }
}
function keepAwakeSupported() {
  return typeof navigator !== "undefined" && !!navigator.wakeLock && typeof navigator.wakeLock.request === "function";
}
// Route: wakeLock when both API + secure context; else the video shim.
function keepAwakeMode() {
  return (keepAwakeSupported() && keepAwakeSecureContext()) ? "wakeLock" : "video";
}
function updateKeepAwakeStatus(text) {
  const s = $("keepAwakeStatus");
  if (s) s.textContent = text;
}
function updateKeepAwakeUI() {
  const sw = $("keepAwakeToggle");
  if (!sw) return;
  const on = !!keepAwakeCfg.enabled;
  sw.classList.toggle("on", on);
  sw.setAttribute("aria-checked", on ? "true" : "false");
  const offL = $("slblAwakeOff"), onL = $("slblAwakeOn");
  if (offL) offL.classList.toggle("on", !on);
  if (onL) onL.classList.toggle("on", on);
}
async function requestScreenWakeLock() {
  const lock = await navigator.wakeLock.request("screen");
  _keepAwakeSentinel = lock;
  if (lock.addEventListener) {
    lock.addEventListener("release", () => {
      clientLog("keep-awake", "released");
      updateKeepAwakeStatus("released — screen may lock");
    });
  }
  clientLog("keep-awake", "acquired wakeLock");
  updateKeepAwakeStatus("held — screen awake");
  return true;
}
function keepAwakeStartVideo() {
  if (_keepAwakeVideo && _keepAwakeVideo.play) { try { _keepAwakeVideo.play(); return _keepAwakeVideo; } catch (e) {} }
  if (typeof document === "undefined" || !document.createElement) return null;
  const v = document.createElement("video");
  v.muted = true; v.loop = true; v.playsInline = true;
  try { v.setAttribute("playsinline", ""); } catch (e) {}
  v.preload = "auto";
  v.src = _keepAwakeVideoSrc || "data:video/mp4;base64,AAAAIGZ0eXBpc29tAAACAGlzb21pc28yYXZjMW1wNDEAAAAIZnJlZQA=";
  v.style.cssText = "position:absolute;width:1px;height:1px;opacity:0;pointer-events:none;z-index:-1;left:0;top:0;";
  (document.body || document.documentElement).appendChild(v);
  _keepAwakeVideo = v;
  const p = v.play ? v.play() : null;
  if (p && p.catch) p.catch(() => {});
  clientLog("keep-awake", "video-fallback started");
  updateKeepAwakeStatus("held (video fallback — battery-heavy)");
  return v;
}
async function keepAwakeStart() {
  if (keepAwakeMode() === "wakeLock") {
    try { await requestScreenWakeLock(); return; }
    catch (err) { clientLog("keep-awake", "wakeLock-failed " + (err && err.name)); }
  }
  keepAwakeStartVideo();
}
function keepAwakeStop() {
  if (_keepAwakeSentinel && _keepAwakeSentinel.release) { try { _keepAwakeSentinel.release(); } catch (e) {} }
  _keepAwakeSentinel = null;
  if (_keepAwakeVideo && _keepAwakeVideo.pause) { try { _keepAwakeVideo.pause(); } catch (e) {} }
  _keepAwakeVideo = null;
  updateKeepAwakeStatus("off");
}
// Flip the toggle, persist, start/stop the mechanism.
function setKeepAwake(on) {
  Object.assign(keepAwakeCfg, nextKeepAwakeCfg(keepAwakeCfg, on));   // keepAwakeCfg const -> mutate
  try { localStorage.setItem(KEEP_AWAKE_KEY, JSON.stringify(keepAwakeCfg)); } catch (e) {}
  updateKeepAwakeUI();
  if (on) keepAwakeStart(); else keepAwakeStop();
  clientLog("keep-awake", "toggle enabled=" + (!!on) + " mode=" + keepAwakeMode());
}
// ── Auto-reconnect radio (t_ced230b2) ──────────────────────────────────
// Opt-OUT toggle in Settings (default ON = today's behavior). When OFF the
// client must not silently re-attach to the last radio: radio.js reads the
// persisted config FRESH at every entry point (connectBLE silent path,
// reconnect(), resume()) — this UI only persists + reflects state.
const AUTO_RECONNECT_KEY = "wardriving-autoreconnect";
function loadAutoReconnect() {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem(AUTO_RECONNECT_KEY) || "{}") || {}; } catch (e) { saved = {}; }
  return Object.assign({ enabled: true }, saved);   // absent key = ON
}
const autoReconnectCfg = loadAutoReconnect();
function nextAutoReconnectCfg(cfg, on) {
  return Object.assign({}, cfg || {}, { enabled: !!on });
}
function updateAutoReconnectUI() {
  const sw = $("autoReconnectToggle");
  if (!sw) return;
  const on = !!autoReconnectCfg.enabled;
  sw.classList.toggle("on", on);
  sw.setAttribute("aria-checked", on ? "true" : "false");
  const offL = $("slblAutoReconnectOff"), onL = $("slblAutoReconnectOn");
  if (offL) offL.classList.toggle("on", !on);
  if (onL) onL.classList.toggle("on", on);
}
function setAutoReconnect(on) {
  Object.assign(autoReconnectCfg, nextAutoReconnectCfg(autoReconnectCfg, on));
  try { localStorage.setItem(AUTO_RECONNECT_KEY, JSON.stringify(autoReconnectCfg)); } catch (e) {}
  updateAutoReconnectUI();
  clientLog("auto-reconnect", "toggle enabled=" + (!!on));
}
const autoReconnectToggleEl = $("autoReconnectToggle");
if (autoReconnectToggleEl) autoReconnectToggleEl.addEventListener("click", () => setAutoReconnect(!autoReconnectCfg.enabled));
updateAutoReconnectUI();   // reflect persisted auto-reconnect setting on load
// ── Client antenna type (internal/external/unknown) ────────────────────
// The radio's antenna tag rides on every internet report we share so the
// server can interpret coverage by antenna type. OPTIONS: 'auto'(unknown) |
// 'internal' | 'external'. Persisted; 'auto' = no label (NULL on the wire).
const ANTENNA_KEY = "wardriving-antenna";
let antennaType = loadAntennaPref();
function loadAntennaPref() {
  let t = "auto";
  try { const s = localStorage.getItem(ANTENNA_KEY); if (["internal","external"].includes(s)) t = s; }
  catch (e) {}
  return t;
}
function setAntennaType(t) {
  if (!["internal","external","auto"].includes(t)) t = "auto";
  antennaType = t;
  try { localStorage.setItem(ANTENNA_KEY, t); } catch (e) {}
  updateAntennaUI();
  clientLog("antenna", "type=" + t);
}
// The value that rides on /api/report bodies (null = no label).
function antennaWireValue() { return (antennaType === "auto") ? null : antennaType; }
function updateAntennaUI() {
  const map = { auto: "antennaAutoBtn", internal: "antennaIntBtn", external: "antennaExtBtn" };
  Object.keys(map).forEach((k) => {
    const b = $(map[k]);
    if (!b) return;
    const active = (antennaType === k);
    b.classList.toggle("on", active);
    b.setAttribute("aria-checked", active ? "true" : "false");
  });
}
["antennaAutoBtn","antennaIntBtn","antennaExtBtn"].forEach((id) => {
  const b = $(id);
  if (b) b.addEventListener("click", () => setAntennaType(id === "antennaAutoBtn" ? "auto"
      : id === "antennaIntBtn" ? "internal" : "external"));
});
updateAntennaUI();
// A backgrounded tab auto-releases the wake lock; re-acquire on return to visible.
function keepAwakeOnVisible() {
  if (!keepAwakeCfg.enabled) return;
  if (keepAwakeMode() === "wakeLock" && !_keepAwakeSentinel) {
    requestScreenWakeLock().catch(() => keepAwakeStartVideo());
  } else if (keepAwakeMode() === "video" && _keepAwakeVideo) {
    try { _keepAwakeVideo.play(); } catch (e) {}
  }
}



// ── Survey TX mode engine: UI wiring (design §3) ───────────────────────
const surveyToggle = $("surveyToggle");
if (surveyToggle) surveyToggle.addEventListener("click", () =>
  setSurveyMode(survey.mode === "active" ? "passive" : "active"));
const surveyPingBtn = $("surveyPing");
if (surveyPingBtn) surveyPingBtn.addEventListener("click", manualPing);
const smartToggleEl = $("smartToggle");
if (smartToggleEl) smartToggleEl.addEventListener("click", () => setSmartEnabled(!smartCfg.enabled));
const keepAwakeToggleEl = $("keepAwakeToggle");
if (keepAwakeToggleEl) keepAwakeToggleEl.addEventListener("click", () => setKeepAwake(!keepAwakeCfg.enabled));
updateKeepAwakeUI();   // reflect persisted keep-awake setting on load
if (keepAwakeCfg.enabled) keepAwakeStart();   // re-apply the persisted keep-awake at boot (reload/reconnect must not drop it)
updateSmartToggleUI();   // reflect persisted Smart setting on load
updateSurveyUI();   // reflect persisted mode on load
startSurveyCountdownTicker();   // tick the next-poll countdown every second

// ── theme + tile UI ───────────────────────────────────────────────────
function themeLabel(m) {
  return m === "system" ? "System" : m[0].toUpperCase() + m.slice(1);
}

function renderThemeControls() {
  // theme segmented control
  const t = $("themeSeg");
  t.innerHTML = THEMES.map((m) =>
    `<button data-theme="${m}" class="${m === themeMode ? "on" : ""}">${themeLabel(m)}</button>`
  ).join("");
  t.querySelectorAll("button").forEach((b) => {
    b.addEventListener("click", () => {
      themeMode = b.dataset.theme;
      setThemePref(themeMode);
      renderThemeControls();
    });
  });

  // tile select
  const sel = $("tileSelect");
  const pref = getTilePref();
  sel.innerHTML =
    '<option value="">Auto (theme)</option>' +
    TILE_SETS.map((s) => `<option value="${s.id}" ${s.id === pref ? "selected" : ""}>${s.name}</option>`).join("");
  sel.onchange = () => {
    setTilePref(sel.value || null);
    applyTileSet();
  };

  // live tile name / attribution readout
  const ts = activeTileSet();
  $("tileName").textContent = ts.name;
}

// follow system changes live when in 'system' mode
if (window.matchMedia) {
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => {
    if (getThemePref() === "system") applyTheme("system");
  });
}

// ── radio (Meshtastic over Web Serial / Web BLE, adaptive) ───────────────
let radioClient = null;
const radioEl = $("radio");
const radioBtn = $("connectRadio");

function radioSupportLabel() {
  const parts = [];
  if (hasBluetooth()) parts.push("Bluetooth");
  if (hasSerial()) parts.push("Serial");
  return parts.length ? parts.join(" or ") : null;
}

function setRadioStatus(text, cls) {
  radioEl.textContent = text;
  radioEl.className = cls || "wait";
  renderStatusPill();   // radio link segment (connected/error/disconnected)
}

function updateRadioButton() {
  if (radioClient && radioClient.isConnected) {
    radioBtn.textContent = "🔌 Disconnect radio";
    radioBtn.disabled = false;
  } else if (radioSupportLabel()) {
    radioBtn.textContent = `🔌 Connect radio (${radioSupportLabel()})`;
    radioBtn.disabled = false;
  } else {
    radioBtn.disabled = true;
    radioBtn.textContent = "🔌 Radio unavailable in this browser";
  }
}

// Manual configure button — shows the provisioning popup on demand
$("configureNode").addEventListener("click", () => showProvisionPopup());

// Create the radio client + wire its handlers once, then connect.
// IMPORTANT: `connect()` must be reached during a live user gesture for
// Web Bluetooth (navigator.bluetooth.requestDevice requires "user activation").
// A modal like window.prompt() destroys that activation on mobile, which is why
// selecting "ble" used to throw "Must be handling a user gesture...". We now
// invoke connect() directly from a fresh transport-button click (no modal).
function beginRadioConnect(want) {
  if (!radioClient) {
    radioClient = createRadioClient();
    radioClient.onStatus = (s, err) => {
      if (s === "connected") {
        setRadioStatus(`connected ✓ (${radioClient.transport})`, "ok");
        refreshNoise(); // flip noise-floor source to client radio immediately
      } else if (s === "connecting") {
        setRadioStatus("connecting…", "wait");
      } else if (s === "error") {
        setRadioStatus(`error: ${err || "failed"}`, "err");
        updateRadioButton();
        // A disconnect that errors (e.g. port.close() failed) still leaves us
        // logically disconnected — never leave the noise panel frozen on the
        // client-radio source. Re-run so it reverts to the (labelled) server floor.
        refreshNoise();
      } else if (s === "disconnected") {
        setRadioStatus("not connected", "wait");
        refreshNoise(); // revert to server-node floor immediately
      }
    };
    radioClient.onMyInfo = () => { maybePromptProvision(); };
    // When channels arrive during config, re-evaluate whether we still need to
    // provision (only prompt if the Wardriving channel is genuinely absent).
    radioClient.onChannel = () => { maybePromptProvision(); updateChannelBlockBanner(); updateRadioSettingsScreen(); };
    // LoRa-equivalence verdict (detect+warn, kanban t_f12805ab): runs once the
    // radio's config burst reports its LoRa settings and logs a verdict to the
    // journal, AND — when the radio is NOT aligned (region/preset/frequency
    // slot/override, or the Wardriving channel name/PSK/role) — surfaces a
    // READ-ONLY screen telling the user to fix it in the Meshtastic app. Never
    // auto-fixes the radio config (a config write reboots the node).
    radioClient.onLoRaConfig = (cfg) => {
      const verdict = loraEquivalenceCheck(cfg, LORA_REF);
      clientLog(
        "lora-equiv",
        verdict.equivalent
          ? "OK " + JSON.stringify(cfg)
          : "WARN " + JSON.stringify(cfg) + " — " + verdict.mismatches.join("; ")
      );
      updateRadioSettingsScreen();
    };
    // Debug/test hook (harmless): expose the connected radio client so tests and
    // the operator can read back the node's own reported channel list.
    window.__rc = radioClient;
    let pktCount = 0;
    // ── Recon mode (forward what this client hears on RF) ─────────────────
    // Configured mode. DEFAULT ON: every FOREIGN wardriving position report
    // (`0|lat|lon` TEXT) this client hears on RF is forwarded to the server
    // over the internet (src="obs") so coverage extends past the server's own
    // RF ear. Server stays the authority. Disable with the Settings toggle or
    // `?recon=0`. Never forwards the client's own node (self-observation).
    const reconDefault = "on";                                  // default: forwarding ON
    const reconMode = () => localStorage.getItem("wardRecon") === "off" ? false : true;
    if (/[?&]recon=0(&|$)/.test(location.search)) localStorage.setItem("wardRecon", "off");
    if (/[?&]recon=1(&|$)/.test(location.search)) localStorage.setItem("wardRecon", "on");
    function setReconMode(on) {
      localStorage.setItem("wardRecon", on ? "on" : "off");
      const t = $("reconToggle");
      if (t) { t.classList.toggle("on", !!on); t.setAttribute("aria-checked", on ? "true" : "false"); }
      clientLog("recon", on ? "mode=on" : "mode=off");
    }
    // Reflect persisted value into the Settings toggle on load.
    (function initReconUI() {
      const t = $("reconToggle");
      if (t) { t.classList.toggle("on", reconMode()); t.setAttribute("aria-checked", reconMode() ? "true" : "false"); }
      if (t) t.addEventListener("click", () => setReconMode(!reconMode()));
    })();
    const WARD_POS_RE = /^([01])\|(-?\d+(?:\.\d+)?)\|(-?\d+(?:\.\d+)?)(?:\|([A-Za-z0-9_-]{1,32}))?$/; // 4th field: optional session-anon token (t_861750f8); 3-field bodies match byte-identically
    const WARD_GUID_RE = /^2\|([A-Za-z0-9_-]{8,64})$/;
    // Build the recon forward for one heard packet, or null when the packet is
    // not a forwardable wardriving report. Carries the full ear-equivalent
    // field set the packet actually bears: rxSnr/rxRssi, channel index, hops,
    // relay, pkt_id — plus altitude/precision_bits when the report carries
    // them (POSITION_APP only; the `0|lat|lon` / `2|guid` TEXT contracts bear
    // neither on the wire) and, for guid-v2, the opaque survey_guid (coords
    // are resolved server-side via the internet guid registry, never on air).
    function reconForwardBody(pkt, myNodeNum, obsLat, obsLon) {
      // RF-ONLY (t_30032c9e): a packet heard via MQTT (via_mqtt) or with a
      // non-LoRa transport (transport_mechanism 5 = MQTT; 1..4 = LoRa) is NOT
      // an RF hearing by this client's radio — never forward it. Absent
      // transport info = the radio delivered it over RF (same rule as the
      // server ear's _packet_via_mqtt guard).
      if (pkt && (pkt.viaMqtt || pkt.transportMechanism === 5)) return null;
      if (!pkt || pkt.emoji || pkt.from == null || pkt.from === myNodeNum ||
          pkt.id == null || pkt.id === 0 || obsLat == null || obsLon == null) return null;
      const hops = (pkt.hopStart != null && pkt.hopLimit != null && pkt.hopStart >= pkt.hopLimit)
        ? (pkt.hopStart - pkt.hopLimit) : null;
      const base = { src: "obs", observer_role: "recon", app_id: reportAppId(),
        actor_node: pkt.from, listener_node: myNodeNum,
        obs_lat: obsLat, obs_lon: obsLon, hops: hops,
        relay_node: pkt.relayNode ?? null,
        pkt_id: pkt.id, ts: Date.now(),
        via_mqtt: !!pkt.viaMqtt,
        transport_mechanism: (pkt.transportMechanism != null ? pkt.transportMechanism : null),
        rssi: Number.isFinite(pkt.rxRssi) ? pkt.rxRssi : null,
        snr: Number.isFinite(pkt.rxSnr) ? pkt.rxSnr : null,
        channel: (pkt.channel != null ? pkt.channel : null) };
      if (pkt.portnum === 1 /*TEXT_MESSAGE_APP*/ && pkt.payload &&
          typeof pkt.payload.text === "string") {
        const m = WARD_POS_RE.exec(pkt.payload.text);
        if (m) {
          return { ...base, portnum: "TEXT_MESSAGE_APP",
            lat: parseFloat(m[2]), lon: parseFloat(m[3]),
            // Optional 4th field (t_861750f8): session-anon token heard on air —
            // forwarded so the server can correlate. Absent => key omitted, so a
            // 3-field forward stays byte-identical to the pre-token contract.
            ...(m[4] ? { anon_token: m[4] } : {}),
            contract_v: "0", survey_contract: "0", survey_paired: 0 };
        }
        const g = WARD_GUID_RE.exec(pkt.payload.text);
        if (g) {
          return { ...base, portnum: "TEXT_MESSAGE_APP",
            survey_guid: g[1], contract_v: "2", survey_contract: "2", survey_paired: 1 };
        }
        return null;
      }
      if (pkt.portnum === 3 /*POSITION_APP*/ && pkt.position &&
          pkt.position.lat != null && pkt.position.lon != null) {
        return { ...base, portnum: "POSITION_APP",
          lat: pkt.position.lat, lon: pkt.position.lon,
          alt: (pkt.position.alt != null ? pkt.position.alt : null),
          precision_bits: (pkt.position.precisionBits != null ? pkt.position.precisionBits : null) };
      }
      return null;
    }
    let lastObsForward = 0;   // ms throttle between recon forwards
    // Live packets the client hears DIRECTLY from the paired node.
      radioClient.onPacket = (pkt) => {
        pktCount++;
        // Recon forwarding: a FOREIGN wardriving position report heard on RF
        // -> POST /api/report as an observation (src="obs"). Never our own node.
        if (reconMode() && radioClient.isConnected) {
          const body = reconForwardBody(pkt, radioClient.myNodeNum, _clientLat, _clientLon);
          const now = Date.now();
          if (body && now - lastObsForward >= 1000) {   // 1 s throttle; the server caps at 120/min/listener
            lastObsForward = now;
            fetch(apiUrl("/report"), { method: "POST", headers: apiHeaders(), body: JSON.stringify(body) })
              .then((r) => { if (r.ok) refreshGrid(); })
              .catch(() => {});
            clientLog("recon-forward",
              `actor=0x${(pkt.from >>> 0).toString(16)} hops=${body.hops ?? "-"} port=${body.portnum}` +
              (body.survey_guid ? ` guid=${body.survey_guid}` : "") +
              (pkt.relayNode ? ` via=0x${(pkt.relayNode >>> 0).toString(16)}` : ""));
          }
        }
        // A received tapback: decoded.emoji set means the payload IS a glyph.
        // Log it so the SERVER journal proves whether a reaction we sent arrived.
        if (pkt && pkt.emoji) {
          let glyph = (pkt.payload && pkt.payload.text) || "";
          if (!glyph && pkt.payloadBytes && pkt.payloadBytes.length) {
            try { glyph = new TextDecoder().decode(new Uint8Array(pkt.payloadBytes)); } catch (_e) {}
          }
          clientLog("rx-reaction",
            `from=0x${(pkt.from >>> 0).toString(16)} reply=0x${(pkt.replyId >>> 0).toString(16)} glyph=${glyph}`);
        }
        // F2: capture the paired radio's own noise baseline from heard rxRssi.
        if (pkt && Number.isFinite(pkt.rxRssi) && pkt.rxRssi < 0) {
          const now = Date.now();
          clientNoiseBuf.push({ t: now, dbm: pkt.rxRssi });
          const cut = now - CLIENT_NOISE_WINDOW_MS;
          while (clientNoiseBuf.length && clientNoiseBuf[0].t < cut) clientNoiseBuf.shift();
        }
        // Only surface position packets on the status line (concise).
      if (pkt.position) {
        // A position packet from a FOREIGN node is node telemetry, not a
        // session dot: it updates that node's map pill (badge), it must NEVER
        // place a dot or arm the driven route (user rule 2026-10-24: "radio
        // should update the node pill on map not ever place dots"). The pill's
        // truth is the server's node table via /api/nodes, so repaint badges
        // (throttled) instead of adding a clientPosition. Our own node's
        // position is handled by the live-position dot, so every radio
        // position simply refreshes badges — no dot is created.
        refreshNodesThrottled();
        setRadioStatus(
          `radio ✓ · direct ${pktCount} pkts · 0x${(pkt.from >>> 0).toString(16).padStart(8, "0").slice(-8)} @ ${pkt.position.lat.toFixed(5)},${pkt.position.lon.toFixed(5)}`,
          "ok",
        );
      } else if (pktCount % 20 === 0) {
        setRadioStatus(`radio ✓ · direct ${pktCount} pkts`, "ok");
      }
    };

    // ── Cyan/Purple:  a client-leg confirmation report (throttled) ──────
    //   cyan   = an ack received for a want_ack position packet we sent
    //   purple = any incidental mesh traffic heard by the client node here
    // POST /api/report with a flag + current position + actor(radio node).
    const ackedPostAt = new Map(), heardPostAt = new Map();   // cellKey -> last POST ms
    const clientFlagMin =10_000;   // ms between auto-POSTs INTO THE SAME CELL
    // atPos: the position of the DOT that earned this flag (e.g. the acked
    // poll's send position). The client keeps driving while the ack is in
    // flight; reporting only the live position left the acked dot's own cell
    // blank forever (user 2026-11-01: "this cyan dot never led to a cyan
    // cell" — the ack POST landed one cell north).
    // Throttle is PER-CELL: the 10 s window suppresses repeats of the SAME
    // cell only — a flag in a NEW cell always POSTs, so every cyan dot paints
    // its own cell.
    const postClientFlag =(flagKind, heardFrom, heardLat, heardLon, atPos, pkt) => {
      if (!radioClient||!radioClient.isConnected) return;
      const lat = atPos && atPos.lat!=null ? atPos.lat : _clientLat;
      const lon = atPos && atPos.lon!=null ? atPos.lon : _clientLon;
      if (lon==null||lat==null) return;
      if (!_gpsLocked) return;                 // GPS floor (user 2026-10-11): never report a coarse fix
      const now = Date.now();
      const [fcx, fcy] = latlonToCell(lat, lon, gridState.size, 43);
      const cellKey = fcx+","+fcy;
      const seenAt = flagKind==="acked" ? ackedPostAt:heardPostAt;
      const lastRef = seenAt.get(cellKey) || 0;
      if (now-lastRef<clientFlagMin) return;
      seenAt.set(cellKey, now);
      if (seenAt.size>200) {                   // bound memory on long drives
        for (const [k,v] of seenAt) if (now-v>clientFlagMin) seenAt.delete(k);
      }

      // REAL radio measurements of the packet that triggered this flag
      // (MeshPacket rx_rssi / rx_snr; hops = hopStart - hopLimit, computed in
      // radio.js). Older firmware may not carry them => null, NEVER fabricated
      // -70/6/1 (t_fe41818e lesson: fabricated signal became phantom evidence).
      const body = { lat, lon,
          rssi: pkt && Number.isFinite(pkt.rxRssi) ? pkt.rxRssi : null,
          snr:  pkt && Number.isFinite(pkt.rxSnr)  ? pkt.rxSnr  : null,
          hops: pkt && Number.isFinite(pkt.hops)   ? pkt.hops   : null,
          actor_node:radioClient.myNodeNum, src:"app", app_id:reportAppId(),
          client_acked: flagKind==="acked" ? 1:0, client_heard: flagKind==="heard" ? 1:0,
          // WHO the client heard (the foreign node whose RF traffic triggered
          // this purple/cyan DOT) + WHERE that companion was at that moment.
          // Kept so the server can build the companion's position history and
          // detect co-travel (a purple dot caused only by a traveling partner
          // carries its source + that source's coords).
          // pkt_id = id of THIS session's last survey ping (the dot it should
          // promote). The server echoes it into the cell's co_travel_pkts, and
          // markDotCoTravel then matches dot.ackId == pkt_id to pink our own
          // dot. Without it co_travel_pkts is always empty => no pink.
          pkt_id: _lastSurveyPacketId ?? null,
          heard_from: heardFrom ?? null,
          heard_lat: heardLat ?? null, heard_lon: heardLon ?? null };
      fetch(apiUrl("/report"), { method:"POST", headers:apiHeaders(), body:JSON.stringify(body)})
        .then((r)=>{ if (r.ok) refreshGrid(); })   // repaint grid with this client's fresh data
        .catch(()=>{});
    };
    // An ack is TWO map facts: the cell where the poll was SENT (the dot the
    // ack turns cyan) and the cell where the ack was RECEIVED (the live ack
    // dot). File the acked flag at BOTH so each cyan dot paints its own cyan
    // cell; the cell-aware throttle collapses them when they are one cell.
    const reportAckedFact=(requestId, pkt)=>{
      const dot = markDotAcked(requestId);
      if (dot) postClientFlag("acked", null, null, null,
        { lat: dot.geometry.coordinates[1], lon: dot.geometry.coordinates[0] }, pkt);
      postClientFlag("acked", null, null, null, null, pkt);
      addAckDot(_clientLat, _clientLon, requestId);
    };
    radioClient.onAck=(a)=>{ if (a&&a.positive) reportAckedFact(a.requestId, a.pkt); };
    // Implicit ack (broadcast survey): we heard a LoRa relay of OUR OWN ping
    // come back. The mesh heard & re-broadcast us — mark THE dot that sent it
    // cyan (related), same as a direct ack. requestId carries the broadcast id
    // we recorded on the dot when sending (sendPositionWithAck returns it).
    radioClient.onImplicitAck=(a)=>{ if (a && a.requestId != null) reportAckedFact(a.requestId, a.pkt); };
    radioClient.onHeard=(...args)=>{ const _at=args[0]&&args[0].at; postClientFlag("heard", _at && _at.from!=null ? _at.from : null, _at && _at.position && Number.isFinite(_at.position.lat) ? _at.position.lat : null, _at && _at.position && Number.isFinite(_at.position.lon) ? _at.position.lon : null, null, _at); addRxDot(); };
    // DeviceMetrics from TELEMETRY_APP feed the smart-ping chUtil gate (spec R4).
    radioClient.onTelemetry=(tel)=>{ if (tel && tel.channelUtilization != null) _lastChUtil = tel.channelUtilization; };

    // Survey TX engine (design §3): _surveyPing sends ONE want_ack broadcast;
    // the interval timer only runs in ACTIVE mode (passive sends nothing on a
    // timer). Throttled (~20s default) to avoid flooding the small mesh.
    _surveyPing = () => {
      if (!radioClient || !radioClient.isConnected) return;
      if (!_gpsLocked) {
        setRadioStatus?.("GPS locking — no poll yet", "wait");
        // Log the skip (throttled) so the server journal shows WHY no poll fired.
        const _n = Date.now();
        if (_n - _lastPollSkipLog > 30000) { _lastPollSkipLog = _n; clientLog("poll-skip", "gps not locked yet"); }
        return;
      }
      if (_clientLon == null || _clientLat == null) return;
      // PRIMARY-LEAK GUARD (incident 🍳 568772415, 2026-10-19): the poll MUST
      // ride the PRIVATE Wardriving secondary channel. If the node hasn't got
      // the channel (or its config burst hasn't arrived), we NO LONGER fall
      // back to the node's primary — that put a new user's live location on
      // the public LongFast. Instead: send NOTHING, paint NO dot, notify the
      // user (banner + provisioning popup) so they can fix the radio config.
      const wardCh = radioClient.channelIndexByName("Wardriving");
      const decision = locationSendDecision({
        configComplete: radioClient.configComplete, channelIndex: wardCh,
      });
      if (!decision.ok) {
        clientLog("poll-block", `reason=${decision.reason} wardch=${wardCh ?? "-"} ` +
          `chans=${(radioClient.channelNames() || []).join(",")}`);
        setRadioStatus?.(decision.reason === "config-incomplete"
          ? "reading radio config…"
          : "⛔ Wardriving channel missing — location blocked", "err");
        notifyChannelMissing();
        return;
      }
      // v104: send the HUMAN-READABLE position message (`0|lat|lon`, TEXT_MESSAGE_APP)
      // per dot — the authoritative, readable data observers + the server read.
      // The gray breadcrumb dot is added only AFTER the send resolves: a poll
      // that never transmitted must never paint a dot.
      if (String(SURVEY_CONTRACT_V) === "2") {
        // v2 (t_db1a19b3): mint the per-dot guid, register guid->coords over
        // the INTERNET path BEFORE the air send (server resolves what it hears),
        // then the mesh carries only `2|<guid>` — no coordinates on air.
        const guid = mintSurveyGuid();
        registerSurveyGuid(guid, _clientLat, _clientLon);
        radioClient.sendPositionGuidWithAck(guid, decision.channelIndex)
          .then(({ id: reqId }) => {
            if (reqId) _lastSurveyPacketId = reqId;  // heard pkt_id → co_travel_pkts → pink
            const dot = addClientPosition(_clientLat, _clientLon, "poll");
            if (dot && reqId) { dot.properties.ackId = reqId; dot.properties.guid = guid; }
          })
          .catch((e) => {
            if (e && e.name === WARD_CHANNEL_MISSING) notifyChannelMissing();
            else clientLog("poll-send-err", String((e && e.message) || e));
          });
        return;
      }
      radioClient.sendPositionTextWithAck(_clientLat, _clientLon, decision.channelIndex)
        .then((reqId) => {
          if (reqId) _lastSurveyPacketId = reqId;   // heard report pkt_id → co_travel_pkts → pink
          const dot = addClientPosition(_clientLat, _clientLon, "poll");
          if (dot && reqId) { dot.properties.ackId = reqId; }
        })
        .catch((e) => {
          if (e && e.name === WARD_CHANNEL_MISSING) notifyChannelMissing();
          else clientLog("poll-send-err", String((e && e.message) || e));
        });
    };
    radioClient._surveyPing = _surveyPing;
    // The active-mode poll timer must NOT start while we are only *attempting*
    // to connect (requestDevice/connect in flight). surveyArm() is invoked from
    // the connect success handler below, once `isConnected` is actually true —
    // otherwise the countdown starts (and occasional manual-ping status flashes)
    // before any node is connected (user 2026-09-30).
  }
  setRadioStatus("connecting…", "wait");
  updateRadioButton();
  $("radioTransportWrap").style.display = "none";
  // Invoke synchronously so requestDevice() runs inside the current gesture.
  radioClient
    .connect(want)
    .then(() => {
      setRadioStatus(`connected ✓ (${radioClient.transport})`, "ok");
      updateRadioButton();
      // Only once actually connected do we arm the active-mode survey poll —
      // never while only attempting the connection (see surveyArm note above).
      if (radioClient && radioClient.isConnected) {
        resetBackoff("connect");   // fresh device connection -> geometric ramp starts at 20 s
        startSurveyGps(); surveyArm(); updateSurveyUI();
        // NO follow-me auto-arm on connect (Gregory ruling 2026-12-05, aligning
        // with iOS c1616e1 / Android 9357fb1): the toggle follows ONLY the
        // user's explicit taps, and the preference is persisted (W2 below).
        // The old setFollowMe(true, 3) here re-armed tracking on every connect
        // against the user's 2026-10-25 explicit-taps rule.
      }
      // Pre-fill the self-serve device name with this node's short name once
      // the radio's own node_num is known (|| prefillNodeName is idempotent).
      prefillNodeName();
      // Provisioning popup: only if we did NOT detect an already-configured
      // Wardriving channel on the node.
      maybePromptProvision();
      obAfterConnect();           // onboarding: mark step-1 done + auto-mint key
    })
    .catch((e) => setRadioStatus(`error: ${(e && e.message) || "failed"}`, "err"))
    .finally(updateRadioButton);
}

// ── Background pause / recovery (Option A) ─────────────────────────────────
// A backgrounded tab CANNOT keep a BLE/serial link alive: Web Bluetooth drops
// GATT on tab-hide and JS timers freeze. We do not chase persistence — we
// recover. On hide, STOP the auto survey timer (a frozen timer would otherwise
// dump every missed cycle onto the mesh at once on resume) and show the link as
// paused. On show, PROBE the link, resume the SAME cached handle
// (radioClient.resume()) so no chooser re-prompt is needed, re-arm the timer
// only in ACTIVE mode, and send at most ONE catch-up ping — itself routed through
// the Smart decision (surveyPingNow), so a resume in a covered cell does not fire.
let _linkPaused = false;      // true between hide and a successful resume
let _resumeInFlight = false; // collapses overlapping visibility events

function pauseLinkForBackground() {
  if (!radioClient) return;
  surveyStop();                       // clear the frozen interval + countdown
  if (radioClient.isConnected) {
    _linkPaused = true;
    setRadioStatus("paused (backgrounded)", "wait");
  }
}

async function resumeLinkFromBackground() {
  if (!_linkPaused || _resumeInFlight) return;
  _resumeInFlight = true;
  try {
    if (radioClient && typeof radioClient.resume === "function") {
      setRadioStatus("reconnecting…", "wait");
      const ok = await radioClient.resume();
      if (!ok) {
        // Cached handle is dead and we cannot re-prompt without a user
        // gesture — stay paused and tell the user honestly.
        setRadioStatus("paused - tap Connect radio to resume", "err");
        return;
      }
    }
    _linkPaused = false;
    if (radioClient && radioClient.isConnected) {
      setRadioStatus(`connected ✓ (${radioClient.transport})`, "ok");
      if (survey.mode === "active" && _surveyPing) {
        surveyArm();          // re-arm the auto interval (ACTIVE mode only)
        surveyPingNow();      // ONE catch-up ping — through the Smart decision when on
      }
      updateSurveyUI();
    }
  } finally {
    _resumeInFlight = false;
  }
}

function onVisibilityChange() {
  if (typeof document !== "undefined" && document.hidden) pauseLinkForBackground();
  else resumeLinkFromBackground();
}

// Registered once at module scope. A backgrounded tab freezes this handler; it
// fires again the moment the tab is shown, which is exactly what drives recovery.
document.addEventListener("visibilitychange", onVisibilityChange);

// ── keep-awake visibility re-acquisition (separate from radio pause/recovery) ──
// A backgrounded tab auto-releases the wake lock; re-request (or restart the
// shim) when the page comes back into view so the screen stays awake through the
// drive. Also start the mechanism if it wasn't already running on tab-return.
document.addEventListener("visibilitychange", () => {
  try {
    if (typeof document !== "undefined" && !document.hidden) keepAwakeOnVisible();
  } catch (e) {}
});

radioBtn.addEventListener("click", () => {
  if (radioClient && radioClient.isConnected) {
    radioClient.disconnect().then(() => {
      radioClient._provisionPrompted = false; // re-prompt on next connect
      updateChannelBlockBanner();             // not connected → banner goes away
      setRadioStatus("not connected", "wait");
      updateRadioButton();
      // A disconnected radio must not keep the active-mode poll timer running
      // nor the "next poll Xs" countdown (user 2026-09-30).
      surveyStop();
      updateSurveyUI();
    });
    return;
  }
  // Both transports present? Ask via the segmented control (its button click is
  // a fresh user gesture for Web Bluetooth). Otherwise auto-pick the transport.
  // On mobile/handheld, BLE is the only realistic path (Web Serial is desktop-
  // only), yet Chrome still advertises navigator.serial — so a raw both-present
  // check would trap the user at a hidden transport picker and never show the
  // Bluetooth device list. Go straight to the BLE chooser on mobile.
  if (hasBluetooth() && hasSerial()) {
    const isMobile = /Android|iPhone|iPad|iPod|Mobile/i.test(
      (typeof navigator !== "undefined" && navigator.userAgent) || "");
    if (isMobile) beginRadioConnect("ble");       // device chooser appears
    else {
      $("radioTransportWrap").style.display = "flex";
      setRadioStatus("select transport", "wait");
      updateRadioButton();
    }
    return;
  }
  const want = hasBluetooth() ? "ble" : hasSerial() ? "serial" : null;
  if (want) beginRadioConnect(want);
  else setRadioStatus("radio unavailable in this browser", "err");
});

// Segmented Bluetooth/Serial transport control → direct connect (no modal,
// so Web Bluetooth keeps a valid user gesture in the click).
$("radioTransport")
  .querySelectorAll("button[data-transport]")
  .forEach((btn) => {
    btn.addEventListener("click", () => {
      $("radioTransport")
        .querySelectorAll("button[data-transport]")
        .forEach((b) => b.classList.toggle("on", b === btn));
      beginRadioConnect(btn.dataset.transport);
    });
  });

// initial state
setRadioStatus("not connected", "wait");
updateRadioButton();

// ── Channel provisioning popup ─────────────────────────────────────────
// Shown after radio connect if the node hasn't been provisioned with the
// Wardriving channel. Sends a SetChannel admin message with full-precision
// position and custom PSK, then restarts the radio config on the node.
const WARD_PSK_HEX = "c073baf3665ffabeba9c5765b912bbbe";
let _provisioning = false;

function maybePromptProvision() {
  // Only offer provisioning once we've learned the node's actual channel set
  // (config burst complete) AND the Wardriving channel is not already present.
  if (!radioClient || !radioClient.myNodeNum) return;
  if (!radioClient.configComplete) return;
  if (radioClient.hasChannel("Wardriving")) return;   // already provisioned
  if (radioClient._provisionPrompted) return;          // shown once this session
  radioClient._provisionPrompted = true;
  showProvisionPopup();
}

// ── Channel-block banner (PRIMARY-LEAK guard UX, incident 🍳 2026-10-19) ──
// While a connected radio genuinely lacks the Wardriving channel (config burst
// complete, channel absent), the banner keeps telling the user that location
// broadcasts are BLOCKED and how to fix it. Hidden again by onChannel once the
// channel appears (provisioning applied) or on disconnect.
function updateChannelBlockBanner() {
  const b = document.getElementById("channelBlockBanner");
  if (!b) return;
  const missing = radioClient && radioClient.isConnected && radioClient.configComplete
    && !radioClient.hasChannel("Wardriving");
  b.style.display = missing ? "block" : "none";
}
function notifyChannelMissing() {
  updateChannelBlockBanner();
  maybePromptProvision();
}

// ── Radio-settings alignment screen (READ-ONLY; never writes) ──────────
// Re-checked whenever the node reports its LoRa config or its channels. If the
// radio's region/preset/frequency-slot/override (or the Wardriving channel's
// name/PSK/role) don't match the wardriving mesh, show a screen that tells the
// user to fix them in the official Meshtastic app. Read-only by design — the
// app will NOT change the radio (a config write would reboot the node, and
// auto-aligning frequency could contradict the operator's intent).
function radioSettingsVerdict() {
  if (!radioClient) return { aligned: true, issues: [] };
  return radioSettingsCheck(
    radioClient.loraConfig,
    radioClient.wardrivingChannelSettings ? radioClient.wardrivingChannelSettings() : null
  );
}

function updateRadioSettingsScreen() {
  const s = document.getElementById("radioSettingsScreen");
  if (!s) return;
  if (!radioClient || !radioClient.isConnected || !radioClient.configComplete) {
    s.style.display = "none";
    return;
  }
  // Aligned (or nothing to check yet) -> hide. Misaligned -> show.
  const verdict = radioSettingsVerdict();
  if (verdict.aligned) {
    s.style.display = "none";
    return;
  }
  const t = document.getElementById("radioSettingsText");
  if (t) t.textContent = radioSettingsScreenText(verdict);
  s.style.display = "flex";
}

// Wire the dismiss button on the settings screen (read-only; dismissing hides,
// re-shown on the next config/channel update if still misaligned).
(function initRadioSettingsDismiss() {
  const b = document.getElementById("radioSettingsDismiss");
  if (b) b.addEventListener("click", () => {
    const el = document.getElementById("radioSettingsScreen");
    if (el) el.style.display = "none";
  });
})();

function showProvisionPopup() {
  if (_provisioning) return;
  const popup = $("provisionPopup");
  if (!popup) return;
  popup.style.display = "flex";
  $("provisionYes").onclick = async () => {
    $("provisionYes").disabled = true;
    $("provisionNo").disabled = true;
    $("provisionMsg").textContent = "provisioning…";
    $("provisionMsg").className = "wait";
    try {
      // Destructive-provisioning guard: never run before the node's config
      // burst completes (free-slot map empty -> could overwrite a real channel)
      // and never create a duplicate once Wardriving is already present.
      const guard = canProvision({
        configComplete: radioClient.configComplete,
        alreadyPresent: radioClient.hasChannel("Wardriving"),
      });
      if (!guard.ok) {
        $("provisionMsg").textContent = guard.reason;
        $("provisionMsg").className = "err";
        $("provisionYes").disabled = false;
        $("provisionNo").disabled = false;
        return;
      }
      // Pick the lowest free secondary slot (1..7) so SetChannel writes an
      // unused channel instead of silently overwriting a configured one.
      const slot = radioClient.nextFreeSecondaryChannel();
      if (slot == null) {
        // All 7 secondary slots are active on this node — do NOT overwrite.
        $("provisionMsg").textContent = "No free channel slot — all 7 secondary channels are in use. Please remove one, then convert the Wardriving channel.";
        $("provisionMsg").className = "err";
        $("provisionYes").disabled = false;
        $("provisionNo").disabled = false;
        return;
      }
      const cmd = provisionWardrivingCmd(WARD_PSK_HEX, "Wardriving", 32,
          slot, radioClient.adminChannelIndex(), { to: radioClient.myNodeNum });
      await radioClient.sendRaw(cmd);
      $("provisionMsg").textContent = `Channel write sent (slot ${slot}). Verifying the node accepted it…`;
      // Send want_config to refresh the node's channel list, then READ BACK the
      // node's channel table via the config burst and confirm the Wardriving
      // channel is genuinely present before reporting success. The node applies
      // the SetChannel to flash; a read-back replaces the previous
      // "assume-it-worked" message with an authoritative answer.
      const wc = Uint8Array.from([0x18, 0x01]); // want_config_id = 1
      await radioClient.sendRaw(wc);
      const readBackOk = await new Promise((resolve) => {
        const deadline = Date.now() + 6000;      // give the config burst time
        const poll = () => {
          if (radioClient.hasChannel("Wardriving")) return resolve(true);
          if (Date.now() > deadline) return resolve(false);
          setTimeout(poll, 300);
        };
        poll();
      });
      if (readBackOk) {
        const chIx = radioClient.channelIndexByName("Wardriving");
        $("provisionMsg").textContent = `Wardriving channel VERIFIED on slot ${chIx ?? slot} ✓`;
        $("provisionMsg").className = "ok";
        updateChannelBlockBanner();   // channel present → banner goes away
      } else {
        $("provisionMsg").textContent = `Wardriving channel NOT confirmed after write (sent to slot ${slot}). Check Settings→Channels in the Meshtastic app.`;
        $("provisionMsg").className = "err";
      }
      setTimeout(() => { popup.style.display = "none"; }, 4500);
    } catch (e) {
      $("provisionMsg").textContent = "provision failed: " + (e.message || "unknown");
      $("provisionMsg").className = "err";
      $("provisionYes").disabled = false;
      $("provisionNo").disabled = false;
    }
  };
  $("provisionNo").onclick = () => {
    popup.style.display = "none";
  };
}

// ── init ──────────────────────────────────────────────────────────────
// Region badge (multi-region P1): /api/hello announces WHICH regional server
// this client is talking to; we show its IATA code next to the version so a
// screenshot alone answers "which region is this data from?" once the app can
// roam between servers. Silent on failure — an unconfigured server shows vN.
function regionBadge(code) {
  const el = $("clientVer");
  if (el) el.textContent = "v" + (self.CLIENT_VERSION ?? "?") + (code ? " · " + code : "");
}
regionBadge("");
fetch(`${APP_BASE}/api/hello`).then((r) => r.json()).then((h) => {
  if (h && h.ok && h.region_code) regionBadge(h.region_code);
}).catch(() => {});
// Report the running client version to the debug log so the server-side
// journal unambiguously shows WHICH build a device is actually running
// (distinguishes "old cached client" from "new client still failing").
clientLog("client-version", self.CLIENT_VERSION ?? "?");
applyTheme(themeMode);
initMap();
renderThemeControls();
checkHealth();
refreshNodes();   // wired popups happen on style.load (needs nodes-dot layer)
connectWs();
// ── P8: adaptive polling (docs/SCALING.md §P8) ──────────────────────────
// Foreground: keep the old cadence. Hidden: at most one fetch per 60 s per
// feed (the live path is the WebSocket; a hidden tab must not burn requests).
// Browsers throttle background timers unpredictably (drift, coalescing, iOS
// page-freeze), so do NOT trust timer cadence — gate on the wall clock:
// run only when enough real time has actually passed for the current state.
// Returning to foreground refreshes immediately (see visibilitychange below).
function makeAdaptive(fn, fastMs, idleMs, isHidden, nowFn) {
  nowFn = nowFn || (function () { return Date.now(); });
  var lastRun = 0;
  return function adaptiveTick() {
    var now = nowFn();
    var need = isHidden() ? Math.max(idleMs, 60000) : fastMs;
    if (now - lastRun < need) return;   // early wake from a throttled timer
    lastRun = now;
    fn();
  };
}
setInterval(makeAdaptive(refreshGrid, 10000, 60000, function () { return document.hidden; }), 10000);
// Ladder TTL check on a wall-clock tick (not timer cadence — background-tab
// throttling is real): fetchLadder(false) refetches only when the last
// SUCCESSFUL fetch is >= LADDER_REFRESH_TTL_MS old, so a WARD_LADDER
// hot-switch shows within 5 min with no page reload.
setInterval(() => fetchLadder(false), 10000);
// Full-resync backstop (t_4665d77a): every GRID_BACKSTOP_MS a plain full
// poll (no since, no If-None-Match) re-bases decay + aged-out cells.
setInterval(function () { refreshGrid(true); }, GRID_BACKSTOP_MS);
setInterval(makeAdaptive(refreshNodes, 30000, 60000, function () { return document.hidden; }), 30000);
setInterval(makeAdaptive(checkHealth, 15000, 60000, function () { return document.hidden; }), 15000);
// Coming back to the app: repaint immediately, then the normal cadence resumes.
document.addEventListener("visibilitychange", function () {
  if (document.hidden) return;
  refreshGrid(); refreshNodes(); checkHealth();
  fetchLadder(true); // reconnect/return-to-visible: force, bypassing the TTL
});

// Panel toggle moved to the tab bar (v151, index.html): tapping the active
// tab (or Map) closes the drawer. Desktop has no tab bar — Esc toggles the
// left panel there instead of the retired #togglePanels button.
if (window.matchMedia("(min-width: 481px)").matches) {
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    const panel = document.querySelector(".panel");
    const hidden = document.body.classList.toggle("panels-hidden");
    panel.classList.toggle("collapsed", hidden);
  });
}

// Rides UI removed (2026-10-18): the server auto-buckets rides from
// observation timestamps; the named-ride block was unused in practice.

// ── API key entry (how you set the key on any device, esp. iOS) ──────
const keyInput = document.getElementById("apiKeyInput");
const keyStatus = document.getElementById("keyStatus");
const keySaved = localStorage.getItem("wardriving-api-key") || params.get("key") || "";
if (keySaved) {
  // already have a key — collapse the entry to a "key set — change?" toggle
  keyInput.value = keySaved;
  keyStatus.textContent = "key saved on this device";
  keyStatus.style.opacity = ".7";
}
document.getElementById("apiKeySave").addEventListener("click", async () => {
  const v = (keyInput.value || "").trim();
  if (!v) { keyStatus.textContent = "paste a key first (create one: wardriving-cli register --key <admin> --name <device>)"; return; }
  // verify server accepts it before persisting (no side effects)
  try {
    const r = await fetch(apiUrl("/auth/check"), { headers: { "X-API-Key": v } });
    const j = await r.json();
    if (!j.ok) {
      keyStatus.textContent = "server rejected that key (check it)";
      keyStatus.className = "err";
      return;
    }
  } catch (e) {}
  localStorage.setItem("wardriving-api-key", v);
  keyStatus.textContent = "key saved ✓ (no reload needed)";
  keyStatus.className = "ok";
});

// Reveal eye: temporarily show the masked key so it can be read/verified.
const keyReveal = document.getElementById("keyReveal");
if (keyReveal) keyReveal.addEventListener("click", () => {
  const show = keyInput.type === "password";
  keyInput.type = show ? "text" : "password";
  keyReveal.textContent = show ? "🙈" : "👁";
});

// Export: copy the saved key to the clipboard. The server CANNOT return a
// key (secrets are write-only by design, /api/admin/clients omits secret),
// so this reads the one copy that exists: localStorage.
const keyCopy = document.getElementById("keyCopy");
if (keyCopy) keyCopy.addEventListener("click", async () => {
  const k = getKey();
  if (!k) { keyStatus.textContent = "no key saved on this device to copy"; return; }
  try {
    await navigator.clipboard.writeText(k);
    keyStatus.textContent = "key copied to clipboard ✓";
    keyStatus.className = "ok";
  } catch (e) {
    // clipboard API blocked (non-secure context / iOS) — reveal + select fallback
    keyInput.value = k; keyInput.type = "text";
    if (keyReveal) keyReveal.textContent = "🙈";
    keyInput.select();
    keyStatus.textContent = "clipboard blocked — key shown; select and copy it";
  }
});

// Import: paste a key from the clipboard, then run the SAME validate+save path.
const keyPaste = document.getElementById("keyPaste");
if (keyPaste) keyPaste.addEventListener("click", async () => {
  let v = "";
  try { v = ((await navigator.clipboard.readText()) || "").trim(); } catch (e) { v = ""; }
  if (!v) {
    keyStatus.textContent = "no text on clipboard — paste into the field and Save (iOS: long-press the field → Paste)";
    return;
  }
  keyInput.value = v;
  const saveBtn = document.getElementById("apiKeySave");
  if (saveBtn) saveBtn.click();   // validates via /auth/check, then persists
});

// ── self-serve "Get a key" (open registration — no invite needed) ─────
const selfReg = document.getElementById("selfRegister");
const selfNameInp = document.getElementById("selfName");
const selfRegStatus = document.getElementById("selfRegisterStatus");
const selfRegBtn = document.getElementById("selfRegisterBtn");

// Hide the panel once a key is saved (already have access).
function syncSelfRegister() {
  if (!selfReg) return;
  selfReg.style.display = getKey() ? "none" : "";
}
// Pre-fill the device name from the CONNECTED node's short name if known.
async function prefillNodeName() {
  if (!selfNameInp || !radioClient || !radioClient.myNodeNum) return;
  try {
    const r = await fetch(apiUrl("/nodes"), { headers: apiHeaders() });
    const nodes = await r.json();
    const me = (nodes || []).find((n) => (n.node_num >>> 0) === (radioClient.myNodeNum >>> 0));
    if (me && (me.short_name || me.long_name)) {
      const nm = (me.short_name || me.long_name).trim();
      if (nm) selfNameInp.value = nm;
    }
  } catch (_e) { /* leave whatever is typed */ }
}
selfRegBtn && selfRegBtn.addEventListener("click", async () => {
  const name = (selfNameInp.value || "").trim() || "wardriver";
  selfRegBtn.disabled = true;
  selfRegStatus.textContent = "registering…"; selfRegStatus.className = "wait";
  try {
    const r = await fetch(apiUrl("/register"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    const j = await r.json().catch(() => ({}));
    if (!j.ok) {
      selfRegStatus.textContent = (j.message || j.error || "registration failed");
      selfRegStatus.className = "err";
      return;
    }
    // Auto-save the returned secret -> retained across sessions (localStorage).
    localStorage.setItem("wardriving-api-key", j.secret);
    keyInput.value = j.secret;
    keyInput.type = "text";                 // reveal the fresh key — never unreadable
    if (keyReveal) keyReveal.textContent = "🙈";
    keyStatus.textContent = "key issued ✓ — tap ⧉ Export to copy it elsewhere";
    keyStatus.className = "ok";
    selfRegStatus.textContent = `got key ✓ (${j.name})`;
    selfRegStatus.className = "ok";
    // Remember the registered device name so reports attribute to THIS client
    // (/client/me + per-device leaderboard rows) instead of a shared "pwa-client".
    if (j.name) localStorage.setItem("wardriving-device-name", String(j.name));
    syncSelfRegister();
    } catch (e) {
    selfRegStatus.textContent = "registration failed (network?)";
    selfRegStatus.className = "err";
  } finally {
    selfRegBtn.disabled = false;
  }
});
syncSelfRegister();
if (selfNameInp && selfNameInp.value === "" && radioClient) prefillNodeName();

// ── history playback slider ───────────────────────────────────────────
let histRange = { min: 0, max: 0 };
let histViewing = false;   // pause refreshGrid() while scrubbing history
async function initHistSlider() {
  const slider = document.getElementById("histSlider");
  if (!slider) return;
  try {
    const h = await (await fetch(apiUrl("/health"))).json();
    const r = h.obs_ts || { min: 0, max: 0 };
    histRange = r;
    slider.min = r.min;
    slider.max = r.max || Date.now();
    slider.value = slider.max;
  } catch (e) {}
  slider.oninput = async () => {
    const at = Number(slider.value);
    const label = document.getElementById("histLabel");
    const isNow = at >= (histRange.max || Date.now());
    histViewing = !isNow;
    if (label) label.textContent = isNow ? "now" : "viewing " + new Date(at).toLocaleString(undefined, { month:"short", day:"numeric", hour:"2-digit", minute:"2-digit" });
    try {
      const r = await fetch(apiUrl("/grid?at=" + at));
      const cells = await r.json();
      const features = cells.map((cc) => ({
        type: "Feature",
        geometry: {
          type: "Polygon",
          coordinates: [[
            cellToLonLat(cc.cell_x, cc.cell_y, cc.cell_size, gridRefLat()),
            cellToLonLat(cc.cell_x + 1, cc.cell_y, cc.cell_size, gridRefLat()),
            cellToLonLat(cc.cell_x + 1, cc.cell_y + 1, cc.cell_size, gridRefLat()),
            cellToLonLat(cc.cell_x, cc.cell_y + 1, cc.cell_size, gridRefLat()),
            cellToLonLat(cc.cell_x, cc.cell_y, cc.cell_size, gridRefLat()),
          ]],
        },
        properties: {
          status: cc.status, n: cc.sample_count, q: cc.quality ?? 0,
          t: cc.last_ts ?? 0, rssi: cc.max_rssi, snr: cc.max_snr,
          color: cellColor(cc), opacity: cc.opacity ?? 0.10,
        },
      }));
      const src = map && map.getSource("grid");
      if (src) src.setData({ type: "FeatureCollection", features });
    } catch (e) {}
  };
}
initHistSlider();




// ══════════════════════════════════════════════════════════════════════
// Gap-analysis features (v37): F2 noise, F3 offline queue + follow-me,
// F4 filters/grid modes (client), F5 leaderboard, F6 sweep view, F7 boundary,
// F9 palettes, F1 LOS tool, F10 sessions.
// ══════════════════════════════════════════════════════════════════════

// ── F9: color-vision palettes ─────────────────────────────────────────
const PALETTES = {
  default:      { 1: "#1e7e34",  5: "#17a2b8", 2: "#fd7e14", 3: "#6c757d", 6: "#6f42c1", 7: "#20c997", 8: "#0d9488", 9: "#fadb14", 10: "#ff69b4", 0: "#bd2130", 11: "#9db4c0" },
  deuteranopia: { 1: "#0072b2", 5: "#56b4e9", 2: "#e69f00", 3: "#999999", 6: "#cc79a7", 7: "#009e73", 10: "#ff69b4", 0: "#d55e00", 11: "#9db4c0" },
  protanopia:   { 1: "#0072b2", 5: "#56b4e9", 2: "#e69f00", 3: "#999999", 6: "#aa4499", 7: "#44aa99", 10: "#ff69b4", 0: "#882255", 11: "#9db4c0" },
  tritanopia:   { 1: "#0072b2", 5: "#66ccee", 2: "#ee6677", 3: "#999999", 6: "#aa3377", 7: "#228833", 10: "#ff69b4", 0: "#ccbb44", 11: "#9db4c0" },
  mono:         { 1: "#111111", 5: "#555555", 2: "#888888", 3: "#bbbbbb", 6: "#333333", 7: "#666666", 10: "#ff69b4", 0: "#dd0000", 11: "#9db4c0" },
};
let activePalette = localStorage.getItem("wardriving-palette") || "default";

function paletteColors() {
  return PALETTES[activePalette] || PALETTES.default;
}

function applyPaletteToMap() {
  if (!map || !map.getLayer("grid-fill")) return;
  const p = paletteColors();
  // Per-cell colour is computed on the feature (cellColor) so continuous
  // overlays work; the status palette still drives the categorical default
  // and the legend swatches. Paint just reads the precomputed colour.
  map.setPaintProperty("grid-fill", "fill-color", ["get", "color"]);
  // legend swatches follow the palette too (status overlay legend). Labels are
  // matched by prefix; alt palettes omit some rungs (8/9) — undefined colors
  // are ignored by CSS, leaving the shipped HTML color.
  // Rows are in DISPLAY (rainbow) order; this map is label-prefix -> status
  // (the RANK axis, ladder order, is untouched). "Pink" re-colors both the
  // Co-travel status row and the skip-dot row — every palette pins 10 to
  // #ff69b4, so the skip row's color is unchanged by construction.
  const legendMap = { Red: 0, Yellow: 9, Green: 1, Teal: 8, Cyan: 5, Purple: 6, Pink: 10, Gray: 3, STD: 11 };
  document.querySelectorAll(".legend .sw").forEach((sw) => {
    const txt = sw.parentElement.textContent.trim();
    for (const [label, st] of Object.entries(legendMap)) {
      if (txt.startsWith(label)) sw.style.background = p[st];
    }
  });
}

const paletteSel = $("paletteSelect");
paletteSel.value = activePalette;
paletteSel.addEventListener("change", () => {
  activePalette = paletteSel.value;
  localStorage.setItem("wardriving-palette", activePalette);
  applyPaletteToMap();
  refreshGrid();   // re-bake per-cell colours under the new palette (cellColor)
});

// ── F4 client side: grid resolution + filter chips ────────────────────
const gridState = {
  size: localStorage.getItem("wardriving-gridsize") || "300",
  actors: JSON.parse(localStorage.getItem("wardriving-filters") || "[]"),  // ["0xabc"]
  statuses: [],    // empty = all
  minq: parseInt(localStorage.getItem("wardriving-minq") || "0", 10) || 0,  // effective-coverage floor 0-3
  minSamples: parseInt(localStorage.getItem("wardriving-minSamples") || "0", 10) || 0,  // sample floor
  // consumed-hops ceiling 0..7 ("" = all). 0 = direct-only evidence. Rows with
  // unknown hops always pass (t_fe41818e — named for the column's meaning:
  // relays CONSUMED, not the packet's hop budget).
  consumedHops: localStorage.getItem("wardriving-consumedHops") || "",  // "" = no filter
  overlay: localStorage.getItem("wardriving-overlay") || "status",  // status|effective|signal|pingage
  spectrum: localStorage.getItem("wardriving-spectrum") || "rg",    // rg (red→green) | rb (red→blue)
};

// hex colour lerp + helpers for the continuous overlays (signal/pingage/effective).
function hexLerp(a, b, t) {
  const p = (h) => [parseInt(h.slice(1, 3), 16), parseInt(h.slice(3, 5), 16), parseInt(h.slice(5, 7), 16)];
  const ca = p(a), cb = p(b);
  const c = ca.map((v, i) => Math.round(v + (cb[i] - v) * Math.max(0, Math.min(1, t))));
  return `rgb(${c[0]},${c[1]},${c[2]})`;
}
// The two "strong" spectrum endpoints (weak is always red).
const SPECTRUM = { rg: ["#e74c3c", "#27ae60"], rb: ["#e74c3c", "#2e86de"] };
const RSSI_WEAK = -118, RSSI_STRONG = -45;   // dBm; stronger = higher
const AGE_FRESH = 0, AGE_STALE = 48 * 3600 * 1000;  // ms; < fresh is current, > stale is grey

// Cell colour = the SERVED status, single source of truth (user 2026-10-11:
// dots are truth, cells = top recorded dot in the area, GeoJSON must match
// what is painted). The old client-leg override (confirmationColor) painted
// local ack/heard flags on top of the served status, so the client showed
// purple tiles while the GeoJSON said red — a second source of truth. The
// flags are POSTed to the server (postClientFlag), the server's ladder is
// monotone (heard cell stays purple through later timeouts), so serving the
// status IS the top recorded dot. Only the continuous overlays (effective/
// signal/pingage) still override, and only when they have data.
function cellColor(c) {
  const pal = paletteColors();
  const base = (st) => pal[st] || "#6c757d";
  switch (gridState.overlay) {
    case "effective": {
      const t = (c.quality ?? 0) / 3;
      return hexLerp(SPECTRUM[gridState.spectrum][0], SPECTRUM[gridState.spectrum][1], t);
    }
    case "signal": {
      const r = c.max_rssi;
      if (r == null) return base(c.status);
      const t = (r - RSSI_WEAK) / (RSSI_STRONG - RSSI_WEAK);
      return hexLerp(SPECTRUM[gridState.spectrum][0], SPECTRUM[gridState.spectrum][1], t);
    }
    case "pingage": {
      const ts = c.last_ts ?? 0;
      if (!ts) return base(c.status);
      const age = Date.now() - ts;
      if (age <= AGE_FRESH) return SPECTRUM[gridState.spectrum][1];       // just now → strong
      if (age >= AGE_STALE) return "rgba(148,163,184,0.45)";              // ancient → faded
      const t = 1 - ((age - AGE_FRESH) / (AGE_STALE - AGE_FRESH));
      return hexLerp(SPECTRUM[gridState.spectrum][0], SPECTRUM[gridState.spectrum][1], t);
    }
    default:
      return base(c.status);
  }
}

function buildGridQuery(base) {
  const q = new URLSearchParams();
  if (base && base.at) q.set("at", base.at);
  if (gridState.size !== "300") q.set("size", gridState.size);
  for (const a of gridState.actors) q.append("actor", a.startsWith("0x") ? a : "0x" + a);
  if (gridState.statuses.length) q.set("status", gridState.statuses.join(","));
  if (gridState.minq > 0) q.set("minq", String(gridState.minq));
  if (gridState.minSamples > 0) q.set("min_samples", String(gridState.minSamples));
  if (gridState.consumedHops !== "" && gridState.consumedHops != null) q.set("consumed_hops", String(gridState.consumedHops));
  const s = q.toString();
  return s ? "?" + s : "";
}

function renderFilterChips() {
  const wrap = $("filterChips");
  wrap.innerHTML = "";
  const chips = [];
  if (gridState.size === "100") chips.push(["100m", null]);
  if (gridState.minq > 0) chips.push(["quality≥" + gridState.minq, () => {
    gridState.minq = 0;
    persistFilters(); refreshGrid();
  }]);
  if (gridState.minSamples > 0) chips.push(["samples≥" + gridState.minSamples, () => {
    gridState.minSamples = 0;
    persistFilters(); refreshGrid();
  }]);
  if (gridState.consumedHops !== "" && gridState.consumedHops != null) chips.push(["≤" + gridState.consumedHops + " hop" + (gridState.consumedHops === "1" ? "" : "s") + " (consumed)", () => {
    gridState.consumedHops = "";
    persistFilters(); refreshGrid();
  }]);
  if (gridState.overlay !== "status") {
    const labels = { effective: "effective", signal: "signal", pingage: "ping-age" };
    chips.push([labels[gridState.overlay] || gridState.overlay, () => {
      gridState.overlay = "status";
      persistFilters(); refreshGrid();
    }]);
  }
  for (const a of gridState.actors) chips.push([a, () => {
    gridState.actors = gridState.actors.filter((x) => x !== a);
    persistFilters(); refreshGrid();
  }]);
  for (const st of gridState.statuses) chips.push(["status:" + st, () => {
    gridState.statuses = gridState.statuses.filter((x) => x !== st);
    persistFilters(); refreshGrid();
  }]);
  $("filterCount").textContent = chips.length ? `(${chips.length})` : "";
  if (!chips.length) { wrap.textContent = "none"; return; }
  for (const [label, onRemove] of chips) {
    const chip = document.createElement("span");
    chip.style.cssText = "display:inline-flex;align-items:center;gap:4px;background:var(--btn-on);color:#fff;border-radius:10px;padding:2px 8px;font-size:11px";
    chip.innerHTML = escapeHtml(label) + (onRemove ? ' <b style="cursor:pointer">×</b>' : "");
    if (onRemove) chip.querySelector("b").onclick = onRemove;
    wrap.appendChild(chip);
  }
}

function persistFilters() {
  localStorage.setItem("wardriving-gridsize", gridState.size);
  localStorage.setItem("wardriving-filters", JSON.stringify(gridState.actors));
  localStorage.setItem("wardriving-minq", String(gridState.minq));
  localStorage.setItem("wardriving-minSamples", String(gridState.minSamples));
  localStorage.setItem("wardriving-consumedHops", String(gridState.consumedHops));
  localStorage.setItem("wardriving-overlay", gridState.overlay);
  localStorage.setItem("wardriving-spectrum", gridState.spectrum);
  renderFilterChips();
}

$("gridSizeSelect").value = gridState.size;
$("gridSizeSelect").addEventListener("change", () => {
  gridState.size = $("gridSizeSelect").value;
  persistFilters();
  refreshGrid();
});
const covBtn = document.getElementById("coverageOnlyBtn");
if (covBtn) {
  covBtn.classList.toggle("on", coverageOnly);
  covBtn.textContent = coverageOnly ? "🖼 Coverage only: on" : "🖼 Coverage only: off";
  covBtn.addEventListener("click", () => setCoverageOnly(!coverageOnly));
}
const topoBtn = document.getElementById("topoLinksBtn");
if (topoBtn) {
  topoBtn.classList.toggle("on", neighborLinksOn);
  topoBtn.textContent = neighborLinksOn ? "🕸 Neighbor links: on" : "🕸 Neighbor links: off";
  topoBtn.addEventListener("click", () => setNeighborLinks(!neighborLinksOn));
}
const gapsBtn = document.getElementById("gapsBtn");
if (gapsBtn) {
  gapsBtn.classList.toggle("on", gapsOn);
  gapsBtn.textContent = gapsOn ? "🕳 Dead zones: on" : "🕳 Dead zones: off";
  gapsBtn.addEventListener("click", () => setGaps(!gapsOn));
}
const projBtn = document.getElementById("projBtn");
if (projBtn) {
  projBtn.classList.toggle("on", projOn);
  projBtn.textContent = projOn ? "🛰 Predicted reach: on" : "🛰 Predicted reach: off";
  projBtn.addEventListener("click", () => setProjection(!projOn));
}
const navBtn = document.getElementById("navBtn");
if (navBtn) {
  navBtn.classList.toggle("on", navOn);
  navBtn.textContent = navOn ? "🛣 Coverage route: on" : "🛣 Coverage route: off";
  navBtn.addEventListener("click", () => setNav(!navOn));
}
const minqSelect = document.getElementById("minqSelect");
if (minqSelect) {
  minqSelect.value = String(gridState.minq);
  const minqInfo = document.getElementById("minqInfo");
  const fmtQ = (n) => n === 3 ? "best (confirmed BIDIR)" : n === 2 ? "good (RX/DISC)" : n === 1 ? "heard+" : "all cells";
  if (minqInfo) minqInfo.textContent = fmtQ(gridState.minq);
  minqSelect.addEventListener("change", () => {
    const v = parseInt(minqSelect.value, 10) || 0;
    gridState.minq = Math.max(0, Math.min(3, v));
    persistFilters();
    if (minqInfo) minqInfo.textContent = fmtQ(gridState.minq);
    refreshGrid();
  });
}
const consumedHopsSelect = document.getElementById("consumedHopsSelect");
if (consumedHopsSelect) {
  consumedHopsSelect.value = String(gridState.consumedHops);
  consumedHopsSelect.addEventListener("change", () => {
    gridState.consumedHops = consumedHopsSelect.value;   // "" = all; "0".."7" ceiling
    persistFilters();
    refreshGrid();
  });
}

// ── G3 round: overlay mode + spectrum + min-sample floor ──────────────
const overlaySelect = document.getElementById("overlaySelect");
if (overlaySelect) {
  overlaySelect.value = ["status", "effective", "signal", "pingage"].includes(gridState.overlay) ? gridState.overlay : "status";
  overlaySelect.addEventListener("change", () => {
    gridState.overlay = overlaySelect.value;
    persistFilters();
    refreshGrid();
  });
}
const spectrumSelect = document.getElementById("spectrumSelect");
if (spectrumSelect) {
  spectrumSelect.value = gridState.spectrum;
  spectrumSelect.addEventListener("change", () => {
    gridState.spectrum = spectrumSelect.value;
    persistFilters();
    refreshGrid();   // re-bake continuous colours under the new spectrum
  });
}
const minSamplesSelect = document.getElementById("minSamplesSelect");
if (minSamplesSelect) {
  minSamplesSelect.value = String(gridState.minSamples);
  minSamplesSelect.addEventListener("change", () => {
    gridState.minSamples = parseInt(minSamplesSelect.value, 10) || 0;
    persistFilters();
    refreshGrid();
  });
}
$("filterApply").addEventListener("click", () => {
  const v = ($("filterActor").value || "").trim();
  if (!v) return;
  if (!gridState.actors.includes(v)) gridState.actors.push(v);
  $("filterActor").value = "";
  persistFilters();
  refreshGrid();
});
renderFilterChips();

// status-filter segmented control (all / confirmed / heard)
const STATUS_SEG = [
  { label: "All", ids: [] },
  { label: "Proven", ids: [1] },       // BIDIR only
  { label: "Heard+", ids: [1, 5] },    // BIDIR + RX
];
function renderStatusSeg() {
  const seg = $("statusFilterSeg");
  seg.innerHTML = STATUS_SEG.map((s, i) =>
    `<button data-i="${i}" class="${JSON.stringify(s.ids) === JSON.stringify(gridState.statuses) ? "on" : ""}">${s.label}</button>`).join("");
  seg.querySelectorAll("button").forEach((b) => b.addEventListener("click", () => {
    gridState.statuses = STATUS_SEG[Number(b.dataset.i)].ids;
    renderStatusSeg();
    refreshGrid();
  }));
}
renderStatusSeg();

// ── F7: region boundary layer ────────────────────────────────────────
async function loadBoundary() {
  try {
    const regions = await (await fetch(apiUrl("/regions"))).json();
    const withB = regions.find((r) => r.has_boundary);
    if (!withB) return;
    const g = await (await fetch(apiUrl(`/regions/${withB.id}/boundary`))).json();
    if (!map.getSource("boundary")) {
      map.addSource("boundary", { type: "geojson", data: g });
      map.addLayer({
        id: "boundary-line", type: "line", source: "boundary",
        paint: { "line-color": "#8b5cf6", "line-width": 2, "line-dasharray": [2, 2] },
      }, "grid-fill");
    } else {
      map.getSource("boundary").setData(g);
    }
  } catch (e) { /* no boundary — fine */ }
}

// ── F2: noise floor sparkline ─────────────────────────────────────────
// Client-side noise buffer: ambient floor baseline derived from the paired
// radio's heard packet rxRssi (quiet-time heuristic, mirroring the server's
// F2 estimator). Only populated while the client radio is connected.
const clientNoiseBuf = [];          // [{t, dbm}] — used when client radio connected
const CLIENT_NOISE_WINDOW_MS = 120000; // ~2 min of heard packets
function clientNoiseEstimate() {
  if (!clientNoiseBuf.length) return null;
  // Quiet-time baseline: minimum recent reading is the best floor proxy available
  return Math.min(...clientNoiseBuf.map((e) => e.dbm));
}
async function refreshNoise() {
  const cv = $("noiseCanvas");
  const ctx = cv.getContext("2d");
  ctx.clearRect(0, 0, cv.width, cv.height);
  const info = $("noiseInfo");
  const label = $("noiseLabel");
  const clientConnected = !!(radioClient && radioClient.isConnected);

  const draw = (rows) => {
    if (!rows.length) { info.textContent = "no readings yet"; return; }
    const vals = rows.map((r) => r.dbm);
    const rawMn = Math.min(...vals), rawMx = Math.max(...vals);
    // Pad the range a bit and snap to even dBm so axis ticks are readable and the
    // upper/lower markers sit inside the plot (not flush against the edges).
    const pad = Math.max(1.5, (rawMx - rawMn) * 0.10);
    const mn = Math.floor((rawMn - pad) / 2) * 2;
    const mx = Math.ceil((rawMx + pad) / 2) * 2;
    const span = Math.max(2, mx - mn);
    const isDark = document.documentElement.dataset.theme === "dark";
    const GUT = 24;                            // left gutter reserved for tick labels
    const plotW = cv.width - GUT - 6;          // plot area width (leave right edge)
    const axisColor = isDark ? "rgba(160,170,180,0.55)" : "rgba(120,128,138,0.6)";
    const markColor = isDark ? "rgba(255,255,255,0.5)" : "rgba(60,70,80,0.5)";
    const accent = getComputedStyle(document.documentElement).getPropertyValue("--accent") || "#4ade80";
    const yOf = (dbm) => cv.height - ((dbm - mn) / span) * (cv.height - 8) - 4;

    // ── Y axis: faint gridlines + dBm tick labels (left gutter) ──────────
    // Pick a tick step that yields a readable scale (2/4/6/10… even steps).
    const tickBase = Math.max(2, Math.ceil(span / 5 / 2) * 2);
    ctx.font = "8px sans-serif";
    ctx.fillStyle = axisColor;
    ctx.strokeStyle = axisColor;
    ctx.lineWidth = 1;
    ctx.setLineDash([2, 2]);
    for (let t = Math.ceil(mn / tickBase) * tickBase; t <= mx; t += tickBase) {
      const y = Math.round(yOf(t)) + 0.5;
      ctx.beginPath();
      ctx.moveTo(GUT, y); ctx.lineTo(GUT + plotW, y);
      ctx.stroke();
      ctx.fillText(String(t), 2, y + 3);
    }
    ctx.setLineDash([]);

    // ── Main data line ────────────────────────────────────────────────────
    ctx.strokeStyle = accent;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    rows.forEach((r, i) => {
      const x = GUT + (i / Math.max(1, rows.length - 1)) * plotW;
      const y = yOf(r.dbm);
      i ? ctx.lineTo(x, y) : ctx.moveTo(x, y);
    });
    ctx.stroke();

    // ── Upper / lower value markers: dashed guide + value label at the ───
    // observed max & min, drawn up to the right-side label column.
    for (const [dbm, lbl] of [[rawMx, Math.round(rawMx)], [rawMn, Math.round(rawMn)]]) {
      const y = Math.round(yOf(dbm)) + 0.5;
      ctx.strokeStyle = markColor;
      ctx.lineWidth = 1;
      ctx.setLineDash([4, 3]);
      ctx.beginPath();
      ctx.moveTo(GUT, y); ctx.lineTo(GUT + plotW, y);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = isDark ? "#e6e6e6" : "#444";
      ctx.fillText(String(lbl), GUT + plotW + 2, y + 3);
    }
  };

  // Option (a): when the CLIENT radio is connected, show ITS floor, not the server's.
  if (clientConnected) {
    label.textContent = "Noise floor · client radio";
    const est = clientNoiseEstimate();
    if (est == null) {
      info.textContent = "listening for client radio noise…";
      return;
    }
    draw(clientNoiseBuf.slice(-120).map((e) => ({ dbm: e.dbm })));
    info.textContent = `${est.toFixed(0)} dBm (client radio floor)`;
    return;
  }

  // Fallback: server node floor, clearly labelled so it isn't mistaken for local.
  label.textContent = "Noise floor · server node";
  try {
    const j = await (await fetch(apiUrl("/noise"))).json();
    const rows = j.readings.slice(-120);
    draw(rows);
    const s = j.summary || {};
    const dev = (s.baseline_dbm != null && s.latest_dbm != null) ? ` (${s.latest_dbm > s.baseline_dbm ? "+" : ""}${(s.latest_dbm - s.baseline_dbm).toFixed(1)} vs baseline)` : "";
    info.textContent = `${s.latest_dbm ?? "?"} dBm now · base ${Math.round(s.baseline_dbm ?? NaN)}${dev}`;
  } catch (e) {
    info.textContent = "noise err";
  }
}
setInterval(refreshNoise, 60000);

// ── Leaderboard panel (explored / confirmed / recon) ───────────────────
// Rows already encode the top-4+you / top-5 rule server-side, so this just
// renders them in order. me= is this radio's node when known, else omitted
// (top-5 view). Never fabricate — show exactly what the server returns.
async function refreshLeaderboard() {
  const el = $("leaderboardList");
  if (!el) return;
  try {
    const me = (radioClient && radioClient.myNodeNum) ? (radioClient.myNodeNum >>> 0) : null;
    const j = await (await fetch(apiUrl("/leaderboards" + (me != null ? "?me=" + me : "")))).json();
    const B = (j && j.boards) || {};
    const order = ["explored", "confirmed", "recon"];
    let html = "";
    for (const k of order) {
      const b = B[k];
      if (!b || !Array.isArray(b.rows) || !b.rows.length) continue;
      const title = b.title || k;
      html += `<div style="margin:7px 0 2px"><b>${escapeHtml(String(title))}</b>`;
      html += b.rows.map((r) => {
        const hex = (r.node != null ? "0x" + (r.node >>> 0).toString(16) : "?");
        const nm = r.you ? "You" : escapeHtml(String(r.name || hex));
        const label = `<span${r.you ? ' style="color:var(--btn-on);font-weight:700"' : ""}>${nm}</span>`;
        const line = (r.rank == null)
          ? `${label} — unranked (${r.value} ${escapeHtml(String(b.unit || ""))})`
          : `${r.rank}. ${label} — ${r.value} ${escapeHtml(String(b.unit || ""))}`;
        return `<div style="padding:1px 0">${line}</div>`;
      }).join("");
      html += `<div style="color:var(--muted,#8a8f98);font-size:11px">of ${b.total_participants || 0}</div></div>`;
    }
    el.innerHTML = html || "no leaderboard data yet";
  } catch (e) { el.textContent = "leaderboard unavailable"; }
}
refreshLeaderboard();
setInterval(refreshLeaderboard, 300000);

// ── /client/me: this device's own contribution dashboard ───────────────
async function refreshMyContributions() {
  const el = document.getElementById("myContributions");
  if (!el) return;
  const deviceName = localStorage.getItem("wardriving-device-name");
  // Only meaningful once a device has registered its own name/identity.
  if (!deviceName || !String(deviceName).trim()) { el.textContent = "register a device key to see your contributions"; return; }
  try {
    const name = encodeURIComponent(String(deviceName).trim());
    const j = await (await fetch(apiUrl("/contributions/" + name))).json();
    if (j.ok !== true) { el.textContent = "contribution data unavailable"; return; }
    const m = j.mine || {};
    const tot = j.map_totals || {};
    const myCells = m.first_mapped_cells ?? 0;
    const obs = m.observations ?? 0;
    el.innerHTML =
      `<b>Me (${escapeHtml(String(deviceName).trim())})</b> — ${myCells} of ${tot.first_mapped_cells ?? 0} first-mapped cells` +
      (j.rank ? ` · rank #${j.rank} of ${tot.mappers ?? 0}` : "") +
      ` · ${obs} obs`;
  } catch (e) {
    el.textContent = "contribution data unavailable";
  }
}
refreshMyContributions();
setInterval(refreshMyContributions, 300000);

// ── F6: scheduled traceroute sweep readout (visible panel) ─────────────
async function refreshSweepInfo() {
  const el = document.getElementById("sweepInfo");
  if (!el) return;
  try {
    const j = await (await fetch(apiUrl("/sweeps"))).json();
    const sw = (j.sweeps || []).slice(0, 5);
    if (!sw.length) { el.textContent = "no sweep results yet (sweeper may be off)"; return; }
    const okN = sw.filter((s) => s.ok).length;
    const last = sw[0];
    const when = last.ts ? new Date(last.ts).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" }) : "?";
    el.textContent = `recent: ${okN}/${sw.length} ok · last @ ${when} (hops ${last.hops ?? "?"})`;
  } catch (e) {
    el.textContent = "sweep data unavailable";
  }
}
refreshSweepInfo();
setInterval(refreshSweepInfo, 300000);

// ── F3: offline report queue (IndexedDB-free: localStorage ring) ──────
const QUEUE_KEY = "wardriving-report-queue";
function queueGet() {
  try { return JSON.parse(localStorage.getItem(QUEUE_KEY) || "[]"); } catch (e) { return []; }
}
function queueSet(q) { localStorage.setItem(QUEUE_KEY, JSON.stringify(q.slice(-500))); }

function queueReport(payload) {
  const q = queueGet();
  q.push({ ...payload, queued_at: Date.now() });
  queueSet(q);
  updateQueueBadge();
}

function updateQueueBadge() {
  const n = queueGet().length;
  const el = $("queueInfo");
  if (el) el.textContent = n ? `⏳ ${n} report(s) queued offline` : "";
  renderStatusPill();   // ⏳ queued segment
}

async function flushQueue() {
  const q = queueGet();
  if (!q.length) return;
  const remaining = [];
  for (const item of q) {
    try {
      const r = await fetch(apiUrl("/report"), {
        method: "POST", headers: apiHeaders(),
        body: JSON.stringify({ ...item, ts: item.ts || Date.now() }),
      });
      if (r.status === 401 || r.status === 429 || r.status >= 500) {
        remaining.push(item);   // keep for later; don't lose data
      }
      // 200/400 → consumed or permanently rejected; drop either way
    } catch (e) {
      remaining.push(item);     // still offline
    }
  }
  queueSet(remaining);
  updateQueueBadge();
  if (q.length && !remaining.length) {
    refreshGrid();   // repaint grid colors with the just-flushed client data
    flashStatusPill(`✓ flushed ${q.length} queued report(s)`, "ok", 2500);
  }
}

// ── Live status pill (the lower-left map corner) ──────────────────────────
// v160: this element used to be a hardcoded <div id="status">idle</div> whose
// ONLY writer was the offline-flush confirmation above, so it read "idle"
// permanently and conveyed nothing. It now shows real client state:
//   🔌 transport | survey on/off | ±Nft or fix…/no fix | ⚠ offline | ⏳ N queued
// Every value is read from the authoritative source (radioClient.isConnected /
// .transport, survey.mode, _gpsLocked + _clientAcc, navigator.onLine,
// queueGet()). Nothing is inferred and nothing is cached — an unknown state
// renders as "no radio" / "no fix" rather than a reassuring lie.
// The flush confirmation is kept as a temporary override so that existing
// feedback still works.
let _statusFlash = null;   // {text, cls, until} — transient override
let _statusKey = "";       // last painted paint-key (skip redundant DOM writes)

function _statusSeg(text, cls) {
  const s = document.createElement("span");
  s.textContent = text;
  if (cls) s.className = cls;
  return s;   // .ok/.err/.wait reuse the existing colour classes
}

// Build the pill's segment list. Pure: no DOM, no side effects — this is what
// tests and the renderer both read.
function statusPillModel(nowMs) {
  const now = nowMs || Date.now();
  const segs = [];
  if (_statusFlash && now < _statusFlash.until)
    return [{ text: _statusFlash.text, cls: _statusFlash.cls || "ok" }];

  // 1. radio link
  const rc = (typeof radioClient !== "undefined") ? radioClient : null;
  if (rc && rc.isConnected) segs.push({ text: `🔌 ${rc.transport || "radio"}`, cls: "ok" });
  else segs.push({ text: "○ no radio", cls: "" });

  // 2. survey mode (active = auto-polling; passive = manual "Ping now" only)
  segs.push(survey.mode === "active"
    ? { text: "survey on", cls: "ok" }
    : { text: "survey off", cls: "" });

  // 3. GPS fix quality
  // P33 (US units): the pill shows FEET. _clientAcc stays metres internally;
  // only the display converts. The 80 m lock gate is unchanged.
  if (_gpsLocked) segs.push({ text: `±${Math.round((_clientAcc || 0) * 3.28084)} ft`, cls: "ok" });
  else if (_gpsFixCount > 0) segs.push({ text: "fix…", cls: "wait" });
  else segs.push({ text: "no fix", cls: "" });

  // 4. connectivity + offline queue
  if (navigator.onLine === false) segs.push({ text: "⚠ offline", cls: "err" });
  const nq = (typeof queueGet === "function") ? queueGet().length : 0;
  if (nq) segs.push({ text: `⏳ ${nq} queued`, cls: "wait" });
  return segs;
}

// Mobile only: the legend sits in the same bottom-left/bottom-right band and is
// tall enough to COVER the pill (measured: 28px overlap at 390px wide). Stack
// the pill directly above the legend while it is visible, and fall back to the
// CSS offset when it is hidden (tapping the active Map tab toggles it). Both
// elements share the same base offset, so the legend's own bottom edge is the
// anchor. No-op on desktop where they are on opposite sides.
function layoutStatusPill() {
  const el = $("status");
  if (!el) return;
  if (!window.matchMedia("(max-width: 480px)").matches) { el.style.bottom = ""; return; }
  const lg = document.querySelector(".legend");
  if (!lg || lg.classList.contains("collapsed") || !lg.offsetHeight) { el.style.bottom = ""; return; }
  const r = lg.getBoundingClientRect();
  const baseFromBottom = window.innerHeight - r.bottom;   // legend's bottom offset
  el.style.bottom = Math.round(baseFromBottom + r.height + 8) + "px";
}

function renderStatusPill() {
  const el = $("status");
  if (!el) return;
  try {
    layoutStatusPill();   // before the memo: position can change with no text change
    const segs = statusPillModel();
    const key = segs.map((s) => s.text + "\u0000" + s.cls).join("\u0001");
    if (key === _statusKey) return;   // no change -> no DOM churn
    _statusKey = key;
    el.textContent = "";
    segs.forEach((s) => el.appendChild(_statusSeg(s.text, s.cls)));
  } catch (e) {
    // A status readout must never break the map.
    if (typeof clientLog === "function") clientLog("status-pill-error", String(e && e.message || e));
  }
}

// Transient override (e.g. "✓ flushed 4 queued report(s)"), then back to live.
function flashStatusPill(text, cls, ms) {
  const dur = ms || 2500;
  _statusFlash = { text: text, cls: cls || "ok", until: Date.now() + dur };
  _statusKey = "";            // force a repaint past the memo
  renderStatusPill();
  setTimeout(() => { _statusKey = ""; renderStatusPill(); }, dur + 30);
}

// Repaint hooks: the pill is a pure function of state, so re-render whenever
// any of that state can change. The interval catches the rest (accuracy drift,
// queue growth from a background flush) at negligible cost — the memo makes a
// no-change tick a string compare only.
window.addEventListener("online", renderStatusPill);
window.addEventListener("online", () => fetchLadder(true)); // network reconnect: force ladder refetch
window.addEventListener("offline", renderStatusPill);
window.addEventListener("resize", renderStatusPill);
setInterval(renderStatusPill, 2000);
// Re-stack when the legend is toggled (display:none -> size 0 still fires).
if (typeof ResizeObserver !== "undefined") {
  const lg = document.querySelector(".legend");
  if (lg) new ResizeObserver(() => renderStatusPill()).observe(lg);
}

// Debug/test hook (harmless, mirrors window.__rc): app.js is a module, so
// nothing here is reachable from the console otherwise. Lets an operator or a
// test read the exact model being painted and simulate a state without
// hardware. setRadio(null) reverts to "no radio".
window.__statusPill = {
  render: renderStatusPill,
  layout: layoutStatusPill,
  model: statusPillModel,
  flash: flashStatusPill,
  setRadio: (transport) => {
    radioClient = transport ? { transport: transport, isConnected: true } : null;
    renderStatusPill();
  },
  setGps: (lat, lon, accM) => { setLivePosition(lat, lon, accM); renderStatusPill(); },
  setSurveyMode: setSurveyMode,
};
window.addEventListener("online", flushQueue);
setInterval(flushQueue, 60000);

// hook postReport to fall back to the queue when the network fails
const _postReportOrig = postReport;
postReport = async function (lat, lon) {
  const res = await _postReportOrig(lat, lon);
  if (!res.ok && /network|failed/.test(res.msg)) {
    const actor = await reportActorNode();
    queueReport({ lat, lon, actor_node: actor, src: "app", app_id: reportAppId(), antenna: antennaWireValue() });
    return { ok: true, msg: "queued offline ⏳", actor };
  }
  return res;
};

// queue badge element (injected into the Drive pane)
(() => {
  const div = document.createElement("div");
  div.id = "queueInfo";
  div.className = "tileinfo";
  // #report no longer exists and no pane is .active at load since v151
  // (drawer starts closed) — anchor robustly or this throws and aborts
  // every later top-level handler in this module (broke Follow-me).
  const anchor = $("report") || document.querySelector(".pane[data-pane='drive']")
    || document.querySelector(".panel .pane") || document.body;
  anchor.after(div);
  updateQueueBadge();
})();

// ── F3: Follow-My-Location ────────────────────────────────────────────
// Persisted preference (Gregory ruling 2026-12-05, natives parity: iOS
// Parity.swift K.follow / Android Settings.kt KEY_FOLLOW "followMe", both
// explicit-taps-only per the 2026-10-25 rule). Default OFF (Android default):
// a first load must never silently start tracking the user's position.
const FOLLOW_KEY = "wardriving-followme";
let followMe = localStorage.getItem(FOLLOW_KEY) === "1";
let followWatchId = null;
let followZoomCells = 0;   // >0 → the next position fix also sets the zoom to
                           // fit this many grid cells across the viewport width

// Zoom level that fits `cells` grid squares across the viewport WIDTH at `lat`.
// Cell size follows the active grid size (gridState.size, in metres); standard
// Web-Mercator metres-per-pixel = 156543.03392·cos(lat)/2^zoom.
function gridZoomFor(lat, cells = 3) {
  const size = Number(gridState.size) || 300;
  const el = (map && map.getContainer) ? map.getContainer() : null;
  const widthPx = Math.max(160, (el && el.clientWidth) || 400);
  const metresPerPx = (cells * size) / widthPx;
  const z = Math.log2((156543.03392 * Math.cos((lat || 43) * Math.PI / 180)) / Math.max(0.01, metresPerPx));
  return Math.max(2, Math.min(19, z));
}

// GPS jitter gate (vault task 2026-09-28, shipped v149): while stationary the
// fix stream jitters by several metres every ~4 s, and easing the camera to
// EVERY fix made the map (and every HTML node badge on it) pulse endlessly.
// The camera moves ONLY when the adopted position has actually moved —
// > FOLLOW_MIN_MOVE_M from the current camera center, or framing is armed.
// Pure + node-harness tested (tests/test_follow_jitter.py).
const FOLLOW_MIN_MOVE_M = 10;       // metres: camera re-centre threshold
const EARTH_R_M = 6371000;
function distanceM(lat1, lon1, lat2, lon2) {
  const rad = Math.PI / 180;
  const dLat = (lat2 - lat1) * rad;
  const dLon = (lon2 - lon1) * rad;
  const a = Math.sin(dLat / 2) ** 2 +
    Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin(dLon / 2) ** 2;
  return 2 * EARTH_R_M * Math.asin(Math.sqrt(a));
}
function shouldEaseToMap(camLat, camLon, lat, lon, armed, minM = FOLLOW_MIN_MOVE_M) {
  if (armed) return true;                                   // first fix after arming: frame it
  if (camLat == null || camLon == null) return true;     // no camera anchor yet
  return distanceM(camLat, camLon, lat, lon) > minM;
}

function _followFix(p) {
  // Camera follows the CURRENT fix (not the lagging adopted _client*, which
  // setLivePosition only advances later in this same tick — easing to it made
  // the camera one fix behind forever). Coarse fixes are imprecise (user rule
  // 2026-10-14): warn, move nothing. The jitter gate (vault task 09-28) keeps
  // the camera still while the adopted point wobbles < FOLLOW_MIN_MOVE_M.
  const lat = p.coords.latitude, lon = p.coords.longitude;
  const acc = p.coords.accuracy;
  if (isImpreciseFix(acc)) { setLivePosition(lat, lon, acc); return; }
  const armed = followZoomCells > 0;
  const cam = (map && map.getCenter) ? map.getCenter() : null;
  const camLat = cam ? cam.lat : null, camLon = cam ? cam.lng : null;
  const opts = { center: [lon, lat], duration: 800 };
  if (armed) {                        // first fix after arming: frame the view
    opts.zoom = gridZoomFor(lat, followZoomCells);
    followZoomCells = 0;
  }
  if (shouldEaseToMap(camLat, camLon, lat, lon, armed)) map.easeTo(opts);
  // Live tracking moves the royal-blue dot only — it does NOT leave a
  // breadcrumb. Breadcrumbs appear only at actual poll events
  // (manual report/ping, the active-mode survey poll, or an rx packet).
  setLivePosition(p.coords.latitude, p.coords.longitude, p.coords.accuracy);
}

// Turn follow-me on/off. Optional `cells`: frame the view to that many grid
// squares wide — applied immediately if we already have a fix, else on the
// first fix. Called ONLY by the manual toggle (Gregory ruling 2026-12-05:
// explicit taps only — the old radio-connect auto-arm was removed; the
// preference is persisted here so the choice survives reloads).
function setFollowMe(on, cells) {
  if (on && !navigator.geolocation) { followMe = false; updateFollowUI(); return; }
  followMe = !!on;
  try { localStorage.setItem(FOLLOW_KEY, followMe ? "1" : "0"); } catch (e) { /* private mode: session-only */ }
  updateFollowUI();
  if (followMe) {
    if (cells) {
      if (_gpsLocked && _clientLat != null && _clientLon != null) {
        map.easeTo({ center: [_clientLon, _clientLat], zoom: gridZoomFor(_clientLat, cells), duration: 800 });
      } else {
        followZoomCells = cells;                   // arm — first fix will frame it
      }
    }
    if (followWatchId == null) {
      followWatchId = navigator.geolocation.watchPosition(
        _followFix, () => {}, { enableHighAccuracy: true, maximumAge: 4000 },
      );
    }
  } else if (followWatchId != null) {
    navigator.geolocation.clearWatch(followWatchId);
    followWatchId = null;
  }
}

// Static toggle-switch UI for Follow my location (mirrors updateSurveyUI).
function updateFollowUI() {
  const noGps = !navigator.geolocation;
  const on = followMe && !noGps;
  const sw = $("followToggle");
  if (sw) { sw.classList.toggle("on", on); sw.setAttribute("aria-checked", String(on)); }
  const lo = $("slblFollowOff"), ln = $("slblFollowOn");
  if (lo) lo.classList.toggle("on", noGps || !followMe);
  if (ln) ln.classList.toggle("on", on);
  const st = $("followStatus");
  if (st) st.textContent = noGps ? "no GPS in browser"
    : (followMe ? "following your position" : "not following");
}

const followToggle = $("followToggle");
if (followToggle) followToggle.addEventListener("click", () => {
  if (!navigator.geolocation) { followMe = false; updateFollowUI(); return; }
  setFollowMe(!followMe);   // manual toggle keeps whatever zoom the user has
});
// Restored-state boot (persisted pref, Gregory ruling 2026-12-05): if the user
// had follow ON, re-arm the watch + camera framing now — with no radio fix yet
// this arms followZoomCells and the first fix frames it, exactly like a fresh
// toggle-on. updateFollowUI() then paints the restored switch state.
if (followMe) {
  followZoomCells = 3;   // natives' connect-time framing width, applied on first fix
  if (navigator.geolocation && followWatchId == null) {
    followWatchId = navigator.geolocation.watchPosition(
      _followFix, () => {}, { enableHighAccuracy: true, maximumAge: 4000 },
    );
  }
}
updateFollowUI();   // reflect the restored state (or off) and the no-GPS case on load

// ── F1: Line-of-Sight picker mode ─────────────────────────────────────
let losActive = false;
let losPoints = [];
const losBtn = $("losMode");
losBtn.addEventListener("click", () => {
  losActive = !losActive;
  losPoints = [];
  losBtn.textContent = `📐 LOS: ${losActive ? "pick 2 points…" : "off"}`;
  losBtn.classList.toggle("on", losActive);
  map.getCanvas().style.cursor = losActive ? "crosshair" : "";
});

// ── Jump to: Nominatim place search (deep-link companion) ─────────────
async function placeSearch(query) {
  const msg = $("placeMsg");
  const q = (query || "").trim();
  if (!q) return;
  msg.textContent = "searching…";
  try {
    const r = await fetch("https://nominatim.openstreetmap.org/search?format=json&limit=1&q=" + encodeURIComponent(q),
      { headers: { "Accept": "application/json" } });
    if (!r.ok) throw new Error("http " + r.status);
    const j = await r.json();
    if (!j.length) { msg.textContent = "no match"; return; }
    const lon = parseFloat(j[0].lon), lat = parseFloat(j[0].lat);
    map.flyTo({ center: [lon, lat], zoom: 13, essential: true });
    msg.textContent = j[0].display_name.slice(0, 60);
  } catch (e) {
    msg.textContent = "search failed";
  }
}
const placeSearchEl = document.getElementById("placeSearch");
const placeGoEl = document.getElementById("placeGo");
if (placeSearchEl && placeGoEl) {
  placeGoEl.addEventListener("click", () => placeSearch(placeSearchEl.value));
  placeSearchEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter") placeSearch(placeSearchEl.value);
  });
}

map.on("click", async (e) => {
  if (!losActive) return;
  losPoints.push([e.lngLat.lng, e.lngLat.lat]);
  if (losPoints.length < 2) {
    $("losMsg").textContent = `point 1 set — pick point 2`;
    return;
  }
  const pts = losPoints.slice(0, 2);
  await losRunCheck(pts);
  losPoints = [];
  losBtn.textContent = "📐 LOS: pick 2 points…";
});

// ── Link budget + Fresnel verdict on the LOS profile (kanban t_fa2b030d) ──
// Pure math MIRRORS wardriving/linkbudget.py — tests/test_linkbudget.py pins
// both against the same hand-computed FSPL/clearance/verdict values, so the
// two can never drift. The 7 RF budget fields recompute IN MEMORY from the
// cached profile (zero terrain refetch); only the 2 antenna-height fields
// (or new endpoints) refetch /api/los — heights ride the pre-existing ha/hb
// params. obstruction_m is ADDITIVE server-side: the ground_m−los_m fallback
// keeps the tool working against a server that predates it (the dev service
// is not restarted by this task).
let losLastProfile = null;  // last /api/los response (cache for recompute)
let losLastPts = null;      // last picked [lng,lat] pair (height-change refetch)

function losFsplDb(dKm, fMhz) {
  return 20 * Math.log10(dKm) + 20 * Math.log10(fMhz) + 32.45;
}
function losWavelengthM(fMhz) {
  return 299792458 / (fMhz * 1e6);
}
function losRxDbm(b, fsplDb) {
  return b.txDbm + b.txGain - b.txCable + b.rxGain - b.rxCable - fsplDb;
}
function losMarginDb(rxDbm, rxSensDbm) {
  return rxDbm - rxSensDbm;
}
function losFirstFresnelM(lambdaM, d1M, totalM) {
  if (totalM <= 0) return 0;
  const d1 = Math.min(Math.max(d1M, 0), totalM);
  return Math.sqrt(lambdaM * d1 * (totalM - d1) / totalM);
}
function losClearanceFrac(obstructionM, r1M) {
  if (r1M <= 0) return obstructionM <= 0 ? 1 : 0;
  return Math.min(1, 1 - obstructionM / r1M);
}
function losVerdictFromClearance(minClearance) {
  if (minClearance >= 0.6) return "clear";
  if (minClearance >= 0) return "marginal";
  return "obstructed";
}
function losPillHTML(verdict) {
  const c = { clear: "#4ade80", marginal: "#facc15", obstructed: "#f87171" }[verdict] || "#f87171";
  return `<span style="background:${c};color:#111;border-radius:8px;padding:1px 8px;font-weight:700">${(verdict || "?").toUpperCase()}</span>`;
}
function losComputeBudget(profile, b) {
  // profile = /api/los response; b = the 7 RF budget fields. Returns
  // {fsplDb, rxDbm, marginDb, minClearance, clearancePct, verdict, samples}
  // or null when the profile/inputs are unusable. PURE (no DOM, no module
  // state) so tests/test_linkbudget.py can extract it into node.
  if (!profile || !profile.ok || !Array.isArray(profile.profile) || !profile.profile.length) return null;
  if (!(b.fMhz > 0)) return null;
  const total = profile.total_distance_m || 0;
  const dKm = total / 1000;
  if (!(dKm > 0)) return null;
  const fspl = losFsplDb(dKm, b.fMhz);
  const rx = losRxDbm(b, fspl);
  const lam = losWavelengthM(b.fMhz);
  let minC = Infinity;
  const samples = profile.profile.map((s) => {
    const ob = (s.obstruction_m != null) ? s.obstruction_m : ((s.ground_m || 0) - (s.los_m || 0));
    const r1 = losFirstFresnelM(lam, s.dist_m || 0, total);
    const c = losClearanceFrac(ob, r1);
    if (c < minC) minC = c;
    return { distM: s.dist_m, obstructionM: ob, r1M: r1, clearance: c };
  });
  if (!isFinite(minC)) minC = 1;   // no samples → nothing to obstruct
  return {
    fsplDb: fspl, rxDbm: rx, marginDb: losMarginDb(rx, b.rxSens),
    minClearance: minC, clearancePct: Math.round(minC * 1000) / 10,
    verdict: losVerdictFromClearance(minC), samples: samples,
  };
}
function losReadBudget() {
  const n = (id) => { const el = $(id); return el ? parseFloat(el.value) : NaN; };
  return { txDbm: n("losBTxDbm"), txGain: n("losBTxGain"), txCable: n("losBTxCable"),
           rxGain: n("losBRxGain"), rxCable: n("losBRxCable"), rxSens: n("losBRxSens"),
           fMhz: n("losBFreq"), htA: n("losBHtA"), htB: n("losBHtB") };
}
function losRenderBudget() {
  const msg = $("losBudgetMsg");
  if (!msg) return;
  const r = losComputeBudget(losLastProfile, losReadBudget());
  if (!r || !isFinite(r.rxDbm) || !isFinite(r.marginDb)) {
    msg.textContent = "Pick 2 points with 📐 LOS; keep the budget fields numeric.";
    return;
  }
  msg.innerHTML = losPillHTML(r.verdict) +
    ` · FSPL ${r.fsplDb.toFixed(1)} dB · RX ${r.rxDbm.toFixed(1)} dBm · margin ${r.marginDb >= 0 ? "+" : ""}${r.marginDb.toFixed(1)} dB · Fresnel ${r.clearancePct.toFixed(0)}% clear`;
}
async function losRunCheck(pts) {
  // The ONE place /api/los is fetched: initial point picks AND height edits
  // (ha/hb ride the pre-existing params; form defaults 2/2 = server defaults).
  const b = losReadBudget();
  const ht = (v) => (isFinite(v) ? v : 2);
  const q = `pts=${pts.map((p) => p[1].toFixed(5) + "," + p[0].toFixed(5)).map(encodeURIComponent).join("%3B")}&ha=${ht(b.htA)}&hb=${ht(b.htB)}`;
  losBtn.textContent = "📐 LOS: checking…";
  try {
    const r = await fetch(apiUrl("/los?" + q));
    const j = await r.json();
    losLastProfile = j.ok ? j : null;  // cache for in-memory budget recompute (t_fa2b030d)
    losLastPts = pts;
    if (j.ok) {
      const color = j.verdict === "clear" ? "var(--accent)" : j.verdict === "marginal" ? "#facc15" : "#f87171";
      $("losMsg").innerHTML =
        `<span style="color:${color};font-weight:700">${j.verdict.toUpperCase()}</span> · ${(j.total_distance_m / 1000).toFixed(1)} km · ${j.pct_clear}% clear`;
      // draw the LOS line with clear/obstructed coloring
      const fc = {
        type: "FeatureCollection",
        features: [{
          type: "Feature",
          geometry: { type: "LineString", coordinates: pts },
          properties: { verdict: j.verdict },
        }],
      };
      if (!map.getSource("los")) {
        map.addSource("los", { type: "geojson", data: fc });
        map.addLayer({
          id: "los-line", type: "line", source: "los",
          paint: {
            "line-color": ["match", ["get", "verdict"], "clear", "#4ade80", "marginal", "#facc15", "#f87171"],
            "line-width": 3,
          },
        }, "client-positions-fill");   // UNDER the dots
      } else {
        map.getSource("los").setData(fc);
      }
      losRenderBudget();   // verdict pill + FSPL/RX/margin readout (t_fa2b030d)
    } else {
      $("losMsg").textContent = j.message || "LOS unavailable";
      losRenderBudget();
    }
  } catch (err) {
    $("losMsg").textContent = "LOS error";
    losLastProfile = null;
    losRenderBudget();
  }
}
function losRefetchProfile() {
  // The ONLY refetch trigger besides new point picks: antenna heights.
  if (losLastPts && losLastPts.length >= 2) losRunCheck(losLastPts);
}
function losWireBudget() {
  // 7 RF fields → instant IN-MEMORY recompute (no terrain refetch).
  for (const id of ["losBTxDbm", "losBTxGain", "losBTxCable", "losBRxGain",
                    "losBRxCable", "losBRxSens", "losBFreq"]) {
    const el = $(id);
    if (el) el.addEventListener("input", losRenderBudget);
  }
  // 2 height fields → geometry changed → refetch with ha/hb.
  for (const id of ["losBHtA", "losBHtB"]) {
    const el = $(id);
    if (el) el.addEventListener("change", losRefetchProfile);
  }
  losRenderBudget();
}
losWireBudget();

// ── wire new layers into style.load and refresh cycle ─────────────────
map.on("style.load", () => { loadBoundary(); });
applyPaletteToMap();          // after initial layers exist (style.load also calls it via refreshGrid below)
map.on("style.load", () => setTimeout(applyPaletteToMap, 100));

refreshNoise();
refreshLeaderboard();
flushQueue();

// ── Onboarding (option 1): invisible auto-mint, connect-first ─────────
// State is persisted in localStorage; the flow is skippable at every step.
// The API key is NEVER shown to the user as a required concept — it is
// minted invisibly on connect and stored silently. Node identity (short
// name) is only the user-facing label.

const OB_KEYS = {
  done: "wardriving-onboarding-done",
  step1: "wardriving-onboarding-step-1",
  step2: "wardriving-onboarding-step-2",
  step3: "wardriving-onboarding-step-3",
};

function obGet(k) { return localStorage.getItem(OB_KEYS[k]); }
function obSet(k, v) { localStorage.setItem(OB_KEYS[k], v); }

function obStepDone(n) { return obGet("step" + n) === "1"; }
function obAllDone() { return obGet("done") === "1"; }

// Radio identity pulled automatically (short name, else node num hex).
function obRadioName() {
  if (radioClient && radioClient.shortName) return radioClient.shortName.trim();
  if (radioClient && radioClient.myNodeNum) return (radioClient.myNodeNum >>> 0).toString(16);
  return "";
}

// Invisible key mint: called after a successful connect when no key is stored.
async function maybeAutoMint() {
  if (getKey()) return;               // already have a key — nothing to do
  const name = obRadioName();
  if (!name) return;
  try {
    const r = await fetch(apiUrl("/register"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    const j = await r.json().catch(() => ({}));
    if (j.ok && j.secret) {
      localStorage.setItem("wardriving-api-key", j.secret);
      localStorage.setItem("wardriving-device-name", j.name || name);
      return true;
    }
  } catch (e) {}
  return false;
}

// On-map confirmation: after the first successful report.
function obMaybeConfirm() {
  if (obAllDone() || !obStepDone(3)) return;
  obSet("done", "1");
  const el = document.getElementById("obCelebrate");
  if (el) el.style.display = "block";
  const st = document.getElementById("obStatus");
  if (st) st.textContent = "You're on the map ✓";
}

function obShow(id, show) {
  const el = document.getElementById(id);
  if (!el) return;
  el.style.display = show ? "block" : "none";
}

function obMark(n) {
  obSet("step" + n, "1");
  const el = document.getElementById("obStep" + n);
  if (el) el.className = "obDone";
}

function obFinishFlow() {
  obSet("done", "1");
  for (const k of [1, 2, 3]) obMark(k);
  obShow("obWelcome", false);
  obShow("obStep1", false);
  obShow("obStep2", false);
  obShow("obStep3", false);
  const cel = document.getElementById("obCelebrate");
  if (cel) cel.style.display = "block";
}

function obSkipAll() { obFinishFlow(); }

function obBegin() {
  obShow("obWelcome", false);
  obShow("obStep1", true);
}

function obConnect() {
  const st = document.getElementById("obStep1Status");
  if (st) { st.textContent = "connecting…"; st.className = "wait"; }
  // Delegate to the existing connect flow; the auto-mint hook fires on success.
  if (radioBtn) radioBtn.click();
}

function obPosition() {
  const st = document.getElementById("obStep2Status");
  if (st) { st.textContent = "using your position ✓"; st.className = "ok"; }
  obMark(2);
  obShow("obStep2", false);
  obShow("obStep3", true);
  // The real geolocation approval is handled by the report CTA path; here we
  // just record the intent. The client's existing geolocation code (report)
  // already requests position when the user reports; the step is a soft gate.
}

function obStart() {
  const st = document.getElementById("obStep3Status");
  if (st) { st.textContent = "session started — reporting automatically ✓"; st.className = "ok"; }
  obMark(3);
  obShow("obStep3", false);
  // The Rides UI block was removed (2026-10-18): the server auto-buckets
  // rides from observation timestamps. Name the session best-effort via the
  // rides API; older servers without /rides fall back to /sessions/start.
  startRideSession((obRadioName() || "wardriver").trim());
}

// Name a driving session without the removed Rides UI. Never blocks onboarding.
async function startRideSession(name) {
  try {
    const r = await fetch(apiUrl("/rides"), {
      method: "POST", headers: apiHeaders(),
      body: JSON.stringify({ name }),
    });
    if (r.status === 404) {
      await fetch(apiUrl("/sessions/start"), {
        method: "POST", headers: apiHeaders(),
        body: JSON.stringify({ name }),
      });
    }
  } catch (e) {}
}

function obSkipStep(n) {
  obMark(n);
  if (n === 1) { obShow("obStep1", false); obShow("obStep2", true); }
  if (n === 2) { obShow("obStep2", false); obShow("obStep3", true); }
  if (n === 3) { obShow("obStep3", false); obFinishFlow(); }
}

function obInit() {
  if (obAllDone()) return;           // returning user — no wizard
  obShow("obWelcome", true);
}

// Wire the auto-mint into the connect success path (called from the hook).
function obAfterConnect() {
  maybeAutoMint();
  if (obStepDone(1)) return;
  const st = document.getElementById("obStep1Status");
  if (st) { st.textContent = "connected ✓ — name picked up automatically"; st.className = "ok"; }
  obMark(1);
  obShow("obStep1", false);
  obShow("obStep2", true);
}

// Wire the celebration into the report success path (called from the hook).
function obAfterReport() { obMaybeConfirm(); }

  function obOn(sel, fn) {
    const el = document.getElementById(sel);
    if (el) el.addEventListener("click", fn);
  }
  obOn("obBeginBtn", () => obBegin());
  obOn("obSkipAllBtn", () => obSkipAll());
  obOn("obConnectBtn", () => obConnect());
  obOn("obSkip1Btn", () => obSkipStep(1));
  obOn("obPositionBtn", () => obPosition());
  obOn("obSkip2Btn", () => obSkipStep(2));
  obOn("obStartBtn", () => obStart());
  obOn("obSkip3Btn", () => obSkipStep(3));
  obOn("obCelebrateClose", () => obShow("obCelebrate", false));

obInit();

// Fresh PAGE LOAD -> the geometric ramp restarts at its 20 s base (step 0). A device
// reconnect alone does NOT reset it (see resetBackoff). Logged so the journal shows it.
resetBackoff("boot");
