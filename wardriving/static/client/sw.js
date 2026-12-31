// Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
// GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
// Wardriving PWA service worker — GPL-3.0-or-later
// Caches the app shell so the client works offline / over connectivity hiccups.
// Cache key derives from version.js so it always matches the displayed version.
self.importScripts('./version.js');
const CACHE = "wardriving-v" + self.CLIENT_VERSION;
const ASSETS = [
  './', './index.html', './app.js', './theme.js', './radio.js', './version.js',
  './manifest.json', './icon.svg', './icon-192.png', './icon-512.png',
];

self.addEventListener('install', (e) => {
  e.waitUntil(
    caches.open(CACHE).then((c) => c.addAll(ASSETS)).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

// Network-first for the app shell, falling back to cache (works offline).
// API calls (non-GET / cross-origin tile deps) are never cached here.
self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET' || url.pathname.startsWith('/api/')) return;
  e.respondWith(
    fetch(e.request).then((res) => {
      const copy = res.clone();
      caches.open(CACHE).then((c) => c.put(e.request, copy));
      return res;
    }).catch(() =>
      caches.match(e.request).then((m) => m || caches.match('./index.html'))
    )
  );
});
