# Self-hosted OSRM (Buffalo) for `/plan/`

Local OSRM so cold `/plan/` runs against `127.0.0.1:5000` instead of the
public demo router. Wired via the operator-only env var `WARD_OSRM_URL`
(systemd unit `Environment=`), read by `wardriving/routeplanner.py`
(`osrm_base_from_env()`). Unset → public `router.project-osrm.org`.
**No request parameter, header or query string can influence the base URL**
(SSRF-safe by construction: `app._default_plan_fn` passes no `osrm_base`;
`plan()` resolves the env var only). Geocoding stays US Census.

## What runs

- Container: `ward-osrm2`, image `osrm/osrm-backend:latest`
  (`osrm/osrm` does not exist on Docker Hub — the current image is
  `osrm/osrm-backend`), `--restart unless-stopped`,
  `-p 127.0.0.1:5000:5000`, data dir `/home/agent/osrm-data`,
  `osrm-routed /data/buffalo.osrm` (default algorithm, CH).
- Data: Geofabrik **new-york** extract
  (`https://download.geofabrik.de/north-america/us/new-york/new-york-latest.osm.pbf`,
  479 MB, dated 2026-12-29 build) clipped with osmium-tool 1.19.0:
  `osmium extract -b -79.05,42.65,-78.65,42.98 --set-bounds` →
  `buffalo.osm.pbf` (15 MB, complete_ways strategy, no buffer).
  Then `osrm-extract` (car profile), `osrm-partition`, `osrm-contract`.
  **Do not use `--algorithm mld`** on this build — it writes CH data
  (`.hsgr`) and `osrm-routed --algorithm mld` aborts with
  "Could not find any metrics for MLD in the data". Default (CH) works
  and supports `/table`.
- DEV unit: `~/.config/systemd/user/wardriving-dev.service` has
  `Environment=WARD_OSRM_URL=http://127.0.0.1:5000` (DEV :8010).
  PROD units (`wardriving.service` :8000, `wardriving-web.service` :8020)
  are **unchanged** — the PROD repoint is prepared below, pending
  Gregory's gate; do not promote without it.

## Measured budget (2026-12-30, this VM)

- Host: 15 GiB RAM, ~6.3–6.7 GiB available at build time, 28 GiB free disk.
- `osrm-extract` peak: 232 MB RAM. `osrm-partition` peak: 73 MB.
  `osrm-contract` peak: 131 MB (124.9 s). Serving RSS: **37.6 MiB**.
  Headroom vs available RAM is ~99% — the Buffalo clip is negligible
  next to the wardriving services.
- Disk: `buffalo.osrm*` data ≈ 50 MB (+ 15 MB clipped pbf; the 479 MB
  source extract can be deleted after a successful build). ~0.2% of the
  28 GiB free.

## Refresh (quarterly / manual)

```bash
scripts/osrm-refresh.sh            # re-download, re-clip, re-preprocess, restart
```

The script rebuilds `/home/agent/osrm-data` and (re)starts the container
with `--restart unless-stopped`, then smoke-tests `/route` and `/table`.
If a container with the name already exists, remove it first
(`docker rm -f ward-osrm2`) — the script fails loudly rather than
silently serving stale data. After a refresh, clear the DEV planner
result cache if the road graph changed materially
(`cache/routeplanner/results/*.json`); the OSRM response cache is
base-scoped (keys include the base URL), so a base switch never serves
stale responses.

## Known quirks

- A first-attempt container named `ward-osrm` was started with
  `--algorithm mld` before the CH default was discovered; it crash-loops
  (exit 139, docker restart backoff). It is harmless but should be
  removed: `docker rm -f ward-osrm`. The serving container is
  `ward-osrm2`.
- `osmium extract` on this build ignores a `buffer=` strategy option
  for `complete_ways`; the clip has no buffer — ways crossing the bbox
  edge are dropped whole. Buffalo's core is well inside the bbox, so
  planner routes are unaffected; only routes to the bbox edge would
  degrade (none in the current planner use).
