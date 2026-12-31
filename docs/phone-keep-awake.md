# Keeping the Wardriving client awake (Android + iPhone)

**Task** `t_819c9761` · **Type** research/design (implementation out of scope unless separately decided)
**Status** © 2026-10-06 · researched against current web-platform/browser-support data

## Problem

User feedback: *"When Wardriving the user's phone will lock or go to sleep."*

The wardriving client is a web app the driver keeps open while driving. If the
screen auto-locks / puts the phone to sleep mid-drive, the radio link (Web Serial
on Android/Chrome, BLE via Bluefy on iOS), position dots and live coverage all
stop until the driver unlocks and recovers.

Two levers, both developed below:

1. **End-user phone settings** (no code on our side) — the immediately shippable win.
2. **App-side changes** in the web client — primarily the **Screen Wake Lock API**,
   with a NoSleep-style video fallback for browsers that lack it.

The honest headline: **Android Chrome is fully solveable in code today. iOS is
solveable on recent iOS (18.4+); on older iOS the reliable answer is an end-user
setting plus the video fallback being unreliable, so the settings are the fix.**

---

## 1. App-side: what the client can actually do

### 1a. Screen Wake Lock API (`navigator.wakeLock.request("screen")`) — the real API

This is the W3C-standard, purpose-built mechanism to keep the screen from dimming
or locking.

> ⚠️ **Advisory only — may NOT defeat the OS auto-LOCK.** Per the W3C spec, the
> wake lock "prevents the system from turning off a device's screen" and UAs/OS
> "MUST treat wake lock acquisition as advisory-only" — it holds the *display*
> (prevents dim/sleep), and only keeps the phone from re-locking as a *side effect*
> of the screen staying alive. Real-world reports confirm a phone can still
> auto-lock behind it (e.g. a screen-up device auto-locking after ~2 min despite a
> held wake lock; iOS "Attention" / passcode auto-lock is a separate OS behavior).
> It is also refused/time-limited on battery or power-save, and unreliable on iOS
> WebView < 18.4. **Treat it as an enhancement, NOT the primary fix** for the
> "phone locks or sleeps" symptom — the user "drive settings" sheet (§2) is the
> dependable path and the first line of defense.

**Support (cross-checked MDN + caniuse + Chromium + WebKit):**

| Platform | Wake Lock | Notes |
|---|---|---|
| **Android**, Chrome/WebView 84+ | ✅ **Full** | Works today. |
| **Android**, Firefox 126+ | ✅ Full | (client uses Chrome; firefox is future-proofing) |
| **iOS**, Safari/WebView **18.4+** (2025-03-31) | ✅ **Full** | WebKit shipped the "charger/plugged-in" gate; fully enabled on 18.4+. |
| **iOS**, WebView (Bluefy) 16.4–18.3 | ⚠️ Partial | Known broken for standalone Home Screen Web Apps (WebKit bug 254545); **Bluefy is its own WebView usage, so treat 16.4–18.3 as unreliable.** |

Client impact:
- **Android Chrome = the dev-node Web Serial path. This is fully covered today.**
- **iOS Bluefy**: reliable on iOS 18.4+; before that, treat it as not-working and lean on settings + the fallback.

