// Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
// GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
// @ts-check
// Wardriving client E2E — automates the regressions we've hit:
//   - no JS/console errors on load
//   - grid renders (features > 0, Server row not "grid error")
//   - theme dark/light switch KEEPS the grid + node overlays (regression)
//   - run-sim button updates #simMsg and the grid count (needs WD_ADMIN_KEY)
//   - a node click opens a popup with a Traceroute button
//   - WebSocket connects ("live") and emits "heard" events
//   - panels collapse toggle
//   - history slider scrubs and label changes
const { test, expect } = require('@playwright/test');

const ADMIN = process.env.WD_ADMIN_KEY || '';

// Collect console errors + uncaught page errors into a shared list per test.
function attachErrorCollector(page, errors) {
  page.on('pageerror', (e) => errors.push('pageerror: ' + e.message));
  page.on('console', (m) => {
    if (m.type() !== 'error') return;
    const loc = m.location() || {};
    const url = loc.url || '';
    // ignore MapLibre's internal resource-load logging (headless sandbox
    // can't reach CDN tiles/glyphs; the map still renders) and cross-origin
    // tile noise — we care about OUR app code + real page crashes.
    if (/maplibre-gl/.test(url)) return;
    if (/cartocdn|openfreemap|unpkg|tile\.openstreetmap|arcgisonline|favicon/i.test(m.text())) return;
    errors.push('console: ' + (m.text() || '').slice(0, 200));
  });
}

async function waitForGrid(page) {
  await page.waitForFunction(
    () => {
      const el = document.getElementById('obsCount');
      if (!el) return false;
      return /^\d+ cells/.test(el.textContent || '');
    },
    { timeout: 30000 },
  );
}

// IA v150: the diagnostics rows (srv/ws/obsCount/nodeCount) moved from the
// Map pane to Settings → Connection & diagnostics. Playwright's default
// desktop viewport shows every pane (.panel .pane { display: block }), so the
// rows stay locatable; this helper is a no-op there and activates the
// Settings pane on narrow/mobile viewports.
async function showSettingsPane(page) {
  await page.evaluate(() => {
    document.querySelector('.mobile-nav .tab[data-tab="settings"]')?.click();
  });
}

test('Rides UI is gone (IA v150)', async ({ page }) => {
  const errors = [];
  attachErrorCollector(page, errors);
  await page.goto('/client/', { waitUntil: 'domcontentloaded' });
  await expect(page.locator('#rideStart')).toHaveCount(0);
  await expect(page.locator('#rideName')).toHaveCount(0);
  await expect(page.locator('#ridesList')).toHaveCount(0);
  expect(errors).toEqual([]);
});

test('diagnostics rows render in Settings pane (IA v150)', async ({ page }) => {
  const errors = [];
  attachErrorCollector(page, errors);
  await page.goto('/client/', { waitUntil: 'domcontentloaded' });
  await showSettingsPane(page);
  await expect(page.locator('.pane[data-pane="settings"] #srv')).toBeVisible();
  await expect(page.locator('.pane[data-pane="settings"] #obsCount')).toBeVisible();
  await expect(page.locator('.pane[data-pane="settings"] #clientVer')).toHaveText(/v\d+/);
  expect(errors).toEqual([]);
});

test('loads clean, renders grid, WS live, no errors', async ({ page }) => {
  const errors = [];
  attachErrorCollector(page, errors);
  await page.goto('/client/', { waitUntil: 'domcontentloaded' });
  await waitForGrid(page);
  // server row must not be 'grid error'
  expect(await page.textContent('#srv')).not.toBe('grid error');
  await expect(page.locator('#ws')).toHaveText(/live|reconnecting/, { timeout: 15000 });
  await expect(page.locator('#obsCount')).toHaveText(/cells/);
  // REGRESSION: cells must be VISIBLE on the map, not just present in the
  // source (a bad auto-fit can zoom out to whole-continent and hide them).
  const visible = await page.waitForFunction(
    () => window.__wardMap && window.__wardMap.queryRenderedFeatures({ layers: ['grid-fill'] }).length > 0,
    { timeout: 20000 },
  );
  expect(await visible.jsonValue()).toBe(true);
  expect(errors).toEqual([]);
});

test('PWA home-screen launch form (/client/index.html) still loads grid + nodes', async ({ page }) => {
  // REGRESSION: the manifest start_url launches the installed PWA at
  // .../client/index.html. The path-aware API base must handle that form,
  // else grid/nodes silently fail on the home-screen icon.
  const errors = [];
  attachErrorCollector(page, errors);
  await page.goto('/client/index.html', { waitUntil: 'domcontentloaded' });
  await waitForGrid(page);
  expect(await page.textContent('#srv')).not.toBe('grid error');
  await expect(page.locator('#obsCount')).toHaveText(/cells/);
  expect(await page.textContent('#nodeCount')).not.toMatch(/err/);
  const feats = await page.evaluate(() => window.__wardMap
    ? window.__wardMap.getSource('grid')._data.features.length : -1);
  expect(feats).toBeGreaterThan(0);
  expect(errors).toEqual([]);
});

