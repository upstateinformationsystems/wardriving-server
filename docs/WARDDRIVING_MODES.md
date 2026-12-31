# Wardriving TX/RX Mode Engine — Design (Meshtastic)

Status: **design (research phase)** → pending build approval.
Ledger: `GATES.research-modes.md`.
Rev 2 (2026-09-09): corrected per Gregory — a real ACK is a **DM to a named
recipient** (zero- or multi-hop depending on routing); a DM still yields implicit
echoes from intermediate relays; but a DM is **E2E to the recipient (no channel
PSK)** so listeners cannot read it. → Primary survey = shared-PSK broadcast (all
listeners participate, relay-echo for coverage); DM-to-server-node = optional
deferred true-ack path.

## 0. Guiding constraint

This is the **Meshtastic** wardriving client. The reference modes assume
**MeshCore** (competing protocol); we ADAPT the *concepts* onto Meshtastic
primitives only where stock Meshtastic actually supports them. Every claim below
is cited to a Meshtastic source (or our code) — none invented.

## 1. Meshtastic primitives we can actually use (grounded)

| Need | Meshtastic primitive | Source |
|---|---|---|
| **Send a survey ping / position** | `POSITION_APP` broadcast on a channel | meshtastic.org/docs/overview (PortNum) + our `radio.js:398 encodeSendPositionPacket` |
| **True delivery ack (DM)** | A **Direct Message** (a packet with a known `to` = a specific node, `want_ack`) → real ACK/NAK from that recipient, resent ≤3×. A DM is **end-to-end encrypted** to that recipient (public-key, no channel PSK), so other nodes can only see the envelope, not decrypt it. It may be **zero-** or **multi-hop** depending on routing — a relay node forwarding it is a *different* node than the recipient. | meshtastic.org/docs/overview/mesh-algo/ (Layer 2 reliable) + DM/PKI semantics |
| **Implicit echo from a relay** | When a packet (broadcast **or** DM) is relayed by an intermediate node that is *not* the recipient, the sender hears that relay — an implicit ack proving RF reach to that relay, even without a true end-ack. Broadcast `want_ack` specifically only ever yields this (broadcast ACKs suppressed). | mesh-algo "Managed Flooding" + mesh.proto note |
| **Passive RX** (what we overhear) | Client decodes every `FromRadio` we receive | our `radio.js` readLoop (v55+) |
| **Neighbor graph (repeater neighbors)** | `NEIGHBORINFO_APP` module (fw 2.2.0+): nodes broadcast their 0-hop neighbors + per-link SNR | meshtastic.org/docs/configuration/module/neighbor-info/
| **Trace/path to a target** | `TRACEROUTE_APP` module (fw 2.0.8+), route + per-hop SNR; ≤1/30 s, uses channel 0 by default | docs/configuration/module/traceroute |
| **Isolated survey channel** | Secondary channels (index 1+): custom PSK, name, per-channel position_precision; active channels consecutive | meshtastic.org/docs/configuration/radio/channels |
| **Periodic position cadence** | `position.position_broadcast_secs` (+ smart broadcast) | docs/configuration/radio/position/ |

## 2. The honest ack picture (this changes the design)

**Key finding (R1):** our current client sets `want_ack=true` on a **broadcast**
position (`to=0xFFFFFFFF`). Meshtastic docs are explicit that **broadcast ACKs
are suppressed** — for a broadcast there is NO per-node ACK. The "ack" we get is
actually the implicit *echo*: we hear some node rebroadcasting our packet. That's
genuinely useful (it proves RF coverage: someone repeated it), but it is **not**
a delivery confirmation to our server ("routed to an observer").

So there are **two distinct confirmation tiers** — and the DM one has a real
multi-listener tradeoff the design must honor:

1. **RF coverage (echo):** whichever we send (broadcast or DM), if an *intermediate*
   node relays it we hear that relay → "this spot has RF reach to that relay."
   Reliable as a *radio survey* signal. A **broadcast** (shared-PSK channel) only
   ever yields this for coverage — broadcast ACKs are suppressed by design.
2. **Directed delivery (true ACK):** a **DM to one named node** with `want_ack`
   → real ACK/NAK from *that recipient* (zero- or multi-hop), resent ≤3×.
   **Tradeoff:** a DM is **end-to-end encrypted to that recipient** (no channel
   PSK) — so **other listener/observer nodes cannot decrypt/participate** in a DM
   survey. Only an intermediate relay's *echo* is visible to the mesh at large.

