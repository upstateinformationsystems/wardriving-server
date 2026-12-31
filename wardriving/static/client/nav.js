// Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
// GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
// nav.js — coverage-aware route suggestion (kanban t_7c7ba8be, Feature E).
//
// CLIENT-SIDE ONLY, by design (spec FR-12): the empty cells are derived from
// the /api/grid rows the client ALREADY holds (_gridCellsByKey — no new
// server endpoint, no routing dependency), waypoints are ordered HERE
// (nearest-neighbour from the driver's last fix — NO OSRM: not installed on
// this box and must not become a dependency), and the product is the
// HAND-OFF to the native Google/Apple Maps apps via URL deep links (spec §1:
// the handoff to the maps app IS the product — there is no turn-by-turn
// engine here, by spec).
//
// PURE ES module: no DOM, no fetch, no module-level reads, no imports.
// Every function is importable from node (file:// URL, smoke-verified
// 2026-12-25) so tests/test_nav.py pins the SHIPPED module surface, not a
// brace-extracted copy. app.js lazy-imports it inside a try/catch and the
// file is deliberately NOT in the service-worker precache (removable
// posture, cf. observer.py): delete this file and the rest of the client is
// unaffected — the Coverage route toggle just reports the module missing.
//
// Spec: docs/NAVIGATION_ROUTE_SUGGESTION.md (internal notes, read-only).
// Deviations recorded in GATES.route-suggestion.md:
//   * Apple daddr coordinate order is <lat>,<lon> — spec §3.1 AND Apple's
//     own docs (developer.apple.com Map Links, e.g. center=40.773957,-
//     73.970974) both put latitude first; the spec's FR-9/G3 "<lon>,<lat>"
//     line contradicts them (spec-internal contradiction, resolved for the
//     documented order).
//   * The map preview is a straight-segment polyline through the ordered
//     stop centres (spec FR-6 asks for OSRM road geometry; without OSRM the
//     nearest-neighbour stop list is the FR-4 substitute and the preview is
//     labelled "suggested").
//   * FR-7 "heading": the client tracks position but NOT a travel heading
//     (verified 2026-12-25 — no heading/course/geolocation source); the
//     corridor cone takes heading as a PARAMETER and app.js passes the map
//     camera bearing as the documented proxy.

export const NAV_DEFAULTS = Object.freeze({
  planCells: 8,             // FR-3: candidate-pool cap (NAV_PLAN_CELLS)
  hopStops: 3,              // FR-5/FR-11: hard cap of stops per hop (mobile)
  lookaheadCells: 3,        // FR-7: gap-ahead chips
  corridorM: 1500,          // FR-7: ~1-2 km look-ahead corridor
  corridorHalfAngleDeg: 45, // FR-7: cone half-angle around the heading
  agingWindowMs: 1800000,   // mirror of smartCfg.agingWindowMs (30 min)
  refLatDeg: 43,            // grid reference latitude (GRID_REF_LAT)
  earthRM: 6371000,         // same convention as app.js EARTH_R / coverage.py
});

// Coverage-ladder mirror (app.js CELL_RANK): LOWER rank = LESS coverage =
// MORE valuable to probe (FR-2 "defaults favors totally empty cells").
// app.js passes the LIVE ladder-served cellRank as opts.rankOf; these
// defaults only make the module standalone-pure for the node harness.
const DEFAULT_RANK = { 0: 0, 10: 1, 3: 1, 2: 1, 6: 1, 7: 1, 5: 2, 9: 3, 8: 4, 1: 5 };
const DEFAULT_GREEN = { 1: 1, 8: 1 };  // app.js GREEN_SET mirror: BIDIR + TEAL proven

// Driver-safety copy (spec §5): the wardriving client is NOT the nav app.
export const NAV_SAFETY_NOTE =
  "Follow the nav app's directions; return to Wardriving when stopped.";

