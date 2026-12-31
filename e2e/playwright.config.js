// Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
// GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
// @ts-check
const { defineConfig } = require('@playwright/test');

// E2E against the running service. Base URL is the SERVER root; tests visit
// /client/ (and /admin/ where relevant). Point at Tailscale HTTPS via
// WD_BASE_URL=https://<host>/ward for a full proxy check.
const BASE_URL = process.env.WD_BASE_URL || 'http://127.0.0.1:8000';
const ADMIN = process.env.WD_ADMIN_KEY || '';

module.exports = defineConfig({
  testDir: '.',
  timeout: 45000,
  retries: 0,
  use: {
    baseURL: BASE_URL,
    trace: 'retain-on-failure',
    launchOptions: {
      // Optional: set WD_CHROME to a specific chromium; else Playwright's bundled build is used.
      executablePath: process.env.WD_CHROME,
      args: ['--no-sandbox'],
    },
  },
  projects: [{ name: 'chromium', use: {} }],
});
