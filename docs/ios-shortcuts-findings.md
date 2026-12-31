# iOS: coverage pings + server leg via the official app + Shortcuts/Automations

**Question:** Can an un-forked iPhone generate our survey-channel messages and carry
the server leg using only the official Meshtastic Apple app + Apple Shortcuts
personal automations? **What still needs a real-device test?**

Date: 2026-10-04. Sources are (a) the read-only clone of
`github.com/meshtastic/Meshtastic-Apple` at
`~/.hermes/profiles/unlazy-portfolio-manager/cache/scratch/upstream/apple`, and
(b) Apple's own Support/Developer documentation (URLs cited inline). Each finding
is labelled **CONFIRMED** (read in source or Apple docs) or **UNVERIFIED** (needs a
physical iPhone).

**Bottom line:** the message path exists and is close to our needs, but it is
**not** an unattended interval pinger. The official app exposes a Shortcuts action
that sends to a **numeric channel index**, the intents run in the app's process
(background-capable, not foreground-required), and the app is configured for
background BLE (`bluetooth-central` + CoreBluetooth state restoration). Apple's
own automation system has **no "every N minutes" trigger** — only discrete
time-of-day / event triggers — and the "run unattended while locked" behaviour is
documented-but-inconsistent. A physical iPhone test is required to know whether a
locked phone fires the chain reliably.

---

## 1. Can a personal automation run UNATTENDED, and on an interval?