// Haversine great-circle metres — exact mirror of app.js distanceM
// (EARTH_R 6371000). Pure.
export function navHaversineM(lat1, lon1, lat2, lon2) {
  const R = NAV_DEFAULTS.earthRM;
  const rad = Math.PI / 180;
  const dLat = (lat2 - lat1) * rad;
  const dLon = (lon2 - lon1) * rad;
  const a = Math.sin(dLat / 2) ** 2 +
    Math.cos(lat1 * rad) * Math.cos(lat2 * rad) * Math.sin(dLon / 2) ** 2;
  return 2 * R * Math.asin(Math.sqrt(a));
}

// Centre of a grid cell as [lon, lat] — mirror of app.js cellCenter (where
// the session dots land), parameterised by the reference latitude instead of
// reading gridRefLat(): server-authoritative sw_lat/sw_lon when present,
// else the metro-offset projection (cellToLonLat), plus half a cell.
// NOTE: app.js mixes gridRefLat() for the corner with a FIXED 43 for the
// half-cell offset; at the production default (43) the two are identical,
// and this version is self-consistent at any ref latitude. Pure.
export function navCellCenter(cell, refLatDeg = NAV_DEFAULTS.refLatDeg) {
  const sz = (cell && cell.cell_size) || 300;
  const mPerDegLat = (Math.PI * NAV_DEFAULTS.earthRM) / 180;
  const mPerDegLon = mPerDegLat * Math.cos(((refLatDeg ?? 43) * Math.PI) / 180);
  let lon, lat;
  if (cell && typeof cell.sw_lat === "number" && typeof cell.sw_lon === "number") {
    lon = cell.sw_lon;
    lat = cell.sw_lat;
  } else {
    lon = ((cell && cell.cell_x) || 0) * sz / mPerDegLon;
    lat = ((cell && cell.cell_y) || 0) * sz / mPerDegLat;
  }
  return [lon + (sz / mPerDegLon) / 2, lat + (sz / mPerDegLat) / 2];
}

// FR-1/FR-2 classification of one grid row:
//   0    = open (not proven)                       -> candidate, top value
//   1    = aging green (proven, older than the
//          aging window — smart-ping would re-prove it anyway)
//   null = fresh green (confirmed within the window) -> SKIP
// Mirrors app.js cellProvenTs (prefer last_proven_ts, fall back to last_ts;
// a green cell with NO timestamps reads as ancient -> aging -> never
// skipped). opts: {greenSet, agingWindowMs}. nowMs is injected for purity.
export function navCellTier(cell, nowMs, opts = {}) {
  if (!cell) return null;
  const green = opts.greenSet || DEFAULT_GREEN;
  const winMs = opts.agingWindowMs ?? NAV_DEFAULTS.agingWindowMs;
  if (!green[cell.status]) return 0;
  const ts = cell.last_proven_ts != null ? cell.last_proven_ts
    : (cell.last_ts != null ? cell.last_ts : 0);
  return (nowMs - ts) > winMs ? 1 : null;
}

// FR-1/FR-2/FR-3: the candidate pool. Open cells first (worse coverage-rank
// first), then aging greens; fresh greens are skipped; opts.forceCells (the
// FR-7 "Add as stop" chips) join regardless of tier and dedupe by cell key.
// Deterministic tie-break on (cell_x, cell_y); capped at planCells (FR-3).
// Returns [{cell, tier, forced}] in rank order. Pure given opts.nowMs.
export function navSelectEmptyCells(cells, opts = {}) {
  const nowMs = opts.nowMs ?? Date.now();
  const planCells = opts.planCells ?? NAV_DEFAULTS.planCells;
  const rankOf = opts.rankOf ||
    ((s) => (DEFAULT_RANK[s] != null ? DEFAULT_RANK[s] : 0));
  const key = (c) => c.cell_x + "," + c.cell_y;
  const seen = new Set();
  const out = [];
  for (const cell of (opts.forceCells || [])) {
    if (!cell || seen.has(key(cell))) continue;
    seen.add(key(cell));
    out.push({ cell, tier: 0, forced: true });
  }
  for (const cell of (cells || [])) {
    if (!cell || seen.has(key(cell))) continue;
    const tier = navCellTier(cell, nowMs, opts);
    if (tier == null) continue;  // fresh green: confirmed, skip
    seen.add(key(cell));
    out.push({ cell, tier, forced: false });
  }
  out.sort((a, b) =>
    (a.tier - b.tier) ||
    (rankOf(a.cell.status) - rankOf(b.cell.status)) ||
    (a.cell.cell_x - b.cell.cell_x) ||
    (a.cell.cell_y - b.cell.cell_y));
  return out.slice(0, Math.max(0, planCells));
}