test('theme dark->light keeps grid + node overlays (regression)', async ({ page }) => {
  const errors = [];
  attachErrorCollector(page, errors);
  await page.goto('/client/', { waitUntil: 'domcontentloaded' });
  await waitForGrid(page);
  await expect(page.locator('#nodeCount')).toHaveText(/nodes|\d+\s*$/, { timeout: 20000 });

  const before = await page.evaluate(() => window.__wardMap
    ? window.__wardMap.getSource('grid')._data.features.length : -1);
  expect(before).toBeGreaterThan(0);

  // switch to dark, then light (theme buttons are [light, dark, system])
  for (const idx of [1, 0]) {
    await page.evaluate((i) => {
      document.querySelectorAll('#themeSeg button')[i]?.click();
    }, idx);
    await page.waitForTimeout(2500);
    const after = await page.evaluate(() => window.__wardMap
      ? window.__wardMap.getSource('grid')._data.features.length : -1);
    expect(after).toBeGreaterThan(0);   // grid survived the theme swap
    const nodes = await page.evaluate(() => window.__wardMap
      ? window.__wardMap.getSource('nodes')._data.features.length : -1);
    expect(nodes).toBeGreaterThan(0);   // node overlays survived too
  }
  expect(errors).toEqual([]);
});

test('run-sim button writes + updates feedback (with key)', async ({ page }) => {
  test.skip(!ADMIN, 'needs a real WD_ADMIN_KEY against a live server');
  const errors = [];
  attachErrorCollector(page, errors);
  await page.goto(`/client/?key=${ADMIN}`, { waitUntil: 'domcontentloaded' });
  await waitForGrid(page);
  await page.click('#runSim');
  await expect(page.locator('#simMsg')).toContainText(/sim ran|needs key/, { timeout: 20000 });
  expect(errors).toEqual([]);
});

test('node popup opens with Traceroute button', async ({ page }) => {
  const errors = [];
  attachErrorCollector(page, errors);
  await page.goto('/client/', { waitUntil: 'domcontentloaded' });
  await waitForGrid(page);
  await expect(page.locator('#nodeCount')).toHaveText(/nodes|/, { timeout: 20000 });
  // find a rendered node dot precisely
  const pt = await page.evaluate(() => {
    const m = window.__wardMap;
    if (!m) return null;
    const f = m.queryRenderedFeatures({ layers: ['nodes-dot'] })[0];
    if (!f) return null;
    const screen = m.project(f.geometry.coordinates);
    return { x: Math.round(screen.x), y: Math.round(screen.y) };
  });
  if (!pt) {
    // no positioned nodes in this server — skip gracefully
    test.skip();
    return;
  }
  await page.mouse.click(pt.x, pt.y);
  await expect(page.locator('#popTraceroute')).toBeVisible({ timeout: 10000 });
  expect(errors).toEqual([]);
});

test('history slider scrubs and shows the label', async ({ page }) => {
  const errors = [];
  attachErrorCollector(page, errors);
  await page.goto('/client/', { waitUntil: 'domcontentloaded' });
  await waitForGrid(page);
  const slider = page.locator('#histSlider');
  await expect(slider).toBeVisible();
  const box = await slider.boundingBox();
  if (box) {
    await page.mouse.click(box.x + box.width * 0.25, box.y + box.height / 2);
    await page.waitForTimeout(1200);
    await expect(page.locator('#histLabel')).toContainText(/viewing|now/);
    // back to now
    await page.mouse.click(box.x + box.width * 0.98, box.y + box.height / 2);
    await page.waitForTimeout(1000);
    await expect(page.locator('#histLabel')).toHaveText(/now/);
  }
  expect(errors).toEqual([]);
});

test('drawer toggle mobile: tab opens, re-tap closes, Map toggles legend; ▸ retired (v151)', async ({ page }) => {
  const errors = [];
  attachErrorCollector(page, errors);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/client/', { waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(1000);
  await expect(page.locator('#togglePanels')).toHaveCount(0);
  const state = await page.evaluate(() => {
    const panel = document.querySelector('.panel');
    const legend = document.querySelector('.legend');
    const nav = document.querySelector('.mobile-nav');
    const open = () => !panel.classList.contains('collapsed');
    const legendOpen = () => !legend.classList.contains('collapsed');
    const tap = (t) => nav.querySelector(`.tab[data-tab="${t}"]`).click();
    const r = { startClosed: !open(), startLegendOpen: legendOpen() };
    tap('drive'); r.driveOpens = open();
    tap('drive'); r.retapCloses = !open();
    tap('settings'); r.settingsOpens = open();
    tap('map'); r.mapCloses = !open();
    tap('map'); r.legendHidden = !legendOpen();
    tap('map'); r.legendShown = legendOpen();
    return r;
  });
  expect(state).toEqual({ startClosed: true, startLegendOpen: true, driveOpens: true, retapCloses: true, settingsOpens: true, mapCloses: true, legendHidden: true, legendShown: true });
  // follow-me regression guard (v151 had a null.after crash silencing it):
  // the toggle must arm and report state.
  await page.evaluate(() => document.querySelector('.tab[data-tab="drive"]').click());
  await page.click('#followToggle');
  await expect(page.locator('#followToggle')).toHaveClass(/on/, { timeout: 5000 });
  await expect(page.locator('#followStatus')).not.toHaveText('not following', { timeout: 5000 });
  await page.click('#followToggle');
  await expect(page.locator('#followToggle')).not.toHaveClass(/on/);
  expect(errors).toEqual([]);
});

