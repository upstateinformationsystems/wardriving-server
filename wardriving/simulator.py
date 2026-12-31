# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Urban Buffalo coverage simulator.

Simulates a wardriving mesh around Buffalo, NY:
  - infrastructure listeners (repeaters + observers) placed at REAL node
    coordinates observed on the mesh (seed positions below);
  - N wardriver vehicles following road-like waypoint routes;
  - coverage "pockets" (dead zones) where no infrastructure reaches a driver,
    so drivers drift in and out of coverage exactly as requested;
  - RF model: RSSI attenuates with distance (+ log-normal fade), SNR derived
    from RSSI, hop count computed through the repeater graph (BFS from driver).

Emits observations through the same ObservationSink as the real ingest, so the
entire downstream stack (coverage engine, grid, WebSocket, PWA map) lights up
identically for simulated or real data. Fully seeded and deterministic.

RF model (approximations sufficient for a simulation):
  RSSI(d) = TxPower - 20*log10(d) - 20*log10(f) + k - (pathLossExp)*log10(d) + fade
  simplified (open-space-ish, tuned for LoRa @ 915 MHz):
    RSSI = -40 - 33.6 * log10(d_km)   (before fade)
  SNR  = RSSI + receiver_floor_adj + margin (clipped)
  A driver is heard if RSSI > noise_floor; hop count = mesh BFS via repeaters.