// FR-4/FR-5: order the stop list with nearest-neighbour from the anchor
// (the driver's last fix; null -> start from stops[0]). NO OSRM / no road
// network: straight-line haversine ordering is the client-side substitute.
// Returns a NEW array; the input is never mutated. Ties keep the earlier
// index (strict <). Pure.
export function navOrderWaypoints(stops, anchor) {
  const valid = (Array.isArray(stops) ? stops : [])
    .filter((p) => p && typeof p.lat === "number" && typeof p.lon === "number");
  if (valid.length === 0) return [];
  const remaining = valid.slice();
  const out = [];
  let curLat = (anchor && typeof anchor.lat === "number") ? anchor.lat : remaining[0].lat;
  let curLon = (anchor && typeof anchor.lon === "number") ? anchor.lon : remaining[0].lon;
  while (remaining.length) {
    let best = 0;
    let bestD = Infinity;
    for (let i = 0; i < remaining.length; i++) {
      const d = navHaversineM(curLat, curLon, remaining[i].lat, remaining[i].lon);
      if (d < bestD) { bestD = d; best = i; }
    }
    const [pick] = remaining.splice(best, 1);
    out.push(pick);
    curLat = pick.lat;
    curLon = pick.lon;
  }
  return out;
}

// FR-5/FR-11: split the ordered stop list into consecutive hops of at most
// `perHop` stops. perHop is CLAMPED to [1, 3]: three stops is the hard
// mobile cap (FR-11) and a hop's stops become origin/waypoints/destination
// in the deep link, so a 3-stop hop is the most a phone Maps app shows.
// Pure.
export function navChunkHops(stops, perHop = NAV_DEFAULTS.hopStops) {
  const s = Array.isArray(stops) ? stops : [];
  const n = Number(perHop);
  const cap = Math.max(1, Math.min(3, Number.isFinite(n) && n > 0 ? Math.floor(n) : NAV_DEFAULTS.hopStops));
  const hops = [];
  for (let i = 0; i < s.length; i += cap) hops.push(s.slice(i, i + cap));
  return hops;
}

// 6-decimal formatting (~0.1 m): keeps deep links short (Google caps URLs
// at 2048 chars) and deterministic for the exact-string test pins.
function fmtCoord(v) {
  return String(Math.round(Number(v) * 1e6) / 1e6);
}

function validStop(p) {
  return p && typeof p.lat === "number" && typeof p.lon === "number";
}

// FR-9 / spec §3.1 (Android): Google Maps directions deep link —
//   https://www.google.com/maps/dir/?api=1&origin=<lat>%2C<lon>
//     &destination=<lat>%2C<lon>&travelmode=driving
//     &waypoints=<lat>%2C<lon>%7C<lat>%2C<lon>&dir_action=navigate
// destination = LAST stop; waypoints = the stops before it IN ORDER (Google
// preserves waypoint order); dir_action=navigate starts turn-by-turn
// directly. origin omitted -> "from here" (device GPS — freshest at tap
// time). FR-11: waypoints are hard-capped at 3 (mobile) — extras dropped
// (first 3 kept) so the app never rejects the URL. Commas encode as %2C and
// the waypoint separator pipe as %7C (Google Maps URL docs). Pure.
export function navGoogleDirUrl({ origin = null, stops = [] } = {}) {
  const s = (Array.isArray(stops) ? stops : []).filter(validStop);
  if (s.length === 0) return null;
  const enc = (str) => encodeURIComponent(str);
  const q = ["api=1"];
  if (validStop(origin)) q.push("origin=" + enc(fmtCoord(origin.lat) + "," + fmtCoord(origin.lon)));
  const last = s[s.length - 1];
  q.push("destination=" + enc(fmtCoord(last.lat) + "," + fmtCoord(last.lon)));
  q.push("travelmode=driving");
  let wps = s.slice(0, -1).map((p) => fmtCoord(p.lat) + "," + fmtCoord(p.lon));
  if (wps.length > 3) wps = wps.slice(0, 3);  // FR-11 mobile cap
  if (wps.length) q.push("waypoints=" + enc(wps.join("|")));
  q.push("dir_action=navigate");
  return "https://www.google.com/maps/dir/?" + q.join("&");
}

