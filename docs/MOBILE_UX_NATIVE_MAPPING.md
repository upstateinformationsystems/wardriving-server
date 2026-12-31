# Wardriving PWA → future native iOS app: UX consistency notes

Author: Hermes (for Gregory), 2026-09-05. No native iOS work started — this is a
design/consistency reference so a future native app stays aligned with the web UX.

## Interaction model (web client v61 — Option A, tab-bar IA)

Gregory chose **Option A: a bottom navigation bar**, matching native mobile app
structure. On phones the wardriving client is organized into four tabs:

| Tab     | Contents |
|---------|----------|
| **Map** | Full-bleed coverage map (default). Drawer hidden; tapping Map again toggles the legend. Compact status in the `#status` pill and node popups. |
| **Drive** | The field-work actions: 🔌 Connect radio (+ transport picker), ⚙️ Configure Node Channel, 📡 Report position, ▶ Run coverage simulation, Sessions. (Rides block removed v150 — the server auto-buckets rides; diagnostics moved to Settings → Connection & diagnostics.) |
| **Explore** | Coverage/map-data controls: grid mode, cell color / spectrum, effective-coverage thresholds + min samples, filters, palette, LOS, topology, jump-to-place. |
| **Settings** | App & display: API key, self-register, theme, history scrubber, map tiles, noise floor, community/leaderboard, trace sweep. |

Desktop/tablet (≥481px) keeps the original single left side panel with all four
sections stacked — no behavior change for existing desktop users.

## Sizing / layout rules

- **Width-based breakpoint** at 480px (`min-width: 481px`). Layout must not key
  off device height (rotation jitter). This matches the established iPhone rule.
- Mobile = bottom-nav tabs + a bottom drawer for the active tab's controls.
- Touch targets ≥44px; segmented buttons ≥42px; inputs/selects ≥40px.
- `env(safe-area-inset-bottom)` clears the Android gesture bar / iOS home
  indicator for both the tab bar and the drawer.

## Native-iOS mapping (when we build the app)

| Web pattern (now)        | Native iOS equivalent               |
|--------------------------|-------------------------------------|
| Bottom nav — 4 tabs      | **UITabBarController** (4 tabs)     |
| Map as default tab       | First UITabBarViewController        |
| Drawer for tab controls  | UIView/panel presented in the tab, or UISheetPresentationController for transient panels |
| Safe-area (env)          | safeAreaLayoutGuide / safeAreaInsets |
| 44px touch targets       | Apple HIG min 44×44pt tap target     |
| Light/Dark/System theme  | UITraitCollection / overrideUserInterfaceStyle |
| Collapse to full map     | Hide chrome; full-screen map (e.g. navigation bar auto-hide) |

## Design principles to carry over

1. Thumb zone = bottom of the screen for primary actions (Drive tab is the
   lowest, most-reachable tab).
2. Map is always the hero — chrome is minimal and separate tabs keep it out of
   the way.
3. Same visual language: light/dark/system, green accent (#166534 / #4ade80),
   colorblind-accessible palettes.
4. One gesture hides chrome → full map.

## What this does NOT cover

- Native iOS implementation (not started — explicitly deferred).
- Web Bluetooth / Web Serial on iOS (unsupported by iOS Safari). The future
  native app would use CoreBluetooth / USB via frameworks instead; the tab-bar
  IA above is the layer that transfers cleanly.