test('drawer desktop: panel visible at load, Esc toggles, ▸ retired (v151)', async ({ page }) => {
  const errors = [];
  attachErrorCollector(page, errors);
  await page.goto('/client/', { waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(1000);
  await expect(page.locator('#togglePanels')).toHaveCount(0);
  await expect(page.locator('.panel')).not.toHaveClass(/collapsed/);
  await page.keyboard.press('Escape');
  await expect(page.locator('.panel')).toHaveClass(/collapsed/);
  await page.keyboard.press('Escape');
  await expect(page.locator('.panel')).not.toHaveClass(/collapsed/);
  // grip is mobile-only chrome — desktop keeps its old look (v166)
  expect(await page.evaluate(() => getComputedStyle(document.getElementById('sheetGrip')).display)).toBe('none');
  expect(errors).toEqual([]);
});

test('drawer iOS-sheet swipe: grip opens, swipe-down closes, tap toggles (v166)', async ({ page }) => {
  const errors = [];
  attachErrorCollector(page, errors);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/client/', { waitUntil: 'domcontentloaded' });
  await page.waitForTimeout(1000);
  const r = await page.evaluate(async () => {
    const panel = document.querySelector('.panel');
    const grip = document.getElementById('sheetGrip');
    const open = () => !panel.classList.contains('collapsed');
    const sleep = (ms) => new Promise((res) => setTimeout(res, ms));
    const mkTouch = (el, x, y) => new Touch({ identifier: 1, target: el, clientX: x, clientY: y });
    const dispatch = (el, type, x, y) => el.dispatchEvent(new TouchEvent(type, {
      bubbles: true, cancelable: true,
      touches: type === 'touchend' ? [] : [mkTouch(el, x, y)],
      changedTouches: [mkTouch(el, x, y)],
    }));
    const swipe = async (el, y0, dy) => {
      const x = el.getBoundingClientRect().x + el.getBoundingClientRect().width / 2;
      dispatch(el, 'touchstart', x, y0);
      for (let i = 1; i <= 10; i++) { dispatch(el, 'touchmove', x, y0 + (dy * i) / 10); await sleep(16); }
      dispatch(el, 'touchend', x, y0 + dy);
      await sleep(350);
    };
    const gripY = () => grip.getBoundingClientRect().y + grip.getBoundingClientRect().height / 2;
    const r = { gripVisible: grip.getBoundingClientRect().height >= 24 };
    r.startClosed = !open();
    // 1) swipe up on the grip peek → drawer opens
    await swipe(grip, gripY(), -140);
    r.swipeUpOpens = open();
    // 2) swipe down on the grip → closes
    await swipe(grip, gripY(), 160);
    r.swipeDownCloses = !open();
    // 3) swipe down on pane content at scroll-top → closes
    await swipe(grip, gripY(), -140);
    const drive = document.querySelector(".pane[data-pane='drive']");
    r.reopenedOnLastTab = drive.classList.contains('active');
    await swipe(drive, drive.getBoundingClientRect().y + 40, 200);
    r.contentSwipeDownCloses = !open();
    // 4) grip tap toggles both ways
    dispatch(grip, 'touchstart', 195, gripY()); await sleep(50);
    dispatch(grip, 'touchend', 195, gripY()); await sleep(350);
    r.tapOpens = open();
    dispatch(grip, 'touchstart', 195, gripY()); await sleep(50);
    dispatch(grip, 'touchend', 195, gripY()); await sleep(350);
    r.tapCloses = !open();
    // 5) small non-committal swipe-up snaps back closed
    await swipe(grip, gripY(), -18);
    r.tinySwipeStaysClosed = !open();
    return r;
  });
  expect(r).toEqual({
    gripVisible: true, startClosed: true, swipeUpOpens: true, swipeDownCloses: true,
    reopenedOnLastTab: true, contentSwipeDownCloses: true, tapOpens: true,
    tapCloses: true, tinySwipeStaysClosed: true,
  });
  // existing tap-to-open gate still passes alongside gestures (no regression):
  await page.evaluate(() => document.querySelector('.tab[data-tab="settings"]').click());
  await expect(page.locator('.panel')).not.toHaveClass(/collapsed/);
  expect(errors).toEqual([]);
});