// FR-9 / spec §3.1 (iOS): Apple Maps deep link —
//   https://maps.apple.com/?daddr=<lat>,<lon>&dirflg=d
// SINGLE destination: Apple's URL scheme has NO waypoint-list parameter
// (spec §3.1 "Critical Apple limitation"), so a hop hands off its FIRST stop
// and the driver uses "Add Stop" in the app for the rest. maps.apple.com is
// the Universal Link (opens the app on Apple devices, degrades to web
// elsewhere; maps:// silent-fails and is NOT used). dirflg=d = driving.
// Commas stay LITERAL (Maps needs them as coordinate separators).
// DEVIATION (ledger): coordinate order is <lat>,<lon> per spec §3.1 and
// Apple's documented examples — the FR-9/G3 "<lon>,<lat>" line contradicts
// both. Pure.
export function navAppleDirUrl(stop) {
  if (!validStop(stop)) return null;
  return "https://maps.apple.com/?daddr=" + fmtCoord(stop.lat) + "," + fmtCoord(stop.lon) + "&dirflg=d";
}

// BEST-EFFORT ENHANCEMENT ONLY (spec FR-4 option 1) — OSRM is NOT installed
// on this box and must NOT become a dependency, so app.js never calls this;
// it exists so a future self-hosted osrm-routed can light up road-following
// geometry without touching the hand-off path. OSRM coordinate order is
// LON,LAT (GeoJSON convention), semicolon-separated. Pure.
export function navOsrTripUrl(stops, baseUrl = "https://router.project-osrm.org") {
  const s = (Array.isArray(stops) ? stops : []).filter(validStop);
  if (s.length < 2) return null;
  const coords = s.map((p) => fmtCoord(p.lon) + "," + fmtCoord(p.lat)).join(";");
  return String(baseUrl).replace(/\/+$/, "") + "/trip/v1/driving/" + coords;
}

// FR-7: gap-ahead corridor — empty cells (same tier rule as selection;
// fresh greens are NOT gaps) within corridorM of the anchor AND inside a
// ±corridorHalfAngleDeg cone around the current heading, nearest-first,
// capped at lookaheadCells. HEADING IS A PARAMETER, never read from anywhere
// (the client tracks position but no travel heading — verified 2026-12-25;
// app.js passes the map camera bearing as the documented proxy).
// Returns [{cell, center, distM, alongM}]. Pure given opts.nowMs.
export function navLookaheadCells(cells, opts = {}) {
  const anchor = opts.anchor;
  if (!anchor || typeof anchor.lat !== "number" || typeof anchor.lon !== "number") return [];
  const nowMs = opts.nowMs ?? Date.now();
  const corridorM = opts.corridorM ?? NAV_DEFAULTS.corridorM;
  const halfDeg = opts.corridorHalfAngleDeg ?? NAV_DEFAULTS.corridorHalfAngleDeg;
  const maxCells = opts.maxCells ?? opts.lookaheadCells ?? NAV_DEFAULTS.lookaheadCells;
  const heading = ((Number(opts.headingDeg) || 0) % 360 + 360) % 360;
  const rad = Math.PI / 180;
  const out = [];
  for (const cell of (cells || [])) {
    if (!cell || navCellTier(cell, nowMs, opts) == null) continue;  // fresh green: not a gap
    const [lon, lat] = navCellCenter(cell, opts.refLatDeg);
    const distM = navHaversineM(anchor.lat, anchor.lon, lat, lon);
    if (distM > corridorM) continue;
    // Initial bearing anchor -> cell (standard great-circle formula).
    const y = Math.sin((lon - anchor.lon) * rad) * Math.cos(lat * rad);
    const x = Math.cos(anchor.lat * rad) * Math.sin(lat * rad) -
      Math.sin(anchor.lat * rad) * Math.cos(lat * rad) * Math.cos((lon - anchor.lon) * rad);
    const bearing = (Math.atan2(y, x) / rad + 360) % 360;
    let dAng = Math.abs(bearing - heading);
    if (dAng > 180) dAng = 360 - dAng;
    if (dAng > halfDeg) continue;  // outside the corridor cone
    out.push({ cell, center: [lon, lat], distM, alongM: distM * Math.cos(dAng * rad) });
  }
  out.sort((a, b) => a.alongM - b.alongM);
  return out.slice(0, Math.max(0, maxCells));
}

