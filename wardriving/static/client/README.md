# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Static PWA client for the wardriving server.

Served from this Flask app at /client/ (see static/client/).
The client:
  - Shows the live coverage grid on a MapLibre map (fetches /api/grid + /api/observations)
  - Streams live "heard" events over WebSocket (WARD_WS_PORT)
  - Reports observations to the server over REST (/api/report)
  - Can talk to a phone-paired Meshtastic radio DIRECTLY, adapting between
    Web Bluetooth and Web Serial (radio.js): parses the Meshtastic protobuf
    wire protocol (FromRadio → MeshPacket → Data/Position) with no dependencies.
"""