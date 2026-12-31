// Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
// GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
// Single source of truth for the client version (PWA lit-upversion).
// Bump ONLY this number when client assets change. Both app.js (the
// displayed "vN" in the panel) and sw.js (the cache key) read it, so they
// can never drift apart.
self.CLIENT_VERSION = "187";