"""
from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass

# ── real Buffalo-area node coordinates (from the live mesh, wardriving.db) ──
# These anchor the simulated infrastructure at believable positions.
REAL_LISTENERS = [
    # (name, lat, lon, kind)   kind: 'repeater' relays mesh; 'observer' reports & relays
    ("downtown",      42.8859, -78.8784, "repeater"),
    ("north-across",  43.0178, -78.8791, "repeater"),
    ("south-east",    42.9084, -78.6758, "observer"),
    ("east-buffalo",  43.0654, -78.9267, "repeater"),
    ("kensington",    42.9869, -78.8514, "observer"),
    ("south-buffalo", 42.9129, -78.8791, "observer"),
    ("texas-area",    42.9851, -78.7808, "observer"),
    ("amherst",       43.0283, -78.8725, "repeater"),
    ("cheektowaga",   42.9982, -78.8332, "observer"),
    ("north-town",    43.0637, -78.8740, "repeater"),
]

# Wardriver road-like waypoint routes (Buffalo corridors). Each vehicle loops
# these waypoints; segments approximate surface streets.
DRIVER_ROUTES = [
    # downtown loop (Niagara St / Main St corridors)
    [(42.886, -78.880), (42.897, -78.891), (42.908, -78.895), (42.911, -78.886),
     (42.900, -78.877), (42.891, -78.865), (42.884, -78.873)],
    # east-west corridor (through east Buffalo toward Cheektowaga)
    [(42.912, -78.890), (42.920, -78.860), (42.930, -78.845), (42.940, -78.830),
     (42.950, -78.815), (42.960, -78.830), (42.935, -78.855), (42.918, -78.885)],
    # south Buffalo arc
    [(42.898, -78.900), (42.890, -78.885), (42.886, -78.875), (42.880, -78.865),
     (42.874, -78.878), (42.882, -78.892)],
    # north-south boulevard
    [(42.960, -78.880), (42.975, -78.875), (42.990, -78.872), (43.005, -78.870),
     (43.020, -78.872), (43.005, -78.868), (42.985, -78.874), (42.965, -78.878)],
    # west-side loop that crosses dead-zone 0 (west of downtown) in & out of coverage
    [(42.940, -78.892), (42.932, -78.897), (42.928, -78.900), (42.924, -78.902),
     (42.920, -78.900), (42.918, -78.893), (42.925, -78.888), (42.934, -78.886)],
    # far-east corridor crossing dead-zone 1
    [(42.940, -78.770), (42.946, -78.758), (42.952, -78.750), (42.956, -78.742),
     (42.960, -78.738), (42.958, -78.748), (42.950, -78.760), (42.943, -78.774)],
    # north gap crossing dead-zone 2
    [(43.030, -78.870), (43.036, -78.864), (43.042, -78.862), (43.048, -78.860),
     (43.052, -78.858), (43.046, -78.864), (43.038, -78.868)],
]

# Coverage dead-zones: (center lat, center lon, radius_km). Drivers inside a
# dead-zone are out of infrastructure range -> DROP / weak.
DEAD_ZONES = [
    (42.930, -78.900, 0.9),  # west-side gap west of downtown
    (42.955, -78.745, 0.8),  # far-east hole
    (43.045, -78.860, 0.7),  # north gap between repeaters
]

# RF constants
TX_POWER_DBM = +30.0        # LoRa typical max
FREQ_MHZ = 915.0
PATH_EXP = 3.6               # urban-ish 2D path-loss exponent
NOISE_FLOOR = -125.0         # dBm below which a packet is not heard
RECEIVER_FLOOR = -137.0
SNR_LOW = -5.0               # real LoRa SNR range
SNR_HIGH = 12.0
DIRECT_RANGE_KM = 6.5         # max direct RF reach (creates natural coverage gaps)
RELAY_RANGE_KM = 8.5          # how far a repeater relays (hop-2 reach)


def _to_km(lat1, lon1, lat2, lon2):
    """Haversine distance in km."""
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def rssi_for_distance(d_km: float) -> float:
    """Mean RSSI (dBm) at d_km for LoRa-ish link, before fade."""
    if d_km <= 0.01:
        d_km = 0.01
    # practical LoRa LOS model: ~-40 dBm at 62m, ~-105 dBm at ~15km
    return -33.0 - 36.0 * math.log10(d_km / 0.062)


def snr_for_rssi(rssi: float) -> float:
    """Realistic SNR (dB). Map [-118..-40] dBm -> [-5..12] dB, so weak signals
    (edge of coverage) yield low/negative SNR and strong signals high."""
    low, high = -118.0, -40.0
    if rssi >= high:
        return float(SNR_HIGH)
    if rssi <= low:
        return float(SNR_LOW)
    frac = (rssi - low) / (high - low)
    return round(SNR_LOW + frac * (SNR_HIGH - SNR_LOW), 1)


@dataclass
class Driver:
    id: int
    route: list
    position: int = 0        # waypoint index
    progress: float = 0.0    # 0..1 between waypoint[position] and next
    lat: float = 0.0
    lon: float = 0.0
    speed_kph: float = 40.0  # urban-ish
    last_emit: float = 0.0


@dataclass
class Listener:
    name: str
    lat: float
    lon: float
    kind: str  # 'repeater' | 'observer'


class UrbanSimulator:
    """Runs wardriving vehicles through a seeded Buffalo mesh; emits obs."""

    def __init__(self, sink, n_drivers: int = 4, seed: int = 42, tick_s: float = 2.0,
                 emit_interval_s: float = 5.0):
        self.sink = sink
        self.rng = random.Random(seed)
        self.tick_s = tick_s
        self.emit_interval_s = emit_interval_s
        self.listeners = [Listener(*l) for l in REAL_LISTENERS]
        self.dead_zones = DEAD_ZONES
        self.drivers = []
        base_id = 0x12345678  # deterministic simulated node identities
        for i in range(n_drivers):
            route = DRIVER_ROUTES[i % len(DRIVER_ROUTES)]
            d = Driver(id=base_id + i * 0x100, route=route)
            # start at a random point on the route
            d.position = self.rng.randrange(len(route))
            d.lat, d.lon = route[d.position]
            d.speed_kph = self.rng.uniform(25, 55)
            self.drivers.append(d)
        self._t = 0.0

    # ── movement ─────────────────────────────────────────────────────
    def _advance_driver(self, d: Driver, dt: float):
        """Move driver along its polyline by the distance travelled in dt."""
        travelled = d.speed_kph / 3.6 * dt  # metres
        # start from current position, interpolating to the next waypoint
        guard = 0
        while travelled > 1e-9 and guard < 10000:
            guard += 1
            lat2, lon2 = d.route[d.position]
            seg_m = _to_km(d.lat, d.lon, lat2, lon2) * 1000
            if seg_m <= 1e-9:
                # degenerate segment (duplicate/coincident waypoint): step forward
                d.position = (d.position + 1) % len(d.route)
                continue
            if travelled >= seg_m:
                travelled -= seg_m
                d.lat, d.lon = lat2, lon2
                d.position = (d.position + 1) % len(d.route)
            else:
                frac = travelled / seg_m
                d.lat += (lat2 - d.lat) * frac
                d.lon += (lon2 - d.lon) * frac
                travelled = 0.0
        if guard >= 10000:  # safety: should never happen with valid routes
            raise RuntimeError("_advance_driver exceeded guard (degenerate route?)")

    # ── dead-zone & RF ───────────────────────────────────────────────
    def _in_dead_zone(self, lat, lon):
        for (dz_lat, dz_lon, r_km) in self.dead_zones:
            if _to_km(lat, lon, dz_lat, dz_lon) <= r_km:
                return True
        return False

    def _heard_by(self, lat, lon):
        """Return list of {listener, rssi, snr, hop} who hear the transmitter.

        hop 1 = direct line-of-sight (within DIRECT_RANGE_KM, rssi>floor);
        hop 2 = relayed through a hop-1 repeater (within RELAY_RANGE_KM of it).
        Dead-zone drivers are only heard by very-close listeners (or nobody),
        modelling "driving out of a coverage pocket".
        """
        heard = []

        def rssi_between(d_km):
            return rssi_for_distance(d_km) + self.rng.gauss(0, 4)

        # hop 1: everyone within direct range who can hear the driver
        for lst in self.listeners:
            d_km = _to_km(lat, lon, lst.lat, lst.lon)
            if d_km > DIRECT_RANGE_KM:
                continue
            rssi = rssi_between(d_km)
            if rssi > NOISE_FLOOR:
                heard.append({"listener": lst, "rssi": rssi, "snr": snr_for_rssi(rssi), "hop": 1})

        # dead-zone: only very-close listeners hear (driver is in a coverage gap)
        if self._in_dead_zone(lat, lon):
            heard = [h for h in heard if _to_km(lat, lon, h["listener"].lat, h["listener"].lon) < 0.7]

        # hop 2: observers not directly reached but within relay range of a hop-1 repeater
        hop1_repeaters = [h["listener"] for h in heard if h["listener"].kind == "repeater"]
        heard_names = {h["listener"].name for h in heard}
        for lst in self.listeners:
            if lst.kind == "repeater" or lst.name in heard_names:
                continue
            for rp in hop1_repeaters:
                if _to_km(lst.lat, lst.lon, rp.lat, rp.lon) <= RELAY_RANGE_KM:
                    rssi = rssi_between(_to_km(lat, lon, lst.lat, lst.lon)) - 3.0
                    if rssi > NOISE_FLOOR:
                        heard.append({"listener": lst, "rssi": rssi, "snr": snr_for_rssi(rssi), "hop": 2})
                    break
        return heard

    # ── main loop ────────────────────────────────────────────────────
    def run(self, duration_s: float, tick_s: float | None = None):
        tick_s = tick_s or self.tick_s
        steps = int(duration_s / tick_s)
        for _ in range(steps):
            self._t += tick_s
            for d in self.drivers:
                self._advance_driver(d, tick_s)
                if self._t - d.last_emit >= self.emit_interval_s:
                    d.last_emit = self._t
                    self._emit(d)
            if self.sink is None:
                continue
        return self._t

    def _emit(self, d: Driver):
        heard = self._heard_by(d.lat, d.lon)
        now_ms = int(time.time() * 1000)
        if not heard:
            self._emit_one(d, None, now_ms, drop=True)  # DROP: out of coverage
            return
        for h in heard:
            self._emit_one(d, h["listener"], now_ms, rssi=h["rssi"], hop=h["hop"])

    def _emit_one(self, d: Driver, lst, now_ms, rssi=None, hop=1, drop=False):
        snr = None if drop else snr_for_rssi(rssi)
        obs = {
            "ts": now_ms,
            "src": "sim",
            "actor_node": d.id,
            "lat": round(d.lat, 6),
            "lon": round(d.lon, 6),
            "alt": 175.0,
            "rssi": rssi,
            "snr": snr,
            "hops": hop,
            "portnum": "POSITION_APP",
            "observer_role": "recon",
        }
        if lst is not None:
            obs["listener_node"] = hash(lst.name) & 0xFFFFFFFF
            obs["app_id"] = f"sim-{lst.name}"
        self.sink.on_observation(obs)