// FR-1..FR-7 orchestration (pure): select -> order -> chunk -> deep links.
//   {ok, reason, message, empties, ordered, hops, links, lookahead}
// links[i] = {stops, google, apple} — google carries the whole hop
// (origin OMITTED so the maps app starts "from here" with the freshest GPS,
// spec FR-9/§3.1), apple carries the hop's FIRST stop (single-destination
// limitation). Graceful edges: no grid loaded -> reason "no-grid"; every
// loaded cell already covered -> reason "all-covered" (the "no empties near
// user" message). Pure given opts.nowMs.
export function navBuildPlan(cells, opts = {}) {
  const nowMs = opts.nowMs ?? Date.now();
  const all = Array.isArray(cells) ? cells : [];
  const emptyPlan = {
    ok: false, reason: null, message: null,
    empties: [], ordered: [], hops: [], links: [], lookahead: [],
  };
  if (all.length === 0) {
    return { ...emptyPlan, reason: "no-grid",
      message: "No coverage cells loaded yet — open the map over your area first." };
  }
  const sel = navSelectEmptyCells(all, { ...opts, nowMs });
  if (sel.length === 0) {
    return { ...emptyPlan, reason: "all-covered",
      message: "No empty cells nearby — everything in the loaded grid is already covered. Keep driving to open new squares." };
  }
  const refLat = opts.refLatDeg ?? NAV_DEFAULTS.refLatDeg;
  const empties = sel.map((s) => {
    const [lon, lat] = navCellCenter(s.cell, refLat);
    return { cell: s.cell, tier: s.tier, forced: !!s.forced, lat, lon, center: [lon, lat] };
  });
  const anchor = (opts.anchor && typeof opts.anchor.lat === "number") ? opts.anchor : null;
  const ordered = navOrderWaypoints(empties, anchor);
  const hops = navChunkHops(ordered, opts.hopStops);
  const links = hops.map((hop) => ({
    stops: hop,
    google: navGoogleDirUrl({ stops: hop }),
    apple: navAppleDirUrl(hop[0]),
  }));
  const lookahead = navLookaheadCells(all, { ...opts, nowMs });
  return { ok: true, reason: null, message: null, empties, ordered, hops, links, lookahead };
}

// The #navInfo line for a plan (pure).
export function navPlanInfoText(plan) {
  if (!plan || !plan.ok) return (plan && plan.message) || "Coverage route unavailable.";
  const n = plan.empties.length;
  const h = plan.hops.length;
  const la = plan.lookahead.length;
  return `${n} empty cell${n === 1 ? "" : "s"} · ${h} hop${h === 1 ? "" : "s"} · ` +
    "hand each hop to Google/Apple Maps (turn-by-turn lives in the maps app)" +
    (la ? ` · ${la} gap${la === 1 ? "" : "s"} ahead` : "");
}