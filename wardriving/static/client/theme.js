// Theme + map-tile management.
// Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
// GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
//
// Theme modes: 'light' | 'dark' | 'system' (respects prefers-color-scheme).
// Persisted in localStorage; falls back to 'system'.
//
// Map tile sets: each is an array of {id, name, raster, tiles, attribution}.
// Theme-aware: dark themes default to a dark tile set when the user has not
// overridden the tile choice.

export const THEME_KEY = "wardriving-theme";
export const TILE_KEY = "wardriving-tiles";

export const THEMES = ["light", "dark", "system"];

// Tile sets. OSM standard + Esri street/terrain (+ a true-dark Esri canvas).
// (Carto's basemap CDN — basemaps.cartocdn.com — now returns blank "api key
// required" placeholder tiles without a paid API key, so Streets light/dark
// were migrated to Esri's keyless World_Street_Map / World_Dark_Gray_Base.)
export const TILE_SETS = [
  {
    id: "osm",
    name: "OSM Standard",
    theme: "any",
    tiles: ["https://tile.openstreetmap.org/{z}/{x}/{y}.png"],
    attribution: "© OpenStreetMap contributors",
  },
  {
    id: "carto-light",
    name: "Streets (light)",
    theme: "light",
    tiles: ["https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}"],
    attribution: "© Esri · TomTom · © OpenStreetMap contributors",
  },
  {
    id: "carto-dark",
    name: "Streets (dark)",
    theme: "dark",
    tiles: ["https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}"],
    attribution: "© Esri · © OpenStreetMap contributors",
  },
  {
    id: "satellite",
    name: "Satellite",
    theme: "any",
    tiles: ["https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"],
    attribution: "© Esri · Maxar · Earthstar Geographics",
  },
];

// ── theme resolution ──────────────────────────────────────────────────
export function resolveTheme(mode) {
  if (mode === "system") {
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  return mode;
}

export function getThemePref() {
  const t = localStorage.getItem(THEME_KEY);
  return THEMES.includes(t) ? t : "system";
}

export function setThemePref(mode) {
  localStorage.setItem(THEME_KEY, mode);
  applyTheme(mode);
}

// ── tile selection ────────────────────────────────────────────────────
export function getTilePref() {
  const t = localStorage.getItem(TILE_KEY);
  return TILE_SETS.some((s) => s.id === t) ? t : null; // null => theme-default
}

export function setTilePref(id) {
  if (id) localStorage.setItem(TILE_KEY, id);
  else localStorage.removeItem(TILE_KEY);
}

// Choose the active tile set given theme + user tile preference.
export function activeTileSet() {
  const theme = resolveTheme(getThemePref());
  const pref = getTilePref();
  if (pref) {
    const s = TILE_SETS.find((s) => s.id === pref);
    if (s) return s;
  }
  // theme-default: dark themes -> dark tiles, light -> light tiles, else osm
  if (theme === "dark") return TILE_SETS.find((s) => s.id === "carto-dark") || TILE_SETS[0];
  if (theme === "light") return TILE_SETS.find((s) => s.id === "carto-light") || TILE_SETS[0];
  return TILE_SETS[0]; // osm
}

// ── DOM: apply theme class + meta theme-color ─────────────────────────
export function applyTheme(mode) {
  const theme = resolveTheme(mode);
  document.documentElement.dataset.theme = theme;
  // notify the map (if registered) so tiles can swap
  const ev = new CustomEvent("wardriving:theme", { detail: { mode, theme } });
  document.dispatchEvent(ev);
  const meta = document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", theme === "dark" ? "#0f1115" : "#f5f6f8");
}

export function buildThemeUI() {
  const mode = getThemePref();
  applyTheme(mode);
  return mode;
}
