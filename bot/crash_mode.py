"""Crash mode (v10): the bot plays more boldly only during a sudden crash, which is where it has an edge.

In plain words:
  * Normal days: the usual limits (Rs 1,600 lost per day, pause after 15 losses in a row, keep 0.002 ETH in the wallet).
  * Crash mode turns ON when ETH falls 5% or more within 30 minutes (settings below), and stays on for 2 hours
    (extended while the fall continues). While it is on:
      - the daily loss budget is lifted to Rs 5,000, so the real limits are the fuel in the wallet and the
        overall stop (-Rs 1,700, unchanged): together that lets the bot use up to ~100% of its fuel;
      - the wallet floor drops from 0.002 to 0.0005 ETH (more of the fuel can be used);
      - EARLY STOP: if the first 15 attempts in the crash win nothing, crash mode switches off at once and the normal
        limits return (the normal 15-losses pause then applies). No wins after 15 tries means our odds are low.
      - once at least one attempt has won, the bot may keep going up to 30 losses in a row.
  * The overall stop (-Rs 1,700 net) never changes: it is the hard money brake.
Pure Python, no network: unit-tested in crash_mode_test.py.
"""
import os
import time
from collections import deque


def _env(name, default, cast=float):
    v = os.environ.get(name)
    try:
        return cast(v) if v not in (None, "") else default
    except ValueError:
        return default


CRASH_DROP_PCT = _env("V2_CRASH_DROP_PCT", 5.0)            # ETH fall that switches crash mode on ...
CRASH_WINDOW_MIN = _env("V2_CRASH_WINDOW_MIN", 30.0)       # ... within this many minutes
CRASH_HOLD_MIN = _env("V2_CRASH_HOLD_MIN", 120.0)          # how long it stays on (extended while ETH keeps falling)
CRASH_DAY_BUDGET_INR = _env("V2_CRASH_DAY_BUDGET_INR", 5000.0)
CRASH_EARLY_STOP = _env("V2_CRASH_EARLY_STOP", 15, int)    # tries without a single win -> crash mode off
CRASH_MAX_STREAK = _env("V2_CRASH_MAX_STREAK", 30, int)    # losses in a row allowed once crash mode has won once
CRASH_WALLET_FLOOR_ETH = _env("V2_CRASH_WALLET_FLOOR_ETH", 0.0005)
CRASH_ON = _env("V2_CRASH_MODE", 1, int)                   # 0 = never switch on


class Crash:
    def __init__(self):
        self.hist: deque = deque()          # (time, ETH price in USD)
        self.on_until = 0.0
        self.quiet_until = 0.0              # after an early stop, don't re-trigger on the same crash
        self.t_on = 0.0
        self.peak = 0.0
        self.tries = self.wins = 0
        self.last_drop = 0.0
        self.times_on = 0

    def active(self, t: float | None = None) -> bool:
        return (t or time.time()) < self.on_until

    def note(self, eth_usd: float, t: float | None = None) -> str | None:
        """Feed every fresh ETH price. Returns a message when crash mode switches on, else None."""
        t = t or time.time()
        if not CRASH_ON or not eth_usd or eth_usd <= 0:
            return None
        self.hist.append((t, eth_usd))
        cutoff = t - CRASH_WINDOW_MIN * 60
        while self.hist and self.hist[0][0] < cutoff:
            self.hist.popleft()
        if len(self.hist) > 5000:           # thin out very busy periods (keep every other sample)
            self.hist = deque(list(self.hist)[::2])
        peak = max(p for _, p in self.hist)
        drop = (1 - eth_usd / peak) * 100
        self.last_drop = drop
        if drop < CRASH_DROP_PCT:
            return None
        if self.active(t):
            self.on_until = max(self.on_until, t + CRASH_HOLD_MIN * 60)   # still falling: keep it on
            return None
        if t < self.quiet_until:
            return None
        self.on_until, self.t_on, self.peak = t + CRASH_HOLD_MIN * 60, t, peak
        self.tries = self.wins = 0
        self.times_on += 1
        return (f"CRASH MODE ON: ETH fell {drop:.1f}% in under {CRASH_WINDOW_MIN:.0f} min (${peak:,.0f} -> ${eth_usd:,.0f}). "
                f"For {CRASH_HOLD_MIN:.0f} min: daily budget Rs {CRASH_DAY_BUDGET_INR:,.0f}, wallet floor "
                f"{CRASH_WALLET_FLOOR_ETH} ETH, early stop after {CRASH_EARLY_STOP} tries with no win.")

    def result(self, won: bool, t: float | None = None) -> str | None:
        """Call after every settled trade while crash mode is on. Returns a message if crash mode switches off."""
        t = t or time.time()
        if not self.active(t):
            return None
        self.tries += 1
        if won:
            self.wins += 1
            return None
        if self.wins == 0 and self.tries >= CRASH_EARLY_STOP:
            self.on_until = 0.0
            self.quiet_until = t + CRASH_HOLD_MIN * 60
            return (f"CRASH MODE OFF (early stop): {self.tries} tries in this crash and no win, so our odds look low. "
                    f"Normal limits are back.")
        return None

    def streak_cap(self, normal: int) -> int:
        if not self.active():
            return normal
        return CRASH_MAX_STREAK if self.wins else min(normal, CRASH_EARLY_STOP)

    def day_budget(self, normal: float) -> float:
        return max(normal, CRASH_DAY_BUDGET_INR) if self.active() else normal

    def wallet_floor(self, normal: float) -> float:
        return min(normal, CRASH_WALLET_FLOOR_ETH) if self.active() else normal

    def status(self) -> str:
        if not CRASH_ON:
            return "crash mode disabled"
        if self.active():
            left = (self.on_until - time.time()) / 60
            return f"CRASH MODE ON ({self.tries} tries, {self.wins} wins, {left:.0f} min left)"
        return (f"crash mode off (ETH -{self.last_drop:.1f}% from its 30-min high)" if self.last_drop > 0.05
                else "crash mode off (ETH at its 30-min high)")
