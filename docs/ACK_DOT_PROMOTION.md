# Ack-Receipt Dot + Server-Ack Promotion

Status: DESIGN (dev). Owner: unlazy-portfolio-manager. Date: 2026-10-14.

## Problem

Today an ack the client receives for a `want_ack` survey poll is **not** a first-class fact:

- `radioClient.onAck`/`onImplicitAck` call `markDotAcked(requestId)`, which recolours only the
  **sending** (source) dot to cyan, and `postClientFlag("acked")`, which POSTs the ack position to
  the server for a cell update — but **no new dot is rendered at the ack receipt position**.
- Therefore the *ack receipt position itself* — a genuinely valuable map-growth fact ("a relay/bidir
  path was proven, observed here") — is silently dropped. The user model is *dots are truth*; the ack
  is exactly the kind of fact that should grow coverage but is currently discarded.

Additionally the ack-reported coordinate is not guarded by the GPS-lock floor that the other report
paths enforce: `postClientFlag` checks only `_clientLon!=null`, and `addRxDot` overwrites
`_clientLat/_clientLon` from an un-sanitized packet position, so a coarse/stale fix can seed the ack
position.

## Desired model (user 2026-10-14)

1. **Ack-receipt position yields a real on-screen dot** — minimally purple (traffic heard), but
   because it is tied to a send, it proves the earlier (source) dot **and** the new ack dot → both
   promote to cyan/blue.
2. **Green when the server was involved in the ack.** The server ear is `CLIENT_MUTE`. IMPORTANT
   (user 2026-10-14 correction): `CLIENT_MUTE` DOES prevent our **implicit ack** mechanism for
   channel messages (hearing one's own broadcast relayed back and treating that as an ack). The
   **explicit Tapback reply** is a SEPARATE, related thing that still works: the ear can transmit
   its own tapback/ack packets (it only refuses to forward others' traffic). So "green on server
   involvement" rests on the EXPLICIT tapback reply (server_ack), NOT on the implicit-ack
   mechanism, which CLIENT_MUTE suppresses. That explicit server ack proves "route to the server
   is stable" → promote the receiving dot and its cell to green.
3. The **whole cell** should reflect the highest dot-fact in that cell (existing ladder), so a green
   server-ack dot in a cell promotes that cell to green.

## Facts confirmed in code

- `classify()` (coverage.py:125) is the single cell-promotion authority; cells read dot-facts only;
  `nodes.last_*` never reaches a cell.
- Dot ladder (client, app.js): DOT_PENDING < DOT_NONE < DOT_RX < DOT_RELATED < DOT_CONFIRMED
  (`_statusRank`). Green never downgraded.
- `markDotServerConfirmed` already exists for the WS "heard" server-RF-confirm → green path, gated
  on `isServerRfConfirm(src=="rf")` + pkt_id match. This is the server-heard first-message → green
  path the user references.
- WS "heard" event (`{type:"heard", obs, status}`) carries `obs.listener_node` = server ear node
  number when src=="rf". This is how the client can learn the server ear's node id → attribute an
  incoming RF tapback to the server.
- Tapbacks (server → client): the server sends ✅/👍 emoji reactions (tapback.py `maybe_react`).
  The client already decodes received reactions (`radio.js` gives `pkt.from`, `pkt.replyId`,
  `pkt.emoji`, `pkt.portnum`) but only logs them (app.js `rx-reaction`), promoting nothing.
- Ack receipt is at `_clientLat/_clientLon` (the ack arrives at the client's present position) — a
  real fact, but its coordinate must be GPS-locked to be a trustworthy dot.

## Design

### A. Ack-receipt dot (client, pure + testable)

Add `addAckDot(lat, lon)` (coalesced like rx dots) that:

1. Creates a dot at the ack-receipt position with `src:"ack"`.
2. Sets status DOT_RELATED (cyan) directly — it is tied to a send, so both legs are proven →
   cyan, not just purple. (Purple remains for arbitrary heard traffic; an ack is *stronger*.)
3. Promotes the source dot (the one whose `ackId==requestId`) to DOT_RELATED too.
   `markDotAcked` already does (3); add (1)+(2) via a new call wired into `onAck`/`onImplicitAck`.

GPS lock gate: only create the ack dot / POST the flag when `_gpsLocked` (same floor as
`postReport`/`postTimeoutReport`). The coordinate that reaches the server and the dot is the
**locked** client position, never an un-sanitized packet position.

Fix the coordinate integrity bug that lets a stale/coarse fix seed an ack report:
- `postClientFlag` must gate on `_gpsLocked` (like postReport).
- `addRxDot` must NOT silently overwrite `_clientLat/_clientLon` from an un-sanitized packet
  position when building the report body; use the locked live position (a safe move: only set
  `_client*` from `setLivePosition`, which enforces the accuracy floor).

### B. Server-ack → green (client attribute + server affordance)

Goal: a dot whose ack came **from the server** (the ear) promotes to green, and its cell follows.

**Server-side affordance (new, tiny):** when the server decides a report deserved a green-forming
tapback, also **publish a WS `heard`-like `ack` event** carrying `listener_node` = the ear node so
the client can attach the green without guessing. This is the "unofficial ack" made explicit over
the internet.

Concretely (tapback.py / app.py): in the tapback send path, after a successful RF send, publish
`{type:"server_ack", obs:{actor_node:<dest>, listener_node:<ear>, pkt_id:<reply_id>}}`. This turns
the existing RF tapback into a *server-involvement* fact the client can act on.

**Client (pure + testable):** handle `ev.type==="server_ack"` in the WS handler → treat it like a
server RF-confirm for the matching source/ack dot(s): find the dot whose `ackId==pkt_id` (or, via
the ack-dot, its source) and `_setDotStatus(DOT_CONFIRMED)` (green). If `pkt_id` is null, fall back
to cell match (mirroring `markDotServerConfirmed`).

Guard: only accept `server_ack` when `obs.listener_node` is present and the pkt_id is known — never
green from a self-echo; never green from an app-originated observation.

### C. Cell promotion

No cell-logic change needed: cells are a summary query of the highest dot-fact in the cell
(existing ladder). A green ack/server-ack dot in a cell promotes that cell to green through the
existing `classify`/ladder on the next server flush/report. Verify the cell reflects the new green
dot via the existing grid_cells ladder after the flag report.

### Rationale for "green requires server involvement"

Pure client ack (some other node relayed our ping): a real fact, but it proves a path to an
arbitrary node, not the server. Only a server-involved ack (RF tapback/ack from the ear node) proves
"route to the server is stable" → that is what earns green. Client-only ack stays cyan. This matches
the user's ladder.

## Out of scope / deferred

- Changing the server's CLIENT_MUTE provisioning. `CLIENT_MUTE` suppresses implicit acks (not usable),
  but the ear CAN still transmit explicit tapbacks — so the server_ack path works today with no
  provisioning change (role semantics verified + user clarification 2026-10-14).
- PROD promotion: DEV only, per dev/prod split. Promotion requires user auth after DEV tests pass.

## Test plan

- `tests/test_ack_dot_promotion.py` (new, Node-harness like test_client_live_dot.py):
  - ack creates a new DOT_RELATED dot at the locked ack position (not just recolors source).
  - source dot + ack dot both cyan after ack.
  - ack coalesces (no duplicate stack) within window.
  - `server_ack` WS event → matching dot green (pkt_id match).
  - `server_ack` with null pkt_id falls back to cell match.
  - app-originated / self-echo event does NOT green.
  - `postClientFlag`/ack-dot are gated on `_gpsLocked`; un-locked ack produces no dot/no report.
- Server tests: server_ack WS event published on green-forming tapback; pkt_id/listener_node carried.
- Full suite green; GATES ledger for the change.