**Interval:** **CONFIRMED — NO interval / "every N minutes" trigger exists.**
Apple's personal-automation trigger set is entirely event-based
([Intro to personal automation](https://support.apple.com/guide/shortcuts/intro-to-personal-automation-apd690170742/ios)):
event, travel, communication, transaction, and setting triggers
([Event triggers](https://support.apple.com/guide/shortcuts/event-triggers-apd932ff833f/ios),
[Travel triggers](https://support.apple.com/guide/shortcuts/travel-triggers-apd8ebfc4e8e/ios),
[Communication triggers](https://support.apple.com/guide/shortcuts/communication-triggers-apdd711f9dff/ios),
[Setting triggers](https://support.apple.com/guide/shortcuts/setting-triggers-apde31e9638b/ios)).
The **Time of Day** trigger offers only: **Sunrise / Sunset** (optionally offset by
15/30/45 min or 1–4 h), or a **specific clock time** that repeats **Daily /
Weekly / Monthly**. There is no hourly, per-N-minutes, or "repeat at interval"
option. The only event that approximates "many times a day" is creating **one
Time-of-Day automation per desired ping time**, or a single automation containing a
`Repeat … Wait` loop — the latter is widely reported to die when the phone locks or
the app is suspended (see §2 caveat), and is not a sanctioned interval scheduler.

**Unattended:** **CONFIRMED (in Apple docs) that most triggers can run without
confirmation.** Apple's "Create a new personal automation" page lists the
automations that "can be run automatically" — Time of Day, Alarm, Sleep, Arrive,
Leave, CarPlay, Email, Message, Transaction, Wi-Fi, Bluetooth, Apple Watch Workout,
NFC, App, Airplane Mode, Do Not Disturb, Low Power Mode, Battery Level, Charger,
Sound Recognition
([Apple Support](https://support.apple.com/guide/shortcuts/apdfbdbd7123/ios)).
Mechanically this means: turn **off "Ask Before Running"** on the automation, and
enable the shortcut's **Privacy → Allow Running When Locked**
([Apple Support, same page](https://support.apple.com/guide/shortcuts/apdfbdbd7123/ios)).
The one documented exception is **Before I Commute**, which "cannot be configured
to run automatically and requires confirmation."

**UNVERIFIED (the make-or-break):** that a **locked** iPhone fires *our specific*
chain (location read → text → Meshtastic send → URL POST) with **no tap**. Apple
documentation says it should, but there are consistent field reports of a "Tap to
Continue" dialog appearing for sensitive-data actions while locked, even with
"Run Immediately" + "Allow Running When Locked" set
([Apple Community thread](https://discussions.apple.com/thread/255538383),
[Automators Talk](https://talk.automators.fm/t/how-can-i-have-shortcut-automation-run-without-dialog-prompt-when-phone-is-locked/19111)).
This must be tested on the actual device/OS.

**Mitigations for the missing interval:** since there is no interval trigger, the
realistic unattended design is a **handful of fixed-time-of-day automations**
(e.g. every 15–30 min during a survey run — which means creating that many
automations), or accept event triggers (Bluetooth-car connect / charger / app
open). None of these gives true "ping every N minutes in a pocket."

> Correction to the earlier lead doc: our `0|lat|lon` survey ping cannot be
> scheduled at an interval by the official iPhone automation system. Reviewer
> should weigh fixed-time batches / event triggers, or the Android AppFunctions
> lane, for true interval pings.

---

## 2. Does the Shortcuts / App Intents path work while the app is BACKGROUNDED or not running?

**CONFIRMED (source):** the message intent is written to run **without** bringing
the app to the foreground. `MessageChannelIntent` is a plain `AppIntent` with
**no `openAppWhenRun`** override (default `false`) and its `perform()` is not
`@MainActor`-gated
(`Meshtastic/AppIntents/MessageChannelIntent.swift:11-51`). It checks a live
connection and otherwise fails cleanly:

- `if !(await AccessoryManager.shared.isConnected) { throw AppIntentErrors.AppIntentError.notConnected }` — `MessageChannelIntent.swift:26-28`
- `try await AccessoryManager.shared.sendMessage(message:toUserNum: 0, channel: Int32(channelNumber), …)` — `MessageChannelIntent.swift:45`

**CONFIRMED (Apple docs):** App Intents run on an arbitrary (background) queue, and
`openAppWhenRun` is the opt-in that "tells the system to bring the app to the
foreground when the intent runs"
([Accelerating app interactions with App Intents](https://developer.apple.com/documentation/appintents/acceleratingappinteractionswithappintents)).
Apple also states an intent extension "allows your code to run in the background,
where your app may not have any UI to show"
([Apple Developer Forums](https://developer.apple.com/forums/thread/770421)).
So the intent does not *require* foreground. Note the intents here live in the
**main app target**, not an extension, so the intent runs inside the app process
and needs `AccessoryManager` to have (or re-acquire) a radio connection.

**Caveat / risk — UNVERIFIED:** if the app was force-quit or suspended with no live
link, the intent will fire but `isConnected` may be false → it throws
`notConnected`; there is no reconnect-then-send logic in the intent. And there is a
well-known class of failure for BLE-scanning intents: a **custom intent that scans
BLE stops working when "Show When Run" is off**
([StackOverflow #72644861](https://stackoverflow.com/questions/72644861/ios-connection-to-bluetooth-peripheral-not-working-when-shortcut-option-show)).
Whether the Meshtastic intents (which reuse the app's already-established link
rather than scanning themselves) hit this must be tested on device.

---

## 3. Does the iOS app keep a live BLE link while backgrounded?

**CONFIRMED (source) — yes, it is configured and coded for background BLE:**

- `UIBackgroundModes = [bluetooth-central, location]` — `Meshtastic/Info.plist:182-186`.
- CoreBluetooth **state restoration** is enabled: `CBCentralManager` is created
  with `CBCentralManagerOptionRestoreIdentifierKey = "com.meshtastic.central"`
  (`BLETransport.swift:17, 86-91, 122-127`) and the delegate implements
  `centralManager(_:willRestoreState:)` (`BLETransport.swift:688-690`), whose body
  re-adopts the handed-back peripheral and re-runs the connect/config handshake
  (`BLETransport.swift:512-625`). The code even documents the on-device test
  procedure for OS-killing the app while connected (`BLETransport.swift:513-515`).
- The app **does not tear down the BLE link on backgrounding**: `appDidEnterBackground()`
  only flushes debounced saves and stops *scanning* when there is no active
  connection (`AccessoryManager.swift:1427-1440`); for an established link it just
  informs the connection (`AccessoryManager.swift:1433-1435`). The BLE connection's
  own background handler only suspends the RSSI polling task
  (`BLEConnection.swift:774-780`). `isInBackground` is tracked purely for UI
  discovery (`AccessoryManager.swift:243`, `AccessoryManager+D...:57-61`).
- History: this was recently hardened. GitHub issue **#1402** ("iOS app stalls
  BLE→MQTT forwarding in background; only resumes on foreground") requested exactly
  this CoreBluetooth restoration and was **closed/completed** (Sept–Oct 2025)
  ([#1402](https://github.com/meshtastic/Meshtastic-Apple/issues/1402)). The
  restoration code above is the fix that landed.

**UNVERIFIED (must test on device):** that the link stays alive for the *entire
duration* of a survey and that an intent firing from the background finds
`isConnected == true` — iOS may still suspend the process between callbacks, and
the issue thread shows background continuity was the exact pain point.

---

## 4. Can a Shortcut read current location, format `0|lat|lon`, and send to a named channel?

**CONFIRMED — location + format is standard Shortcuts:** the built-in
**Get Current Location** action returns the device location (with lat/lon) and a
**Text** action can template `0|{lat}|{lon}`. This is core Shortcuts functionality;
background use requires Shortcuts to hold location permission
(Settings → Privacy → Location Services → Shortcuts; "Always" recommended for
background triggers).

**CONFIRMED — but the channel is an INDEX, not a name.** The Shortcuts action
`"Send a Group Message"` is `MessageChannelIntent`, whose channel parameter is a
**numeric stepper 0–7**, not a name field:

```
@Parameter(title: "Channel", controlStyle: .stepper, inclusiveRange: (lowerBound: 0, upperBound: 7))
var channelNumber: Int
```
— `Meshtastic/AppIntents/MessageChannelIntent.swift:19-20`

So in the Shortcuts app you pick the **channel number** (0=Primary, …, up to 7).
It enforces the 200-byte UTF-8 limit (`MessageChannelIntent.swift:40-42`).

**The name→index resolution does NOT apply to Shortcuts.** `channelIndex(fromHandleOrName:)`
and `findChannels(matching:)` (`Meshtastic/Intents/IntentMessageConverters.swift:152-171`
and `:88-123`) are called only from the **SiriKit / CarPlay `INSendMessageIntent`**
handler (`Meshtastic/Intents/SendMessageIntentHandler.swift:137-157, 184-203`).
A repository-wide search finds **no `AppEntity`, `EntityQuery`, or `AppEnum`** in
the Apple repo — i.e. the Shortcuts intents expose **no pickable channel entity**
and therefore no channel-name parameter. (This corrects the earlier lead-doc claim
that a Shortcut "can target our Wardriving channel by name" — via Shortcuts it is
by **index**; by **name** only via Siri/CarPlay voice.)

**Practical consequence:** pin our survey channel to a fixed index (e.g. index 2),
name it "Wardriving", and hard-code that index in the Shortcut. Also note each
intent requires a **live connection** (`isConnected`) or it throws `notConnected`.

**UNVERIFIED:** that Get-Current-Location + Send-Group-Message inside a *locked,
background* automation actually completes end-to-end (ties back to §1/§2).

---

## 5. Server leg — can the app POST to an arbitrary URL?

**CONFIRMED — the app exposes NO arbitrary-URL POST.** The app's App Intents are
strictly device/mesh actions (send message, send waypoint, node position, contact,
channel settings, restart/shutdown/disconnect/factory-reset — see
`Meshtastic/AppIntents/*.swift`; `ShortcutsProvider.swift:11-42` registers the Siri
phrases). None performs an HTTP request to a user-supplied URL. The app talks to its
own backends (MQTT / `MeshtasticAPI`) only. There is no "post to my server" intent.

**CONFIRMED — the alternative is Shortcuts' built-in `Get Contents of URL` action,
which runs inside automations.** It supports Method (GET/POST/…), custom **Headers**
(e.g. `Authorization: Bearer <token>`, `Content-Type: application/json`), and a
JSON **Request Body**, and can be a step in any personal automation
([Apple Support — Web APIs in Shortcuts](https://support.apple.com/guide/shortcuts/intro-to-web-apis-apd2d448b2de/ios)).
So the chain can be: **Get Current Location → Text `0|lat|lon` → Send a Group
Message (channel index) → Get Contents of URL (POST to our server)**.

**Auth caveat (CONFIRMED general behaviour):** a token you paste into a Shortcut is
stored **in the shortcut** and iCloud-synced with it — it is not a keychain secret.
Treat it as low-value and **rotatable**: use a scoped survey-ingest bearer token,
HTTPS only, and plan to rotate. Also, an HTTP action that runs inside a locked
automation is subject to the same "some actions still prompt / don't run when
locked" caveat as §1; and any non-2xx result should be verified server-side.

**Authenticity note (project rule):** whatever the phone sends must land as an
ordinary RF/`src=rf` survey observation; the URL leg is transport only and must not
let the phone mint trusted counts (see `docs/observer-mode.md`).

---

## What still needs an on-device iPhone test (UNVERIFIED list)

1. **Unattended-on-lock:** with "Ask Before Running" off + "Allow Running When
   Locked" on, does a **locked** iPhone run the full chain (location → text →
   Send a Group Message → Get Contents of URL) with **no tap**? Repeat across a
   few hours.
2. **Background BLE continuity:** does the app keep the radio link for the whole
   survey (e.g. 30–60+ min backgrounded), and does an intent firing from the
   background see `isConnected == true`? (Repo history, #1402, says this was the
   fragile part.)
3. **Intent from cold/suspended app:** with the app not foregrounded (and after a
   memory pressure kill), does `MessageChannelIntent.perform()` still send, or throw
   `notConnected`? Does the "Show When Run off → BLE intent breaks" bug
   (SO #72644861) reproduce here?
4. **Channel index:** that the survey channel's Settings index matches the number
   selected in the Shortcut, and that the message arrives on that RF channel.
5. **No-interval confirmation:** confirm empirically there is no interval trigger
   in the installed iOS/Shortcuts version, and measure how reliably several
   fixed-time-of-day automations fire while locked.
6. **`Get Contents of URL` in-automation:** that a POST with a Bearer header
   succeeds from a locked/background automation, and verify the server received it
   (read-back, not just the action's success).
7. **OS version matrix:** behaviour is documented as varying by iOS version
   (17/18/26) — test on the target OS.

## Evidence index

| Claim | Evidence |
|---|---|
| "Send a Group Message" = `MessageChannelIntent`, channel index 0–7 | `Meshtastic/AppIntents/MessageChannelIntent.swift:11-45` |
| No `openAppWhenRun` (runs without foreground) | `MessageChannelIntent.swift:11-25`; Apple App Intents doc |
| Requires live connection | `MessageChannelIntent.swift:26-28`; `AppIntentErrors.swift:13-24` |
| Channel name→index only via SiriKit/CarPlay | `Intents/IntentMessageConverters.swift:152-171, 88-123`; `Intents/SendMessageIntentHandler.swift:137-157, 184-203` |
| No `AppEntity`/entity query (no name param in Shortcuts) | repo-wide search returned 0 |
| `UIBackgroundModes` bluetooth-central + location | `Meshtastic/Info.plist:182-186` |
| CoreBluetooth restore ID + `willRestoreState` | `Accessory/.../BLETransport.swift:17, 86-91, 122-127, 512-625, 688-690` |
| No BLE teardown on background | `AccessoryManager.swift:1427-1453`; `BLEConnection.swift:774-787` |
| App Intents surface in Shortcuts; deep links | docs `developer/deep-links.md:9`; `ShortcutsProvider.swift:11-42` |
| 200-byte / single-recipient rule | `docs/user/carplay.md:60-61`; `MessageChannelIntent.swift:40-42` |
| Automations that can run automatically; no interval | Apple Support `apdfbdbd7123`, `apd932ff833f`, `apd8ebfc4e8e`, `apde31e9638b` |
| `Get Contents of URL` in automations | Apple Support "Web APIs in Shortcuts" `apd2d448b2de` |
| Background BLE was fragile, restoration added | GitHub `meshtastic/Meshtastic-Apple#1402` |
| BLE intent breaks with "Show When Run" off | StackOverflow #72644861 |

---

## 2026-12-22 on-device session — LANE SUPERSEDED (card t_877eb6b5 closed)

**Device:** Gregory's iPhone 15 Pro Max, **iOS 27.3**. Wardriving app 1.6.28 (build 40)
installed same session (signed + installed over SSH after GUI-session keychain unlock;
see kanban t_877eb6b5 comment for the signing path).

**Disposition — Gregory's decision:** the Wardriving app and the official-app +
Shortcuts lane were **options for the same end result** (survey pings). The app
fleshed out well and iOS feasibility proved higher than originally believed, so the
Shortcuts lane is **retired, superseded by the app-native survey ping + GUID dot
sync**. The plaintext `0|lat|lon`-on-mesh format is also out of favor: the project
moved to the GUID approach, which does not broadcast location on the mesh.

**What was observed on device (not inferred):**
- The `WR Ping`-equivalent shortcut exists ("Send a Group Message 3": Current
  Location → Send `0|Latitude|Longitude` to channel 2) and **fires manually**.
  Gregory sent `0|43.06522034043451|-78.87822281341453` to channel 2 from it.
  Screenshot: `docs/evidence/ios-shortcuts-wr-ping-2026-12-22.jpeg`.
  (Manual fire only — no RF-side read-back captured, so §4 channel-index
  correctness stays CONFIRMED-by-source, not CONFIRMED-by-RF.)
- **Constraint discovered:** one radio cannot BLE-pair to the official Meshtastic
  app AND the Wardriving app simultaneously (single BLE central). Running both
  would need a relay/proxy (MeshMonitor-style), not implemented. This alone made
  the lane's test setup (official app holding the link) incompatible with actual
  wardriving use.

**UNVERIFIED list disposition (per test-plan §5, explicit per item):**
1. Unattended-on-lock — **not executed** (lane retired).
2. Background BLE continuity — **not executed** (lane retired; the question now
   belongs to the Wardriving app's own background BLE, tracked separately).
3. Intent from cold/suspended app — **not executed** (lane retired).
4. Channel index — **partially supported**: manual fire targeted channel 2 and the
   send path worked; no RF-side confirmation captured.
5. No-interval confirmation — **not executed on device**; still CONFIRMED-by-source
   only (trigger list not screenshotted on iOS 27.3).
6. `Get Contents of URL` in-automation — **not executed** (lane retired).
7. OS version matrix — **iOS 27.3 recorded**; no repeat of T2 (lane retired).

**Forward lane:** app-native survey ping + GUID dot sync (dot-only grid model),
with the on-air anonymous token as kanban t_861750f8.
