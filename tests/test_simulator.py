# Copyright (C) 2026 Upstate Information Systems, LLC (hello@upstateinformationsystems.com)
# GPL-3.0-or-later. SPDX-License-Identifier: GPL-3.0-or-later
"""Urban simulator tests: coverage pockets, hop counts, RF realism, determinism."""
import threading


class Collect:
    def __init__(self):
        self.obs = []
    def on_observation(self, o):
        self.obs.append(o)


def make_sim(n_drivers=7, seed=42, dur=60):
    from wardriving.simulator import UrbanSimulator
    sink = Collect()
    sim = UrbanSimulator(sink, n_drivers=n_drivers, seed=seed, tick_s=2.0, emit_interval_s=5.0)
    sim.run(dur, tick_s=2.0)
    return sim, sink.obs


def test_sim_emits_observations():
    _, obs = make_sim()
    assert len(obs) > 10
    # all data tagged as sim
    assert all(o["src"] == "sim" for o in obs)
    assert len({o["actor_node"] for o in obs}) >= 4


def test_sim_has_coverage_pockets_drops():
    _, obs = make_sim()
    drops = [o for o in obs if o.get("rssi") is None]
    assert len(drops) > 0, "simulator never produced a DROP — dead zones not being crossed"
    assert len(obs) > len(drops)  # also plenty heard


def test_sim_has_hop_counts():
    _, obs = make_sim()
    hops = {o.get("hops") for o in obs if o.get("hops")}
    assert hops <= {1, 2}
    assert 1 in hops


def test_sim_rf_realistic():
    _, obs = make_sim()
    rssis = [o["rssi"] for o in obs if o.get("rssi") is not None]
    snrs = [o["snr"] for o in obs if o.get("snr") is not None]
    assert rssis
    assert min(rssis) <= -60  # reaches low/edge-of-coverage signals
    assert max(rssis) >= -45  # has strong close signals
    assert min(snrs) <= 0     # has weak/negative SNR at far edge
    assert max(snrs) > 5      # has strong SNR up close


def test_sim_deterministic():
    a = list(make_sim(seed=42)[1])
    b = list(make_sim(seed=42)[1])
    key = lambda obs: tuple((o["actor_node"], round(o["lat"], 4), round(o["lon"], 4),
                             o.get("hops"), o.get("rssi")) for o in obs)
    assert key(a) == key(b)


def test_build_ingest_sim_urban():
    from wardriving.ingest import UrbanSimIngest, build_ingest
    stop = threading.Event()
    ing = build_ingest("sim-urban", Collect(), "/dev/null", stop)
    assert isinstance(ing, UrbanSimIngest)
