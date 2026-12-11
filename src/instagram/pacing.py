"""
Human-like pacing for the Instagram client.

Rate limits are not the only thing Instagram looks at: a steady call every 1.5 s for minutes,
with no pause and no variation, is not how a person scrolls a profile. A pace preset decides:

- how long to "look" at a page before the next call (log-normal: mostly a few seconds, sometimes more);
- rare "distractions" (a longer pause in the middle of a profile);
- a break every few dozen calls;
- a pause between one profile and the next;
- how many images are downloaded at once from the CDN, and the gap between downloads.

`rate_limit_delay` stays the minimum gap between two calls; with "rapido" it is the whole rule,
as before (±30%).
"""

import math
import random
import time
from typing import Callable, Dict, Optional, Tuple

Range = Tuple[float, float]

PRESETS: Dict[str, Dict] = {
    # The previous behaviour: fixed gap with ±30% jitter, no breaks, 4 parallel downloads
    "rapido": {"think": 0.0, "think_sigma": 0.0, "distraction": 0.0, "distraction_s": (0, 0),
               "break_every": (0, 0), "break_s": (0, 0), "profile_s": (0, 0),
               "download_workers": 4, "download_gap": (0, 0)},
    "umano": {"think": 3.0, "think_sigma": 0.6, "distraction": 0.04, "distraction_s": (15, 60),
              "break_every": (25, 45), "break_s": (60, 180), "profile_s": (20, 90),
              "download_workers": 2, "download_gap": (0.3, 1.2)},
    "prudente": {"think": 6.0, "think_sigma": 0.6, "distraction": 0.06, "distraction_s": (30, 120),
                 "break_every": (15, 30), "break_s": (180, 480), "profile_s": (60, 240),
                 "download_workers": 1, "download_gap": (0.8, 2.5)},
}
DEFAULT_PACE = "umano"


def preset(name: str) -> Dict:
    return PRESETS.get(name or DEFAULT_PACE, PRESETS[DEFAULT_PACE])


class Pacer:
    """Decides and performs the waits; every wait can be interrupted by should_stop."""

    def __init__(self, pace: str = DEFAULT_PACE, min_delay: float = 1.0,
                 log: Callable[[str], None] = print, should_stop: Callable[[], bool] = lambda: False,
                 rng: Optional[random.Random] = None, sleep: Optional[Callable[[float], None]] = None,
                 clock: Optional[Callable[[], float]] = None):
        self.name = pace if pace in PRESETS else DEFAULT_PACE
        self.p = PRESETS[self.name]
        self.min_delay = max(0.0, float(min_delay))
        self.log = log
        self.should_stop = should_stop
        self.rng = rng or random.Random()
        self._sleep = sleep or (lambda s: time.sleep(s))
        self._clock = clock or (lambda: time.monotonic())
        self._last_call = 0.0
        self._calls_since_break = 0
        self._next_break = self._draw_break()

    # ------------------------------------------------------------------ #

    def _uniform(self, r: Range) -> float:
        return self.rng.uniform(*r) if r[1] > 0 else 0.0

    def _draw_break(self) -> int:
        lo, hi = self.p["break_every"]
        return self.rng.randint(int(lo), int(hi)) if hi > 0 else 0

    def sleep(self, seconds: float) -> None:
        """Sleep in steps of at most a second, so that a stop request is honoured quickly."""
        remaining = max(0.0, seconds)
        while remaining > 0 and not self.should_stop():
            step = min(1.0, remaining)
            self._sleep(step)
            remaining -= step

    def call_gap(self) -> Tuple[float, str]:
        """Gap before the next API call and, for long ones, why (for the log)."""
        if not self.p["think"]:
            return self.min_delay * self.rng.uniform(0.7, 1.3), ""
        gap = max(self.min_delay, self.rng.lognormvariate(math.log(self.p["think"]), self.p["think_sigma"]))
        if self.rng.random() < self.p["distraction"]:
            return gap + self._uniform(self.p["distraction_s"]), "distrazione"
        return gap, ""

    # ------------------------------------------------------------------ #

    def before_call(self) -> None:
        """Call right before every API request."""
        if self._next_break and self._calls_since_break >= self._next_break:
            pause = self._uniform(self.p["break_s"])
            self.log(f"☕ Pausa di {pause:.0f}s dopo {self._calls_since_break} richieste")
            self.sleep(pause)
            self._calls_since_break = 0
            self._next_break = self._draw_break()
        gap, why = self.call_gap()
        wait = gap - (self._clock() - self._last_call)
        if why and wait > 10:
            self.log(f"☕ Pausa di {wait:.0f}s ({why})")
        if wait > 0:
            self.sleep(wait)
        self._last_call = self._clock()
        self._calls_since_break += 1

    def between_profiles(self) -> None:
        pause = self._uniform(self.p["profile_s"])
        if pause:
            self.log(f"☕ Pausa di {pause:.0f}s prima del prossimo profilo")
            self.sleep(pause)