**Operational constraints (implement correctly):**
- **HTTPS-only** (or http://localhost). Chrome/Safari/Firefox throw `NotAllowedError` on plain HTTP.
  Our primary serving path is already HTTPS (`https://wardriving.example.com:8444`),
  via `app.js` `isProxied` detection — good.
- **User gesture required** to request on some browsers; silent/background first-request
  can be rejected. Must be triggered from a tap/click handler.
- **Auto-released on `document.hidden`** (tab backgrounded / screen off) — **must
  re-acquire inside a `visibilitychange` handler when it becomes visible again.**
- **Can be refused by the system** (e.g. low battery) → wrap in try/catch and surface
  the outcome so we degrade honestly instead of assuming it worked.
- Only `screen` type exists (no CPU/system lock shipped in any browser).

**Feature-detect + graceful degradation.**
`if ("wakeLock" in navigator)` → request on the toggle; else fall to the video shim
(below) or, on iOS < 18.4, inform the user to change their Auto-Lock setting
(§2) — do not silently claim the screen is held.

Suggested UI affordance: a **"Keep screen awake" toggle** (default off) that, when
enabled from the radio/survey area, requests the lock, listens for the sentinel's
`release` event, and re-requests on visibility. Surface state ("held / released /
unsupported") rather than a silent fire-and-forget.

### 1b. Video keep-alive shim (NoSleep-style) — fallback when Wake Lock is missing

`NoSleep.js` works by playing a tiny blank video on loop; browsers don't signal sleep
while a video is playing. Verified behavior:
- **Android/Chrome: works reliably.**
- **iOS Safari/WebView: flaky** — historically required the video to be visible,
  unmuted, and non-looping (iOS 15: `timeupdate` not firing when hidden); behavior
  changed across minor iOS versions and regressed again. It is **not a dependable
  iOS guarantee.**
- **Cost: high.** Video-at-full-power is battery- and CPU-hungry (NoSleep repo's own
  issues document near-maxed CPU). Only run it behind an explicit user opt-in and
  only while "keep awake" is on — pause it when not needed.

Use as **fallback only** (browser lacks `navigator.wakeLock`), and treat on iOS as
"best effort," never a guarantee.

### 1c. Fullscreen API — do NOT use for this purpose

- Chrome Android: works. iOS Safari ≤ 26 **has no element/fullscreen API on iPhone**
  (only `<video>` via `webkitEnterFullscreen`); iOS 26/Safari 26 added the standard
  HTML Fullscreen API but it does **not** keep the screen from sleeping/auto-locking —
  it's screen real-estate, not a wake mechanism.
- Fullscreen is a UX feature, not a keep-awake tool. Out of scope for this issue.

### 1d. Location/WS activity as a wake signal

The client already holds the Survey WS + polls; periodic activity and an active
WebSocket do **not** reliably defeat mobile auto-lock (they do keep the page from
being frozen as aggressively on some platforms, but they are not a documented
wake-lock mechanism). Use the wake lock / settings, not activity, as the answer.

---

## 2. End-user settings we can propose (no code) — the immediately shippable fix

Distribute this as a short "drive setting" card/note to wardrivers.

### Android (Chrome/Web Serial path)
- **Screen timeout → Never / longest.** *Settings* (varies by OEM; often Display
  or "Screen timeout" / "Lock screen" → *Sleep*). Set while driving, restore after.
- **Keep screen on while charging** (if the phone is on a 12V/cigarette charger):
  many Android builds offer *Settings → Display → "Keep screen on while charging"*.
- **Developer-options "Stay Awake"** (unlocks the otherwise-dev-level never-sleep):
  *Settings → About phone → tap the OS build 7×* to reveal Developer options →
  *Developer options → Stay awake* (screen never sleeps). Only effective while
  plugged in.
- **Disable battery-saver / power-saving sleep** while driving (battery saver forces
  aggressive sleep).
- Server-reachable phones are plugged-in far more often → the dev "Stay Awake"
  option is the strongest Android tool when a power source is available.

### iPhone (Bluefy / BLE path)
- **Auto-Lock → Never (or longest).** *Settings → Display & Brightness → Auto-Lock.*
  This is the #1 iOS fix for "screen turns off during navigation."
- **Turn off "lock while looking at it" behavior if present** (Attention Aware can
  still dim/lock during nav in some configs).
- **Low Power Mode**: on iPhones with it (iOS 26+ feature surfaces), Low Power Mode
  adds its own "turn screen off after ~5 min" behavior — disable while driving.
- **Guided Access** (Accessibility) is a heavier "pin the app" alternative for
  kiosk-style use, not needed for a normal driver.
- Bluefy itself: closing/re-pairing is tracked under a separate task
  (`t_ea0ed6be`); for keep-awake, the phone-level Auto-Lock is the operative setting.

---

## 3. Recommendation

1. **Ship the user "drive settings" sheet (§2) first (primary, zero code)** — it is
   the only dependable fix for *both* the lock *and* the sleep, on ALL iOS versions,
   and the first line of support for "phone locks/sleeps during Wardriving."
2. **Implement the Screen Wake Lock API as an OPTIONAL enhancement** (code) — a
   toggle in the radio/survey area, feature-detected, HTTPS-aware, re-acquired on
   visibility, state surfaced to the user. Treat it as supplemental, not the fix:
   it fully works on Android Chrome (the dev-node Web Serial path) and iOS 18.4+, but is
   advisory, can be refused on battery/power-save, and may not stop the OS auto-lock.
3. **Add the NoSleep video shim as a fallback** behind the same user opt-in, for
   browsers with no `navigator.wakeLock` — best-effort (and battery-hungry) on iOS.
4. **Gate the code phases on evidence**: only build #2/#3 if wardrivers report the
   settings sheet is insufficient; do not presume the code path beats the settings.

### Done-when acceptance for the follow-on implement task (if approved)
- Wake-lock toggle requests on tap; holds while "keep awake" is on; re-acquires on
  `visibilitychange` → visible; surfaces held/released/unsupported; falls back to the
  video shim when `wakeLock` is absent; HTTPS-gated with no exception on plain HTTP.
- Verified end-to-end in Chrome on the Android radio (Web Serial) and, when an
  iPhone is available, Bluefy on an iOS 18.4+ device (ties into the existing iOS
  on-device test task `t_877eb6b5`).

## Sources
- MDN — `WakeLock` / Screen Wake Lock API (support matrix, HTTPS + low-battery
  refusal, re-acquisition pattern).
- caniuse `wake-lock` / web-platform-features (Chrome 84, Android 84+, iOS 18.4).
- WebKit bug 254545 (iOS 16.4–18.3 Home Screen Web App gap).
- richtr/NoSleep.js repo + issues (#66 CPU, #135 iOS 15: must be visible/unmuted/
  non-looping, `timeupdate` fix) + word-of-mouth community threads.
- Safari iOSTech / community write-ups on Auto-Lock → Never, Attention Aware, dev
  "Stay Awake," and Fullscreen-API-on-iPhone limitations.