**Design consequence (locked):** for a wardriving mesh whose value is
**multi-listener coverage**, the **primary survey transmit is a shared-PSK
broadcast** (all PSK-holders decode + participate, and we use relay-echo for
coverage). A **DM-to-a-named-server-node** is an *optional, documented* path for
a true per-node delivery ack (our server's RF-ear node when in range) — it adds
value only for that single leg and is invisible to other listeners.

## 3. Mode engine (ADAPTED to Meshtastic)

Blueprint: manual / hybrid / passive / active / trace. Meshtastic mapping:

| reference mode | MeshCore idea | Meshtastic adaptation | Feasible |
|---|---|---|---|
| **Manual ping** | one channel message, listen for echo | Send one `POSITION_APP` broadcast with `want_ack=true`; watch for echo (tier-1) within 5 s; POST result | ✅ client-only |

> **Implemented scope (2026-10-03, user decision):** the shipped client folds
> the standalone **"Manual" mode into the universal "Ping now" button** — pinging
> on command is always available in any mode. Real selector modes are **Active**
> (auto interval broadcast) and **Passive** (no auto TX). Passive still does NOT
> block a user-triggered "Ping now" probe, so "Passive" strictly means "no
> automatic TX", not "never transmits".
> **"Ping now" never disables the Active auto-poll:** it fires one RF probe and
> then re-arms the interval (the seconds countdown restarts from the top of the
> poll interval), so new dots keep appearing after a manual ping. In Passive it
> transmits the single probe and arms nothing.
| **Active** | TX channel message on interval | Interval broadcast position (`position_broadcast_secs`, + echo detection) | ✅ client-only |
| **Hybrid** | alternate TX + discovery | Alternate a broadcast position (TX, echo) with a **traceroute** (discovery-like, per-hop SNR) or **neighbor-info request** | ✅ where traceroute/neighbor is wanted; requires fw ≥2.0.8/2.2.0 |
| **Passive / Hybrid-RX** | RX-only, discovery queries | Receive + decode all FromRadio observations; optional `NEIGHBORINFO`/traceroute requests; **no TX flooding** | ✅ client-only |
| **Trace** | trace path to a repeater | `TRACEROUTE_APP` to a target node (per-hop SNR) — the closest native analog of "mesh path" | ✅ needs fw ≥2.0.8 |

**Meshtastic limitations (state, don't fake):**
- NO per-mesh "discovery ping to all repeaters" with a single response set — the
  closest are traceroute (one target) and neighbor-info (broadcast graph).
- NO server round-trip ack by stock — see §2. Tier-1 (echo) is the survey signal;
  tier-2 (true ACK) only to a named peer.
- Broadcast position `want_ack` gives echo only, not per-node ACK.

## 4. Proposed state machine (client-side)

```
[session idle] ──Start Session──▶ [active mode]
   active: ──timer(interval)──▶  broadcast POSITION_APP(want_ack) → listen 5s
              ├─ echo heard ─▶  mark cell confirmed (retain RX/BIDIR)
              └─ no echo    ─▶  mark cell heard-but-unconfirmed
   hybrid:    alternate active broadcast | traceroute|neighbor-info request
   passive:   RX-only decode; no TX; optional neighbor-info/traceroute queries
   trace:     IRT directed TRACEROUTE_APP to target node (≤1/30s)
mode switch only when not mid-send window; TX capacity = server-capped count,
PASSED to client so it knows when to drop to passive (§5).
```

## 5. TX capacity limits (client honors server cap)

- Server tracks active TX wardrivers per session/region (already `/api/sessions`
  + cap, GAP table row 3 "Session slots").
- Extend: when at capacity, server tells client → client auto-drops TX-depend road
  (active/hybrid) to **passive** (RX-only), exactly the reference's "TX capacity →
  Passive Mode only."

## 6. What's client-only vs needs firmware, on the dev-node (our device)

- **Client-only (no firmware change):** manual/active/passive modes, interval
  cadence, echo detection, RX decode, POST observations, per-device app_id,
  TX-capacity downgrade. This is the bulk of the engine.
- **Firmware/module needed:** traceroute (fw ≥2.0.8 — dev-node/Heltec nRF52 is on
  modern fw, likely fine), neighbor-info (fw ≥2.2.0, configured per node).
- **Directed delivery ack** = a DM to a named peer node (our server's RF ear
  ttyUSB0 node). E2E to that node; other listeners can't read the DM. **Optional
  value path**, not the primary survey — see §2.

## 7. Open decisions to confirm before build

1. Do we still want the current **every-20s broadcast want_ack** as "active"
   cadence, or move to `position.position_broadcast_secs`-driven + explicit mode
   interval? (current 20 s is fine for a local survey; heavy for a big mesh)
2. **Hybrid's discovery half:** traceroute (needs a target node id) vs
   neighbor-info (broadcast graph) — pick one as the default.
3. **Directed-ack peer (DM):** wire the server RF-ear node as a DM target for a
   true per-node ack when in range? (adds value for that single leg; other
   listeners can't read the DM.) — **Deferred** by default (see §2).
4. Scope for build round: **manual + active + passive** first (all client-only,
   no fw dependency), then **hybrid (traceroute)** + **trace** + **TX cap**.

## Sources
- meshtastic.org/docs/overview/mesh-algo/ + overview/ (broadcast ack/echo, reliable zero-hop)
- docs/configuration/radio/channels (secondary channels, PSK, position_precision)
- docs/configuration/radio/position (broadcast_secs, smart broadcast)
- docs/configuration/module/neighbor-info (NEIGHBORINFO_APP, 2.2.0+)
- docs/configuration/module/traceroute (TRACEROUTE_APP, 2.0.8+, per-hop SNR, 1/30s)
- meshtastic.org/docs/configuration/module/mqtt (MQTT bridge, ports)
- our code: wardriving/static/client/radio.js (encoders), app.js (auto-report timers)