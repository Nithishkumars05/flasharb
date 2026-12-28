"""Risk controls: revert kill-switch, gas-bank breaker, stablecoin depeg pause, spread sanity breaker."""
from __future__ import annotations

import json
import statistics
import time
from collections import defaultdict, deque

from . import config as C

KILL_FLAG = C.LOGS / "KILLED.flag"
GAS_BANK_FILE = C.LOGS / "gas_bank.json"
KILL_EXIT_CODE = 42


class Risk:
    def __init__(self):
        self.consecutive_reverts = 0
        self.wins = 0
        self.stable_paused = False
        self.gap_history: dict[str, deque] = defaultdict(lambda: deque(maxlen=300))
        if KILL_FLAG.exists():
            print(f"Kill switch is set ({KILL_FLAG.read_text().strip()}). "
                  "Investigate logs/, then delete logs/KILLED.flag to run again.")
            raise SystemExit(KILL_EXIT_CODE)

    # ---------------------------------------------------------- kill switch
    def record_result(self, success: bool) -> None:
        if success:
            self.consecutive_reverts = 0
            self.wins += 1
            return
        self.consecutive_reverts += 1
        if self.consecutive_reverts >= C.KILL_SWITCH_REVERTS:
            self.kill(f"{self.consecutive_reverts} consecutive reverted transactions")

    def kill(self, reason: str) -> None:
        KILL_FLAG.write_text(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {reason}\n")
        print(f"KILL SWITCH: {reason}")
        raise SystemExit(KILL_EXIT_CODE)  # systemd is told not to restart on this code

    # ---------------------------------------------------------- gas bank
    def check_gas_bank(self, balance_wei: int) -> None:
        """Start balance is persisted, so restarting the bot does not reset the breaker.
        Delete logs/gas_bank.json only after topping up the gas wallet on purpose."""
        if GAS_BANK_FILE.exists():
            start = json.loads(GAS_BANK_FILE.read_text())["start_wei"]
        else:
            start = balance_wei
            GAS_BANK_FILE.write_text(json.dumps({"start_wei": start, "since": time.time()}))
        if start <= 0:
            return
        burned = (start - balance_wei) / start
        if burned >= C.GAS_BANK_HARD_LIMIT:
            self.kill(f"gas bank {burned:.0%} spent (hard limit)")
        if burned >= C.GAS_BANK_BURN_LIMIT and self.wins == 0:
            self.kill(f"gas bank {burned:.0%} spent with zero wins")

    # ---------------------------------------------------------- depeg
    def update_depeg(self, usdt_per_usdc: float | None) -> None:
        if usdt_per_usdc is None:
            return
        off = abs(usdt_per_usdc - 1.0)
        was = self.stable_paused
        self.stable_paused = off > C.DEPEG_THRESHOLD
        if self.stable_paused != was:
            state = "PAUSED" if self.stable_paused else "resumed"
            print(f"[depeg] USDT/USDC = {usdt_per_usdc:.4f} -> stablecoin routes {state}")

    def route_allowed(self, base: str) -> bool:
        return not (self.stable_paused and base in C.STABLES)

    # ---------------------------------------------------------- spread sanity
    def sane_gap(self, key: str, gap: float) -> bool:
        hist = self.gap_history[key]
        hist.append(gap)
        if gap > C.ABS_MAX_GAP:
            return False
        if len(hist) < 30:
            return True
        med = statistics.median(hist)
        return gap <= max(med, 0.002) * C.SPREAD_SANITY_MULT
