# Third-Party Notices — wardriving-server

This project is licensed under GPL-3.0-or-later (see [LICENSE](./LICENSE) and
[NOTICE](./NOTICE)). This file inventories third-party components and their
obligations, per the annual license-compliance sweep.

## Runtime dependencies (installed with the server)

| Component | License | Obligation under GPLv3 |
|---|---|---|
| [Flask](https://github.com/pallets/flask) | BSD-3-Clause | Preserve copyright notices; compatible with GPL. |
| [waitress](https://github.com/pylons/waitress) | ZPL-2.1 | BSD-style; FSF-rated GPL-compatible; compatible. |
| [websockets](https://github.com/python-websockets/websockets) | BSD-3-Clause | Preserve copyright notices; compatible. |
| [Meshtastic Python SDK](https://github.com/meshtastic/python) | GPL-3.0-or-later | Copyleft. Used as a library dependency (not vendored). This is why the server itself is GPL-3.0-or-later. Source must travel with distribution — satisfied: this repo + the SDK's own public repo. |
| [bleak](https://github.com/hbldh/bleak) | MIT | Preserve copyright notice; compatible. |
| [Pillow](https://github.com/python-pillow/Pillow) | MIT (HPND/MIT-CMU historical variants) | Preserve copyright notice; compatible. |

## Development / test tooling (not shipped to users)

| Component | License | Note |
|---|---|---|
| pytest | MIT | Dev-only. |
| ruff | MIT | Dev-only. |
| pip-audit | Apache-2.0 | Dev-only. |

## Map data & tiles (content, not software)

- **OpenStreetMap raster tiles** (`tile.openstreetmap.org`) — map data ©
  OpenStreetMap contributors, licensed ODbL. Attribution is rendered in-app
  via the MapLibre style (`© OpenStreetMap contributors`). Data obligations
  are separate from the software license and are met by the visible credit.
- **CARTO basemaps** (dark/light variants) — CARTO terms of use on top of OSM
  ODbL data; attribution rendered in-app.
- **OpenMapTiles glyphs** (`tiles.openfreemap.org`, Noto Sans) — served by
  OpenFreeMap; fonts are Google Noto (SIL OFL 1.1) outlines via
  OpenMapTiles-schema glyphs. Glyphs are fetched at runtime, not bundled.

## Fonts / JS assets

- The PWA client's own JS/CSS is self-contained (no bundled third-party
  JS/CSS/fonts in the repo).
- **MapLibre GL JS 3.6.2** — self-hosted vendored copy at
  `wardriving/static/vendor/maplibre-gl-3.6.2/` (maplibre-gl.js,
  maplibre-gl.css); BSD-3-Clause
  (https://github.com/maplibre/maplibre-gl-js). Fetched from
  `unpkg.com/maplibre-gl@3.6.2/dist/` (sha256-verified against the CDN copy:
  js `c46084df69bbaa995b301a515274a86ec53905c78459b80dccbc27a0c0b8d13b`,
  css `731181d400d65a8b09d842f55b70bc4dc11010b15b8549e2c65a69d233fbdd2e`);
  attribution is rendered by the library itself.

## Source-availability

Distributed binaries of this server are not shipped; the server runs from
this repository, which is the complete corresponding source. The
`wardriving-native-*.apk` files hosted under `wardriving/static/client/` are
built from the separate **wardriving-native** repository (GPL-3.0-or-later).

**Source offer (GPLv3 §6).** Wardriving is free software licensed
GPL-3.0-or-later. The complete corresponding source for every build we
distribute — including all dependencies and modifications — is available at
no charge to anyone, in this repository and at the project's open-source
page, **https://buffalora.org/opensource/**, which links every Wardriving
repository. This paragraph is the written offer accompanying those
distributions.
