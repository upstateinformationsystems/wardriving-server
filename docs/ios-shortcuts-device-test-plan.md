# iOS on-device test plan — official Meshtastic app + Shortcuts (wardriving pings)

Companion to `ios-shortcuts-findings.md`. That doc is **source-verified**; this one
turns its 7 UNVERIFIED items into a concrete, runnable checklist for the day an
iPhone is available. Nothing here has been executed yet — it is *prepared*, not
*observed*.

Pin the results back into `ios-shortcuts-findings.md` (flip each UNVERIFIED to
CONFIRMED/REFUTED with date + iOS version + evidence).

---

## 0. Preconditions (do once)

- **Hardware:** physical iPhone on the target iOS version (note it — behaviour
  varies across iOS 17/18/26; findings §7). Survey radio (Heltec `dev-node`) charged
  and in range.
- **App:** official `Meshtastic` iOS app installed, **paired and connected** to the
  radio (Nodes list shows the radio; link state = connected).
- **Channel:** pin the survey channel to a **fixed index** (planning assumption:
  **index 2**, named `Wardriving`), same PSK as the fleet. Shortcuts targets the
  channel by **number 0–7**, never by name (findings §4).
- **Server side (for the optional URL leg):** wardriving server reachable over
  HTTPS with a **scoped, rotatable ingest bearer token**; a channel/RF monitor
  (`src=rf`) and a read-back method (e.g. watch the `/api/grid` cell count / server
  log) so a "success" can be proven server-side, not just by the action's tick.
- **Authenticity rule (project):** whatever the phone injects must land as an
  ordinary RF/`src=rf` survey observation — the URL leg is **transport only** and
  must not let the phone mint trusted counts (`docs/observer-mode.md`).

## 1. Setup

1. **App → Channels:** set channel **index 2 = `Wardriving`** with the fleet PSK;
   confirm the app is connected to the radio.
2. **Permissions:**
   - Settings → Privacy & Security → Location Services → **Shortcuts = Always**.
   - Meshtastic app: **Bluetooth = on**, **Location = Always** (background).
3. **Shortcut `WR Ping`** (Shortcuts app → new shortcut), actions in order:
   1. **Get Current Location**
   2. **Text** → `0|` + Latitude + `|` + Longitude  (confirm ≥5 decimal places on
      an RF-side receive before trusting the format)
   3. **Send a Group Message** → *Channel:* `2`, *Message:* the Text above
   4. *(optional server leg)* **Get Contents of URL** → `POST https://<host>/ingest`,
      header `Authorization: Bearer <scoped token>`, JSON body `{"lat":…,"lon":…,"src":"rf"}`
4. **Automations:** create **several Time-of-Day automations** (there is no interval
   trigger — findings §1) spread across the survey window (e.g. every 30 min), each:
   *Run Shortcut → `WR Ping`*; **Ask Before Running = OFF**; in the shortcut's
   **Privacy → Allow Running When Locked = ON**.

## 2. Test matrix

| # | Test | Steps | PASS criteria | Watch for |
|---|---|---|---|---|
| **T1** | Interval reality | Open Automation trigger list | Screenshot shows **no** "every N minutes" option | — |
| **T2** | Unattended on lock | Lock phone; wait for a scheduled automation; **do not touch** | Ping reaches the mesh **with no tap** | "Tap to Continue" dialog (field-reported) |
| **T3** | Background BLE continuity | Begin survey; background the app 30–60 min; fire a ping | App **still connected** at the end; ping sends without foregrounding | App suspended → `notConnected` |
| **T4** | Intent from cold/suspended | **Force-quit** the app; trigger the automation | Document the outcome (expected: throws `notConnected`) | SO #72644861 ("Show When Run" off → BLE break) |
| **T5** | Channel index correctness | Fire a ping; watch RF on index 2 | Message arrives on **RF channel index 2**, correct `0\|lat\|lon` | index≠name mismatch |
| **T6** | Server leg in-automation | Trigger with the POST step; observe the server | POST **received server-side** (read-back), 2xx | Token in Shortcut is iCloud-synced, not secret |
| **T7** | OS matrix | Note iOS version; repeat **T2** | Behaviour recorded per version | 17/18/26 differences |

## 3. Evidence to capture

- **Screenshots:** automation trigger list (T1); automation config showing *Ask
  Before Running* OFF and *Allow Running When Locked* ON; the `WR Ping` action list.
- **RF-side proof:** channel-monitor output for the ping, and/or `/api/grid` cell
  count delta / server log line for the URL leg (T5, T6).
- **Any dialog** that appears while locked (photo — that is the decisive T2 signal).
- **Timestamps + iOS version** on every result.

## 4. Expected findings (from the source review)

- **No interval pinger** on iOS: plan on fixed-time automations or event triggers
  (charger / Bluetooth-connect / app-open), or use the **Android AppFunctions**
  lane for true interval pings.
- **Locked execution may prompt** despite the settings — **T2 is the make-or-break**.
- **Background BLE continuity** was the historical pain point
  (`meshtastic/Meshtastic-Apple#1402`; restoration added) — **T3 decides**.
- **Cold/suspended start** very likely throws `notConnected` (no reconnect-then-send
  in the intent) — **T4 documents** it.

## 5. Recording

Append a dated block to `docs/ios-shortcuts-findings.md` (Convert each UNVERIFIED
item, citing the screenshot/log filename), then update `BACKGROUND_CLIENT_LEADS.md`
Lead 1 with the final iOS verdict. If any test is not runnable (no device), record
it explicitly as **not executed** rather than implying a result.
