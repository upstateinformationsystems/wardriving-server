# Background-Client Research Leads (2026-10-03) — v2, sourced

Follow-up to the background-BLE research. Baseline fact: a browser tab can
**never** hold a Bluetooth link while backgrounded (Web Bluetooth drops GATT on
tab-hide, JS timers freeze, Android Chrome kills backgrounded tabs ~5 min).
Original options: (A) keep PWA + graceful disconnect/reconnect, (B) Capacitor
hybrid shell with a native `connectedDevice` foreground service, (C) fork the
official app. **This doc opens a fourth lane (D): don't fork — ride the official
apps' own integration + overlay surfaces.**

Source repos were cloned read-only to
`~/.hermes/profiles/unlazy-portfolio-manager/cache/scratch/upstream/{android,apple,web}`.
Claims below marked **CONFIRMED** are read from that source or official docs;
claims marked **OPEN** need on-device verification (memory/hypothesis only).

---

## LEAD 1 — iOS Shortcuts / App Intents → channel messages: **CONFIRMED POSSIBLE (with limits)**
> **2026-10-04 update — see [`ios-shortcuts-findings.md`](ios-shortcuts-findings.md) for the cited deep-dive.**
> Key corrections: (a) the Shortcuts action **"Send a Group Message"** targets a **numeric channel index (0–7)**, NOT a channel name — name→index resolution exists only in the Siri/CarPlay SiriKit path; (b) Apple personal automations have **no interval / "every N minutes" trigger** (only discrete Time-of-Day / event triggers), so unattended *interval* pings are not natively schedulable; (c) background BLE is configured (`bluetooth-central` + CoreBluetooth state restoration, hard-won in #1402) but "run unattended while locked" is documented-but-inconsistent and needs a real-iPhone test. Server leg = Shortcuts `Get Contents of URL` (app exposes no arbitrary POST).
> **On-device checklist for the OPEN items below: [`ios-shortcuts-device-test-plan.md`](ios-shortcuts-device-test-plan.md).**
Evidence (meshtastic/Meshtastic-Apple source + docs):
- The official app ships **App Intents** visible to Shortcuts.
  `Meshtastic/AppIntents/ShortcutsProvider.swift` registers Shut Down, Restart,
  **Message Channel**, Disconnect. The Shortcuts action list (GitHub #1302) also
  includes **Send a Group Message**, **Send a Direct Message**, Send a Waypoint,
  Get Node Position, Add Contact, Save Channel Settings, Factory Reset.
- **Channel targeting — Shortcuts is by INDEX only** — the Shortcuts action
  (*Send a Group Message*) takes a **numeric channel index (0–7)**, not a name; the
  name→index resolver `channelIndex(fromHandleOrName:)`
  (`Intents/IntentMessageConverters.swift`) is reached only from the
  SiriKit/CarPlay path, not the Shortcuts intent. Pin our survey channel to a fixed
  index (plan: 2 = `Wardriving`) and hard-code it in the Shortcut.
- Deep links `meshtastic:///…` are handled from Shortcuts/Siri (Apple → Deep
  Links docs), covering the messages tab and DMs by `userNum`.
- CarPlay/Siri messaging intents (`INSendMessageIntent`) exist; the Siri path
  enforces a 200-byte, single-recipient rule (Apple → CarPlay docs).
- Known bugs: "Send a Direct Message" node field is numeric-only (#1520);
  a group-message workaround is documented.

**What this gives us:** a Shortcut = `Get Current Location` → Text `0|lat|lon`
→ **Send a Group Message** on the Wardriving channel. The official app owns the
radio link; our custom client is not involved at all.

**OPEN (must verify on-device, not assumable):**
1. Can a **personal automation run unattended** at an interval on iOS 26
   (background, no confirmation tap)? Which trigger types allow "Run
   Immediately"? This is the whole ballgame for unattended pings.
2. Does the official app hold the BLE link while backgrounded, and does a
   Shortcut intent send through a backgrounded/suspended app or need it
   foregrounded?
3. Server leg: the app does **not** POST to our server. iOS Shortcuts has
   `Get Contents of URL` (can run inside an automation); or the server can pull
   over Tailscale. Decide which leg actually needs to be phone-driven.
4. Siri/Shortcuts failures when "Show When Run" is off (StackOverflow #72644861:
   a custom intent that scans BLE stops working) — check whether the Meshtastic
   intents hit the same wall.

## LEAD 2 — Android "MCP" is really **AppFunctions** (Play build): **CONFIRMED**
Evidence (meshtastic/Meshtastic-Android source):
- `core/data/.../ai/AiFunctionProvider.kt` — *"abstracts the app capabilities
  exposed to system AI assistants. On Android … wired to **AppFunctions**; on
  other platforms … **App Intents** on iOS, **MCP** on Desktop."*
- Functions include **`sendMessage(text, recipientName?, channelName?)`** —
  *"a channel name for broadcast; primary channel if omitted"* — plus
  getMeshStatus, getNodeList, getChannelInfo, getDeviceStatus, getNodeDetails,
  getMeshMetrics, getRecentMessages. A `RateLimiter.kt` caps call cadence.
- Implementation lives in `androidApp/src/google/.../ai/appfunctions/` with
  tests under `testGoogle/` ⇒ **Google (Play) flavor only**; the F-Droid build
  lacks it.
- The official **`meshtastic/meshtastic-mcp`** repo (GPL-3.0, created 2026-06) is
  a **host/desktop** MCP server + agent skills for AI tooling to drive/test
  devices and apps (firmware build/flash/OTA, Android-emulator orchestration via
  `adb`, Portduino native nodes over TCP :4403, `replay_inject` packet injection,
  stress replay). **It is not an on-phone feature** and gives iOS nothing.
- Community servers (e.g. ConsentirDev/meshtastic.mcp) are likewise desktop tools.

**Conclusion:** for iOS the equivalent lane is Lead 1 (App Intents), not MCP.
MCP's real value to *us* is **server-side**: a host with a radio (serial/TCP) can
generate channel traffic with no phone — but that is the server's own radio, not
"phone in a pocket".

## LEAD 3 — GeoJSON overlays in both official apps: **CONFIRMED, incl. Android URL layers**
Evidence (meshtastic.org Android 2.8 map docs; Android `feature/map` source;
iOS Burning Man 2026 guide; `docs.burningmesh.org`):
- **Android:** map → layers icon → *Manage Map Layers* → import `.kml`/`.kmz`/
  **GeoJSON** (open the file with Meshtastic, or share it into the app); layers
  listed with a show/hide toggle and remove.
- **iOS:** map → info → *Map Options → Map Overlays → Upload Map Data* → Files
  picker; each file becomes a layer (Burning Man tutorial imports 9 GeoJSON files).
- Android source specifics (`feature/map/.../layers/`):
  - `LayerType = KML, GEOJSON, COVERAGE` — COVERAGE is *"GeoJSON on the wire and
    parsed as such"*; accepted extensions `geojson`/`json`; KMZ inflation cap 50 MiB.
  - **Local imports are copied into app storage** (snapshot; `createdAt` from
    file mtime) → editing the original outside the app does **not** auto-update it.
  - **Network layers exist:** `addNetworkMapLayer(url)` accepts explicit
    `http(s)` URLs; fetched via Ktor on each read; `isNetwork=true`;
    `refreshMapLayer()` bumps a `refreshToken` so renderers re-read;
    `refreshAllVisibleNetworkLayers()`. Plain http only for cleartext-permitted hosts.

**Answers to the framing questions:**
- *Can we feed our maps as overlays?* Yes — this exact FeatureCollection shape
  (see `docs/geojson/`).
- *Can files be edited outside and show the new data next time?*
  - **File import = snapshot** ⇒ re-import needed (docs say re-import updated files).
  - **Android network URL = re-read on refresh** ⇒ an externally edited hosted
    file **does** show changes when refreshed. (Confirm whether refresh is manual
    only, or also happens on map open.)
  - **iOS** documented path is file upload only — no URL layer documented ⇒
    expect re-import per update.
- *Styling caveat:* the apps render imported GeoJSON with their **own** default
  styling; our `status`→color palette is not interpreted unless the app does
  property-driven styling. The overlay test proves geometry/presence/update, not
  our exact colors. Note on-device what colors actually appear.
- **▶ TESTED ON DEVICE 2026-10-03 (moto g power 2022 / Android 12 / Meshtastic
  app, no radio connected) — details in `docs/geojson/README.md`:**
  import works; the 196-cell block renders at the right place; **the app honours
  our per-cell colour property** (setting every cell `color:#ff00ff` turned the
  block magenta ⇒ colour is read from the feature, *not* our status mapping);
  an externally edited file shows the new data on **re-import** (not automatic —
  import copies into app storage); the layer persists across an app restart; no
  Bluetooth/radio connection is required. **Android *network URL* layers are
  CONFIRMED to auto-refresh** (2026-10-03): served the FeatureCollection at
  `https://wardriving.example.com/client/grid.geojson`, added it as a network
  layer, edited the file server-side → tapping **Refresh** updated the map to the
  new data with no re-import, and it persisted across a restart. The URL must end
  `.geojson` (the app infers the type from it).

## Sample data delivered
`docs/geojson/` — `coverage_cells_buffalo.geojson` (196 cells),
`coverage_cells_buffalo_v2_edited.geojson` (198 cells, with an outside-app edit
baked in), `make_cell_overlay.py` (mirrors `wardriving/coverage.py`; round-trip
unit-checked), `README.md` (step-by-step Android + iOS test procedure).

---

## Lane D — "no fork" architecture (emerging)
| Layer | iOS | Android |
|---|---|---|
| Display our coverage | import GeoJSON overlay (re-import per update); possibly Safari→Files | import GeoJSON, **or add as network URL layer** (re-read on refresh) |
| Generate channel pings | Shortcuts: Get Location → Text `0\|lat\|lon` → **Send a Group Message** (Wardriving ch.) — *pending unattended-automation check* | AppFunctions `sendMessage(channelName=…)` (Play build) / classic intent API |
| Server connectivity | Shortcuts `Get Contents of URL`; or server pulls over Tailscale | same as today (own app or server pull) |
| Radio link owner | official app (its own background handling) | official app (FOREGROUND_SERVICE connectedDevice, already shipped) |

**Risks:** (1) unattended iOS automation execution — the key unknown;
(2) official-app background link stability (its own reported BLE drops);
(3) overlay styling not matching our palette; (4) *authenticity boundary* — any
phone-generated `0|lat|lon` must be ordinary RF text ingested as `src=rf`;
nothing may let the phone forge counts (see `docs/observer-mode.md`; `src=app`
rows referencing a server command are never trusted).

## Other options (unchanged)
- **A** — keep PWA, graceful disconnect + auto-reconnect (subagent prototyping).
- **B** — Capacitor hybrid shell, native `connectedDevice` BLE service.
- **C** — fork the official app verbatim (minimize-diff rule).

## Verification protocol (this user's standard)
Run checks **live** (device/USB, on-device logs) — memory is clues, not
conclusions. Hardware claims cite board part numbers, not marketing pages.
Record ABANDON in GATES.md when a gate needs real hardware/user consent.
