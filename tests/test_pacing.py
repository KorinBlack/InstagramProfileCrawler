"""Tests for the human-like pacing: no real waiting, a fake clock advances when the pacer sleeps."""

import random
import statistics

from src.instagram.pacing import PRESETS, Pacer


class FakeTime:
    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def sleep(self, s):
        self.sleeps.append(s)
        self.now += s

    def clock(self):
        return self.now


def make(pace, min_delay=1.0, seed=1, stop=lambda: False):
    t = FakeTime()
    logs = []
    pacer = Pacer(pace, min_delay, log=logs.append, should_stop=stop, rng=random.Random(seed),
                  sleep=t.sleep, clock=t.clock)
    return pacer, t, logs


def gaps_between_calls(pacer, t, n):
    stamps = []
    for _ in range(n):
        pacer.before_call()
        stamps.append(t.now)
    return [b - a for a, b in zip(stamps, stamps[1:], strict=False)]


def test_rapido_is_the_old_fixed_rhythm():
    pacer, t, logs = make("rapido", min_delay=2.0)
    gaps = gaps_between_calls(pacer, t, 200)
    assert all(1.4 - 1e-9 <= g <= 2.6 + 1e-9 for g in gaps)
    pacer.between_profiles()
    assert not logs


def test_umano_is_irregular_never_below_the_minimum():
    pacer, t, logs = make("umano", min_delay=1.0)
    gaps = gaps_between_calls(pacer, t, 400)
    assert min(gaps) >= 1.0 - 1e-9
    assert 2.0 < statistics.median(gaps) < 4.5           # a few seconds, like scrolling
    assert statistics.pstdev(gaps) > 1.0                  # not a metronome
    assert any(g > 15 for g in gaps)                      # some distractions / breaks


def test_umano_takes_a_break_every_few_dozen_calls():
    pacer, t, logs = make("umano")
    gaps_between_calls(pacer, t, 120)
    breaks = [m for m in logs if "dopo" in m and "richieste" in m]
    assert 2 <= len(breaks) <= 5
    lo, hi = PRESETS["umano"]["break_every"]
    assert all(lo <= int(m.split("dopo ")[1].split()[0]) <= hi for m in breaks)


def test_pause_between_profiles():
    pacer, t, logs = make("prudente")
    start = t.now
    pacer.between_profiles()
    lo, hi = PRESETS["prudente"]["profile_s"]
    assert lo <= t.now - start <= hi
    assert logs and "prossimo profilo" in logs[0]


def test_sleep_stops_quickly_when_asked():
    stop = {"now": False}
    pacer, t, _ = make("umano", stop=lambda: stop["now"])

    def sleep_and_stop(s):
        t.sleep(s)
        stop["now"] = True

    pacer._sleep = sleep_and_stop
    pacer.sleep(300)
    assert sum(t.sleeps) <= 1.0
