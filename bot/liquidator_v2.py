"""Live bot for LiquidatorV2 on Base (Aave V3 liquidations, Morpho 0% flash loans).

    python -m bot.liquidator_v2 --mode shadow          # finds and simulates, sends nothing (no key needed)
    python -m bot.liquidator_v2 --mode live            # sends real transactions with the executor key

What it does, in order, every loop (default every 0.3 s):
  1. Reads every Aave price in ONE call. If any price moved, it re-checks the accounts that price can affect at once.
     Otherwise it re-checks accounts on a schedule: hot (HF < 1.05) every 2 s, warm (HF < 1.25) every 10 s,
     everything else that owes >= $20 every 5 min. New borrowers are picked up from Aave's Borrow events.
  2. For an account below HF 1.0 it picks the biggest debt and the biggest collateral, then simulates
     LiquidatorV2.liquidate() for: full / half cover x Uniswap single pools (0.01/0.05/0.3/1%) and two-hop via WETH.
  3. Keeps the best route only if, after 31.2% tax and the fee, at least $3 is left (MIN_NET_USD).
  4. Money limits (the Rs 4,000 plan), all persisted in logs/v2_state.json so a restart doesn't reset them:
       bid = 10% of the simulated profit, never more than Rs 200 per attempt
       at most Rs 1,000 a day lost on failed attempts
       permanent stop if the overall result reaches -Rs 2,000 (logs/KILLED.flag)
       pause after 15 losses in a row; stop sending below 0.002 ETH in the executor
  5. Asks the contract to refill the executor's gas from each win (<= 15% of the win; contract caps at 20%).

Input files (run from ~/flasharb-bsc):
  out/LiquidatorV2.sol/LiquidatorV2.json   (forge build)
  gate-base-24h/positions.json             (position_cache.py)  - optional but strongly recommended
.env keys: BASE_RPC_URL (reads), BASE_SEND_RPC_URL (optional, sends), LIQUIDATOR_V2_ADDRESS, EXECUTOR_PRIVATE_KEY
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from eth_account import Account
from web3 import Web3

from . import chain, config as C, ledger
from .chain import cs, dec_words, enc
from .chain import multicall as _mc1
from .crash_mode import Crash   # v10 crash mode (after config, so .env is loaded)


async def multicall(w3, calls, block="latest"):
    """Multicall3 in chunks of 150, sent in parallel (the plain helper sends them one after another)."""
    chunks = [calls[i:i + 150] for i in range(0, len(calls), 150)] or [[]]
    parts = await asyncio.gather(*(_mc1(w3, c, block) for c in chunks))
    return [x for part in parts for x in part]

IST = timezone(timedelta(hours=5, minutes=30))
CFG = C.L2["base"]
WETH = cs("0x4200000000000000000000000000000000000006")
BORROW_TOPIC = Web3.keccak(text="Borrow(address,address,address,uint256,uint8,uint256,uint16)")
LIQUIDATED_TOPIC = Web3.keccak(text="Liquidated(address,address,address,uint256,uint256)")
SHADOW_V2 = cs("0x00000000000000000000000000000000F1A5A4B2")
SHADOW_EXEC = cs("0x00000000000000000000000000000000E8EC0001")
UNI_FEES = [100, 500, 3000, 10000]
SRC_MORPHO, SRC_AAVE = 0, 1
R_SINGLE, R_PATH, R_AERO = 0, 1, 2
AERO_ROUTER = cs("0xBE6D8f0d05cC4be24d5167a3eF062215bE6D18a5")    # Aerodrome Slipstream SwapRouter (Basescan label)
AERO_FACTORY = cs("0x5e7BB104d84c7CB9B682AaC2F3d509f5F406809A")   # its factory (router constructor argument)
AERO_SPACINGS = [1, 50, 100, 200, 2000]
PREP_HF = C.env("V2_PREP_HF", 1.06, float)          # pre-build trades for accounts below this health factor
PREP_MAX = C.env("V2_PREP_MAX", 400, int)    # at most this many accounts
PREP_EVERY = C.env("V2_PREP_EVERY", 8.0, float)     # refresh every N seconds (gentle on free nodes)
PREP_MAX_AGE = 20.0                        # older than this -> read live instead
RACE_HF = C.env("V2_RACE_HF", 1.06, float)          # race path re-checks only accounts below this on a price push
DUST_USD = 1000.0                                                 # Aave 3.3: can't leave < $1,000 of debt or collateral behind


def env(name, default, cast=float):
    return C.env(name, default, cast)


# ---------------------------------------------------------------- the Rs 4,000 plan (override in .env)
FX = C.USD_INR
TAX = 0.312
BID_SHARE = env("V2_BID_SHARE", 0.10)
MAX_FEE_INR = env("V2_MAX_FEE_PER_ATTEMPT_INR", 200)
DAY_BUDGET_INR = env("V2_DAY_BUDGET_INR", 1000)
STOP_INR = env("V2_STOP_INR", 2000)
MIN_NET_USD = env("V2_MIN_NET_USD", 3.0)
MIN_DEBT_USD = env("V2_MIN_DEBT_USD", 20.0)
WALLET_FLOOR_ETH = env("V2_WALLET_FLOOR_ETH", 0.002)
MAX_LOSS_STREAK = env("V2_MAX_LOSS_STREAK", 15, int)
REFILL_SHARE = env("V2_REFILL_SHARE", 0.15)       # contract hard cap is 20%
GAS_WIN, GAS_LOSS, GAS_LIMIT = 700_000, 250_000, 2_000_000
MAX_IN_FLIGHT = env("V2_MAX_IN_FLIGHT", 2, int)    # two trades at once (Aave + Morpho often fire together in a crash)
L1_FEE_USD = 0.01                                  # Base's L1 data fee per tx, rough
MAX_PER_LOOP = env("V2_MAX_PER_LOOP", 900, int)   # accounts per slow-loop pass (free nodes limit requests)
CLOSE_FACTOR_HF, MAX_CF_BASE_USD = 0.95, 2000.0    # Aave 3.3: 100% close factor below HF 0.95 or under $2,000

STATE_FILE = C.LOGS / "v2_state.json"
KILL_FLAG = C.LOGS / "KILLED.flag"
NR_FILE = C.LOGS / "noroute.json"
SAFETY_READ = C.env("V2_SAFETY_READ", 1, int)   # 1: full safety-net check on read nodes, saving the Alchemy quota
EVENTS = C.LOGS / "v2_events.jsonl"


PUBLIC_RPCS = ["https://base-rpc.publicnode.com", "https://mainnet.base.org", "https://base.llamarpc.com",
               "https://base.drpc.org"]
LOG_RPC = "https://base-rpc.publicnode.com"
SEND_RPC = "https://mainnet.base.org"          # Base's own endpoint passes transactions straight to the sequencer


def fast_connect(url: str):
    """No automatic retries with back-off (they freeze the loop for seconds); the loop moves on instead."""
    from web3 import AsyncWeb3
    try:
        prov = AsyncWeb3.AsyncHTTPProvider(url, request_kwargs={"timeout": 6}, exception_retry_configuration=None)
    except TypeError:
        prov = AsyncWeb3.AsyncHTTPProvider(url, request_kwargs={"timeout": 6})
    w = AsyncWeb3(prov)
    # web3's "validation" step asks the node for its chain id before EVERY request: one extra round trip each time.
    # We already check the chain once at start-up and sign with chainId 8453, so it's safe to drop.
    for name in ("validation", "ens_name_to_address"):
        try:
            w.middleware_onion.remove(name)
        except Exception:
            pass
    return w


def now_ist() -> datetime:
    return datetime.now(IST)


def log_event(**rec):
    rec.setdefault("ts", now_ist().strftime("%Y-%m-%d %H:%M:%S"))
    with EVENTS.open("a") as f:
        f.write(json.dumps(rec, default=str) + "\n")


# ---------------------------------------------------------------- money limits (pure, unit-tested)
class Money:
    """Tracks the plan's limits. All amounts in rupees. Persisted so restarts never reset a limit."""

    def __init__(self, path: Path = STATE_FILE):
        self.path = path
        s = json.loads(path.read_text()) if path.exists() else {}
        self.day = s.get("day", "")
        self.day_lost = s.get("day_lost", 0.0)
        self.total_net = s.get("total_net", 0.0)      # after tax, minus all fees
        self.wins = s.get("wins", 0)
        self.losses = s.get("losses", 0)
        self.streak = s.get("streak", 0)

    def save(self):
        self.path.write_text(json.dumps({"day": self.day, "day_lost": round(self.day_lost, 2),
                                         "total_net": round(self.total_net, 2), "wins": self.wins,
                                         "losses": self.losses, "streak": self.streak}))

    def roll_day(self, today: str):
        if today != self.day:
            self.day, self.day_lost = today, 0.0
            if self.streak >= MAX_LOSS_STREAK:       # a new day lifts the loss-streak pause
                self.streak = 0
            self.save()

    def may_send(self, fee_loss_inr: float, budget: float | None = None, streak_cap: int | None = None) -> str | None:
        """None = allowed, else the reason it is not. budget / streak_cap: crash mode may lift these (never the stop)."""
        budget = DAY_BUDGET_INR if budget is None else budget
        streak_cap = MAX_LOSS_STREAK if streak_cap is None else streak_cap
        if self.total_net - fee_loss_inr <= -STOP_INR:
            return "stop"                               # permanent
        if self.day_lost + fee_loss_inr > budget:
            return "day budget used"
        if self.streak >= streak_cap:
            return f"{self.streak} losses in a row (paused until tomorrow)"
        return None

    def record(self, won: bool, net_inr: float):
        if won:
            self.wins += 1
            self.streak = 0
        else:
            self.losses += 1
            self.streak += 1
            self.day_lost += -net_inr
        self.total_net += net_inr
        self.save()


def bid_for(profit_usd: float, eth_usd: float) -> tuple[int, float]:
    """Priority fee (wei per gas) and the fee in rupees if we win. 10% of the profit, capped at Rs 200."""
    fee_usd = min(BID_SHARE * max(profit_usd, 0), MAX_FEE_INR / FX)
    prio = int(fee_usd / eth_usd * 1e18 / GAS_WIN)
    return prio, fee_usd * FX


def cover_options(user_debt_raw: int, hf: float, total_debt_usd: float, total_coll_usd: float,
                  coll_cap_raw: int | None = None, extra: list[int] | None = None) -> list[int]:
    """Debt amounts to try. Aave 3.3 allows 100% below HF 0.95 or under $2,000, else 50%. Big repayments can lose to
    price slippage when the seized collateral is sold, so smaller slices are tried too. coll_cap_raw = the repayment
    that seizes all of this collateral (Aave refuses to leave dust behind)."""
    full = user_debt_raw
    opts = [full, full // 2, full // 4, full // 10, full // 20]
    if coll_cap_raw:
        opts += [min(full, coll_cap_raw), min(full, coll_cap_raw) // 2]
    opts += [o for o in (extra or []) if o and o < full]
    out = []
    for o in opts:
        if o > 0 and o not in out:
            out.append(o)
    return out


AAVE_ERRORS = ["MustNotLeaveDust", "CollateralCannotBeLiquidated", "HealthFactorNotBelowThreshold", "InvalidDebtToCover",
               "SpecifiedCurrencyNotBorrowedByUser", "LiquidationGracePeriodNotOver", "ReserveNotActive", "ReservePaused",
               "PriceOracleSentinelCheckFailed", "InsufficientLiquidity", "NotEnoughAvailableUserBalance",
               "CollateralCannotCoverNewBorrow", "UnderlyingBalanceZero", "ZeroAddressNotValid"]


def why(e: Exception) -> str:
    """Readable revert reason: our custom errors by name, Aave's string codes as 'Aave <code>'."""
    data = getattr(e, "data", None)
    if isinstance(data, dict):
        data = data.get("data")
    if isinstance(data, str) and data.startswith("0x08c379a0") and len(data) >= 138:
        try:
            n = int(data[74:138], 16)
            return "Aave " + bytes.fromhex(data[138:138 + 2 * n]).decode(errors="replace")
        except ValueError:
            pass
    if "no data" in str(e):
        return "revert (no reason; usually a swap pool missing or too thin)"
    return chain.revert_name(e)


def uni_path(tokens: list[str], fees: list[int]) -> bytes:
    out = bytes.fromhex(tokens[0][2:])
    for f, t in zip(fees, tokens[1:]):
        out += f.to_bytes(3, "big") + bytes.fromhex(t[2:])
    return out


# ---------------------------------------------------------------- the bot
class BotV2:
    def __init__(self, mode: str, rpc: str | None = None):
        self.mode = mode
        urls = [rpc] if rpc else [u.strip() for u in (C.env("BASE_READ_RPCS") or ",".join(PUBLIC_RPCS)).split(",") if u.strip()]
        self.pool = [fast_connect(u) for u in urls]
        self.pi = 0
        self.w3 = self.pool[0]
        self.w3_logs = fast_connect(LOG_RPC)              # public node that allows 2,000-block log ranges
        self.w3_send = fast_connect(C.env("BASE_SEND_RPC_URL") or SEND_RPC)
        # v9: extra endpoints that receive every transaction at the same moment (comma list); default: the first read node
        extra = [u.strip() for u in (C.env("V2_SEND_EXTRA") or (urls[0] if urls else "")).split(",") if u.strip()]
        self.send_extra = [fast_connect(u) for u in extra]
        fast = rpc or C.env("BASE_FAST_RPC") or C.env("BASE_ARCHIVE_RPC")
        self.fw3 = fast_connect(fast) if fast else self.w3       # low-latency endpoint for the race path only
        self.ws_url = C.env("BASE_WS_URL") or (fast.replace("https://", "wss://") if fast and "alchemy" in fast else None)
        self.head, self.base_fee, self.exec_bal, self.head_t = 0, 0, 0, 0.0
        self.route_memory: dict[tuple, tuple] = {}
        self.aero_pools: dict[tuple, list[int]] = {}            # (tokenA, tokenB) -> tick spacings that have a pool
        self.aero_on = True
        self.prepared: dict[str, dict] = {}
        self.prep_hist = False
        self.last_reasons: list[str] = []                                    # replay tests: allow pre-built data at past blocks
        self.flash_liq: dict[str, tuple] = {}
        self.prep_hits = 0
        self.prep_count = 0
        self.price_task = None
        self.fast_block = -1
        self.feeds: list[str] = []
        self.fast_runs = 0
        self.fw3_off_until, self.fallbacks = 0.0, 0          # race path: if the fast node refuses, use the public pool
        self.backoff = 1.0
        self.poll_moves = 0
        self.fast_ms: list[float] = []             # (collateral, debt) -> route that worked last time
        self.money = Money()
        self.crash = Crash()
        self.users: dict[str, dict] = {}          # user -> {"hf","debt","coll","next"}
        self.prices: dict[str, int] = {}
        self.seen: dict[str, float] = {}
        self.noroute: dict = {}                   # key -> (retry_after, failures): positions nobody can liquidate
        self.nr_saved = 0.0
        self.plan_sem = asyncio.Semaphore(3)      # positions that failed before: at most 3 planned at once
        try:                                      # remember parked positions across restarts (no burst after restart)
            for k, v in json.loads(NR_FILE.read_text()).items():
                p = k.split("|")
                self.noroute[("A", p[1]) if p[0] == "A" else ("M", (p[1], p[2]))] = tuple(v)
        except Exception:
            pass
        self.in_flight = 0                        # transactions sent and not yet settled (at most MAX_IN_FLIGHT)
        self.last_log_block = 0
        self.tok_extra: dict[str, int] = {}       # decimals of tokens Aave does not list (Morpho markets)
        self.tok_sym: dict[str, str] = {}
        self.ms = None                            # Morpho side (bot/morpho_side.py), on unless V2_MORPHO=0
        from .fast_gate import FastGate
        self.gate = FastGate(self, sys.modules[__name__])   # v9: in-memory estimate on every pushed price

    # ---------------------------------------------------------- setup
    async def setup(self):
        alive = []
        for w in self.pool:                              # keep only nodes that answer (some free nodes block cloud IPs)
            try:
                if await asyncio.wait_for(w.eth.chain_id, 5) == CFG["chain_id"]:
                    alive.append(w)
            except Exception:
                pass
        if not alive:
            raise SystemExit("No Base read node answered. Set BASE_READ_RPCS in .env (comma-separated URLs).")
        self.pool, self.pi, self.w3 = alive, 0, alive[0]
        print(f"  read nodes answering: {len(alive)}")
        if KILL_FLAG.exists():
            print(f"Stopped for good: {KILL_FLAG.read_text().strip()}  (delete logs/KILLED.flag only after deciding to continue)")
            raise SystemExit(3)
        art = chain.load_artifact("LiquidatorV2")
        chain.register_errors(art["abi"])
        chain.register_errors([{"type": "error", "name": n, "inputs": []} for n in AAVE_ERRORS])
        self.art = art
        pool = CFG["aave_pool"]
        res = await multicall(self.w3, [(pool, enc(self.w3, "getReservesList()")), (pool, enc(self.w3, "ADDRESSES_PROVIDER()"))])
        self.reserves = [cs(a) for a in self.w3.codec.decode(["address[]"], res[0])[0]]
        provider = chain.dec_addr(res[1])
        self.oracle = chain.dec_addr((await multicall(self.w3, [(provider, enc(self.w3, "getPriceOracle()"))]))[0])
        await self.load_reserves("latest")

        if self.mode == "shadow":
            self.c = self.w3.eth.contract(address=SHADOW_V2, abi=art["abi"])
            self.sender = SHADOW_EXEC
            self.override = self.shadow_override()
        else:
            addr, key = C.env("LIQUIDATOR_V2_ADDRESS"), C.env("EXECUTOR_PRIVATE_KEY")
            if not (addr and key):
                raise SystemExit("Live mode needs LIQUIDATOR_V2_ADDRESS and EXECUTOR_PRIVATE_KEY in .env")
            self.c = self.w3.eth.contract(address=cs(addr), abi=art["abi"])  # encoding only; calls go via self.w3
            self.acct = Account.from_key(key)
            self.sender = self.acct.address
            self.override = None
            if cs(await self.c.functions.aeroRouter().call()) != AERO_ROUTER:
                self.aero_on = False
                print(f"  Aerodrome routes OFF: from your MetaMask (owner), call setAeroRouter({AERO_ROUTER}) on the contract")
            on_chain = await self.c.functions.executor().call()
            if cs(on_chain) != self.sender:
                raise SystemExit(f"EXECUTOR_PRIVATE_KEY is {self.sender} but the contract's executor is {on_chain}")
            self.nonce = await self.w3.eth.get_transaction_count(self.sender, "pending")
        self.load_positions()
        if C.env("V2_MORPHO", 1, int):
            has_fn = any(i.get("name") == "liquidateMorpho" for i in art["abi"])
            sel = Web3.keccak(text="liquidateMorpho(((address,address,address,address,uint256),address,uint256,uint256,"
                                   "uint8,uint24,int24,bytes,uint256,uint256,uint256,uint256,uint24,uint256))")[:4].hex()
            code_ok = True
            if has_fn and self.mode == "live":
                code_ok = sel.removeprefix("0x") in (await self.w3.eth.get_code(self.c.address)).hex()
            if not has_fn:
                print("  Morpho OFF: out/LiquidatorV2.json has no liquidateMorpho (run forge build with the v2.1 contract)")
            elif not code_ok:
                print("  Morpho OFF: the deployed contract is the older version without liquidateMorpho")
            else:
                from .morpho_side import MorphoSide
                self.ms = MorphoSide(self, sys.modules[__name__])
                await self.ms.setup()
        head = await self.w3.eth.block_number
        self.log_block = head - int(C.env('V2_BORROW_LOOKBACK', 450_000, int))  # ~1 day of new borrowers, caught up 2,000 blocks a loop
        print(f"LiquidatorV2 bot | mode {self.mode} | {len(self.meta)} reserves | {len(self.users):,} accounts loaded | "
              f"executor {self.sender}\n  money so far: wins {self.money.wins}, losses {self.money.losses}, "
              f"overall Rs {self.money.total_net:,.0f} | limits: Rs {DAY_BUDGET_INR:,.0f}/day, stop at -Rs {STOP_INR:,.0f}, "
              f"bid {BID_SHARE:.0%} capped Rs {MAX_FEE_INR:,.0f}")

    async def load_reserves(self, block):
        pool = CFG["aave_pool"]
        calls = [(pool, enc(self.w3, "getReserveData(address)", ["address"], [a])) for a in self.reserves]
        r = await multicall(self.w3, calls, block)
        self.meta = {}
        for a, raw in zip(self.reserves, r):
            w = dec_words(raw, 11)
            if not w:
                continue
            conf = w[0]
            self.meta[a] = {"id": w[7], "aToken": cs(f"0x{w[8]:040x}"), "vDebt": cs(f"0x{w[10]:040x}"),
                            "bonus": ((conf >> 32) & 0xFFFF) / 1e4, "decimals": (conf >> 48) & 0xFF,
                            "lt": ((conf >> 16) & 0xFFFF) / 1e4}
        self.by_id = {m["id"]: a for a, m in self.meta.items()}

    def shadow_override(self) -> dict:
        w = lambda v: "0x" + int(v).to_bytes(32, "big").hex()
        diff = {w(0): w(int(SHADOW_EXEC, 16)), w(1): w(int(SHADOW_EXEC, 16)), w(3): w(int(CFG["aave_pool"], 16)),
                w(4): w(int(CFG["morpho"], 16)), w(5): w(int(CFG["swap_router02"], 16)), w(6): w(int(AERO_ROUTER, 16)),
                w(7): w(int(WETH, 16)),
                w(8): w(int(0.03e18))}
        return {SHADOW_V2: {"code": self.art["deployedBytecode"]["object"], "stateDiff": diff},
                SHADOW_EXEC: {"balance": hex(int(0.01e18))}}

    def load_positions(self):
        p = C.ROOT / "gate-base-24h" / "positions.json"
        if not p.exists():
            print("  positions.json not found: starting from recent Borrow events only (run position_cache.py!)")
            return
        for r in json.loads(p.read_text())["positions"]:
            if r.get("hf") is not None:
                near = r["hf"] < 1.25 and r["debt_usd"] >= MIN_DEBT_USD
                first = time.time() + (random.uniform(0, 20) if near else random.uniform(0, 300))
                self.users[cs(r["user"])] = {"hf": r["hf"], "debt": r["debt_usd"], "coll": r["collateral_usd"], "next": first}

    # ---------------------------------------------------------- scanning
    def due(self, t: float) -> list[str]:
        return [u for u, s in self.users.items() if s["next"] <= t]

    def schedule(self, u: str, hf: float, debt: float, t: float):
        s = self.users.setdefault(u, {"hf": hf, "debt": debt, "coll": 0, "next": 0})
        s["hf"], s["debt"] = hf, debt
        if debt < MIN_DEBT_USD:
            s["next"] = t + 900
        elif hf < 1.05:
            s["next"] = t + 2
        elif hf < 1.25:
            s["next"] = t + 10
        else:
            s["next"] = t + 300 * random.uniform(0.8, 1.2)   # spread out so cold checks don't all land together

    async def check(self, users: list[str], block="latest", t: float | None = None, w3=None, t_trig=None):
        t = t or time.time()
        w3 = w3 or self.w3
        pool = CFG["aave_pool"]
        calls = [(pool, enc(w3, "getUserAccountData(address)", ["address"], [u])) for u in users]
        res = await multicall(w3, calls, block)
        todo = []
        for u, r in zip(users, res):
            w = dec_words(r, 6)
            if not w:
                continue
            coll, debt, hf = w[0] / 1e8, w[1] / 1e8, w[5] / 1e18 if w[1] else 99.0
            self.schedule(u, hf, debt, t)
            self.users[u]["coll"] = coll
            if hf < 1.0 and debt >= MIN_DEBT_USD and t - self.seen.get(u, 0) > 2 and self.nr_ok(("A", u), t):
                self.seen[u] = t
                todo.append((u, hf, debt, coll))
        if todo:
            await asyncio.gather(*(self.attempt(u, hf, debt, coll, block, w3=w3, t_trig=t_trig) for u, hf, debt, coll in todo))

    def nr_ok(self, key, t) -> bool:
        return t >= self.noroute.get(key, (0, 0))[0]

    def nr_mark(self, key):
        """No route found: wait 30 s, then 1, 2, 4 ... up to 30 min before planning this position again.
        Stops unliquidatable positions (e.g. tokens that refuse transfers) from burning the node's rate limit."""
        n = self.noroute.get(key, (0, 0))[1] + 1
        cap = 1800 if n < 5 else 6 * 3600                 # v9.7: 5+ failures in a row -> retry every 6 h only
        self.noroute[key] = (time.time() + min(cap, 30 * 2 ** (n - 1)), n)
        if time.time() - self.nr_saved > 30:
            self.nr_saved = time.time()
            try:
                out = {("A|" + k[1]) if k[0] == "A" else f"M|{k[1][0]}|{k[1][1]}": v for k, v in self.noroute.items()}
                NR_FILE.write_text(json.dumps(out))
            except Exception:
                pass

    def nr_known(self, key) -> bool:
        return key in self.noroute

    async def new_borrowers(self, head: int):
        """Catches up on Borrow events one 2,000-block chunk per loop, so it never holds the loop up."""
        if head - self.log_block < 50:
            return
        b, e = self.log_block + 1, min(self.log_block + 2_000, head)
        try:
            logs = await asyncio.wait_for(self.w3_logs.eth.get_logs(
                {"fromBlock": b, "toBlock": e, "address": cs(CFG["aave_pool"]), "topics": [BORROW_TOPIC]}), 5)
        except Exception:
            return                                  # try again next loop
        for lg in logs:
            u = cs("0x" + lg["topics"][2].hex().removeprefix("0x")[-40:])
            if u not in self.users:
                self.users[u] = {"hf": 1.0, "debt": 0, "coll": 0, "next": 0}
        self.log_block = e

    def rotate(self):
        if len(self.pool) > 1:
            self.pi = (self.pi + 1) % len(self.pool)
            self.w3 = self.pool[self.pi]

    async def price_moved(self, block="latest", w3=None) -> bool:
        w3 = w3 or self.w3
        assets = list(self.meta)
        try:                                    # a failed price read must never break a check or a trade:
            raw = (await multicall(w3, [(self.oracle, enc(w3, "getAssetsPrices(address[])", ["address[]"], [assets]))],
                                   block))[0]
        except Exception:
            return False                        # keep the last known prices
        if raw is None:
            return False
        prices = dict(zip(assets, w3.codec.decode(["uint256[]"], raw)[0]))
        moved = bool(self.prices) and any(prices[a] != self.prices.get(a) for a in assets)
        self.prices = prices
        eth = prices.get(WETH, 0) / 1e8
        msg = self.crash.note(eth) if eth else None
        if msg:
            print(f"[{now_ist():%H:%M:%S}] {msg}")
        return moved

    # ---------------------------------------------------------- one liquidation
    async def plan(self, user: str, hf: float, debt_usd: float, coll_usd: float, block="latest", w3=None) -> dict | None:
        """Pick assets and repayment size, simulate routes, return the best plan (or None). Two network round trips
        when the pair has worked before: one read (config + all balances), one batch of simulations."""
        w3 = w3 or self.w3
        self.last_reasons = []
        assets_all = list(self.meta.items())
        prep = self.prepared.get(user) if (block == "latest" or self.prep_hist) else None
        if prep and time.time() - prep["t"] < PREP_MAX_AGE and self.flash_liq:
            bits, bal, liq = prep["bits"], prep["bal"], self.flash_liq     # pre-built: no position read needed
            self.prep_hits += 1
        else:
            calls = [(CFG["aave_pool"], enc(w3, "getUserConfiguration(address)", ["address"], [user]))]
            for a, m in assets_all:
                calls += [(m["aToken"], enc(w3, "balanceOf(address)", ["address"], [user])),
                          (m["vDebt"], enc(w3, "balanceOf(address)", ["address"], [user]))]
            n0 = len(calls)
            calls += self.liq_calls(w3)
            r = await multicall(w3, calls, block)
            liq = self.parse_liq(r[n0:])
            bits = dec_words(r[0], 1)[0] if r[0] else 0
            bal = {}
            for i, (a, m) in enumerate(assets_all):
                col_raw = (dec_words(r[1 + 2 * i], 1) or [0])[0] if (bits >> (2 * m["id"] + 1)) & 1 else 0
                dbt_raw = (dec_words(r[2 + 2 * i], 1) or [0])[0] if (bits >> (2 * m["id"])) & 1 else 0
                bal[a] = (col_raw, dbt_raw)
        best_c, best_d = (None, 0.0, 0), (None, 0.0, 0)
        for a, m in assets_all:
            price = self.prices.get(a, 0) / 1e8
            scale = 10 ** m["decimals"]
            col, dbt = bal.get(a, (0, 0))
            if col * price / scale > best_c[1]:
                best_c = (a, col * price / scale, col)
            if dbt * price / scale > best_d[1]:
                best_d = (a, dbt * price / scale, dbt)
        if not best_c[0] or not best_d[0]:
            return None
        col, dbt = best_c[0], best_d[0]
        head = (self.head or await w3.eth.block_number) if block == "latest" else block
        routes = [(R_SINGLE, f, b"") for f in UNI_FEES] if col != dbt else [(R_SINGLE, 500, b"")]
        if col != dbt and WETH not in (col, dbt):
            routes += [(R_PATH, 0, uni_path([col, WETH, dbt], [f1, f2])) for f1 in (500, 3000) for f2 in (500, 3000)]
        if col != dbt and self.aero_on:
            routes += [(R_AERO, 0, b"", sp) for sp in await self.aero_spacings(col, dbt, w3)]
        cm, dm_ = self.meta[col], self.meta[dbt]
        pc, pd = self.prices.get(col, 0), self.prices.get(dbt, 0)
        cap, extra = None, []
        if pc and pd:   # repayment that seizes all of this collateral: coll / (1 + bonus), in debt units
            to_raw = lambda usd: int(usd / (pd / 1e8) * 10 ** dm_["decimals"])
            cap = int(best_c[2] * pc / pd * 10 ** dm_["decimals"] / 10 ** cm["decimals"] / max(cm["bonus"], 1.0) * 0.995)
            # dust-safe sizes: leave >= $1,000 of this debt, or >= $1,000 of this collateral, behind
            if best_d[1] > DUST_USD * 1.02:
                extra.append(to_raw(best_d[1] - DUST_USD * 1.02))
            if best_c[1] > DUST_USD * 1.02:
                extra.append(to_raw((best_c[1] - DUST_USD * 1.02) / max(cm["bonus"], 1.0)))
        covers = cover_options(best_d[2], hf, debt_usd, coll_usd, cap, extra)
        m_liq, a_liq = liq.get(dbt, (0, 0))

        def source_for(cov):   # Morpho is free; Aave costs 0.05% and is used only when Morpho can't lend enough
            if m_liq >= cov:
                return SRC_MORPHO
            if a_liq >= cov:
                return SRC_AAVE
            return None
        covers = [c for c in covers if source_for(c) is not None] or covers

        async def sim(cov, rt):
            p = self.liq_tuple(col, dbt, user, cov, rt, min_profit=0, max_block=head + 10_000, refill=(0, 0, 0),
                               source=source_for(cov) or SRC_MORPHO)  # real limit set at send
            try:
                return await self.call_liquidate(p, block, w3), p
            except Exception as e:
                return why(e), p

        # stage A (race path, one small batch): the route that worked last time for this pair, the most common
        # Uniswap pool(s) and one Aerodrome pool, at the 3-4 most likely sizes. Usually <= 16 simulations.
        mem = self.route_memory.get((col, dbt))
        uni = [rt for rt in routes if rt[0] == R_SINGLE and rt[1] in (500, 3000) and rt != mem]
        aero = [rt for rt in routes if rt[0] == R_AERO and rt != mem]
        fast_routes = ([mem] if mem else []) + uni[: (1 if mem else 2)] + aero[:1]
        fast_routes = fast_routes or routes[:2]
        fast_covers = []
        for c in [covers[0], covers[1] if len(covers) > 1 else None, cap, extra[0] if extra else None]:
            if c and c not in fast_covers and (source_for(c) is not None or not self.flash_liq):
                fast_covers.append(min(c, best_d[2]))
        fast_covers = fast_covers or covers[:2]
        tried = {(c, rt) for c in fast_covers for rt in fast_routes}
        results = list(await asyncio.gather(*(sim(c, rt) for c, rt in tried)))
        if not any(isinstance(v, int) for v, _ in results):
            # stage B (rare): nothing worked, so try every size on every route
            results += await asyncio.gather(*(sim(c, rt) for c in covers for rt in routes if (c, rt) not in tried))
        ok = [(v, p) for v, p in results if isinstance(v, int)]
        rec = {"user": user, "hf": round(hf, 4), "debt_usd": round(debt_usd, 2), "collateral": col, "debt": dbt,
               "bonus": self.meta[col]["bonus"], "block": head}
        if not ok:
            reasons = sorted({v for v, _ in results if isinstance(v, str)})
            self.last_reasons = reasons
            log_event(kind="no_route", **rec, reasons=reasons[:4])
            self.nr_mark(("A", user))
            print(f"[{now_ist():%H:%M:%S}] HF {hf:.4f} ${debt_usd:,.0f} {self.sym(col)}->{self.sym(dbt)}: no route ({', '.join(reasons[:2])})"
                  f" | next try in {self.noroute[('A', user)][0] - time.time():.0f} s")
            return None
        profit_raw, p = max(ok, key=lambda x: x[0])
        self.route_memory[(col, dbt)] = (p[1], p[6], p[8], p[7]) if p[1] == R_AERO else (p[1], p[6], p[8])
        dm = self.meta[dbt]
        profit_usd = profit_raw / 10 ** dm["decimals"] * self.prices.get(dbt, 0) / 1e8
        return {**rec, "params": p, "profit_raw": profit_raw, "profit_usd": profit_usd}

    def liq_tuple(self, col, dbt, user, cover, route, *, min_profit, max_block, refill, source=SRC_MORPHO):
        kind, fee, path = route[0], route[1], route[2]
        spacing = route[3] if len(route) > 3 else 0
        return (source, kind, col, dbt, user, int(cover), fee, spacing, path, 0, int(min_profit), int(max_block),
                int(refill[0]), int(refill[1]), int(refill[2]))

    async def aero_spacings(self, a: str, b: str, w3) -> list[int]:
        """Which Aerodrome Slipstream pools exist for this pair (looked up once, then cached)."""
        key = tuple(sorted((a, b)))
        if key not in self.aero_pools:
            calls = [(AERO_FACTORY, enc(w3, "getPool(address,address,int24)", ["address", "address", "int24"], [a, b, sp]))
                     for sp in AERO_SPACINGS]
            try:
                out = await multicall(w3, calls)
                self.aero_pools[key] = [sp for sp, x in zip(AERO_SPACINGS, out) if chain.dec_addr(x)]
            except Exception:
                return []
        return self.aero_pools[key]

    async def call_liquidate(self, p, block="latest", w3=None) -> int:
        w3 = w3 or self.w3
        data = self.c.encode_abi("liquidate", args=[p])
        tx = {"to": self.c.address, "data": data, "from": self.sender, "gas": GAS_LIMIT}
        raw = await (w3.eth.call(tx, block, self.override) if self.override else w3.eth.call(tx, block))
        return w3.codec.decode(["uint256"], raw)[0]

    def sym(self, a):
        return {WETH: "WETH"}.get(a, self.tok_sym.get(a, a[:8]))

    def tok_dec(self, t) -> int:
        return self.meta[t]["decimals"] if t in self.meta else self.tok_extra.get(t, 18)

    def tok_usd(self, t) -> float:
        p = self.prices.get(t, 0)
        if p:
            return p / 1e8
        from .morpho_side import STABLES
        return 1.0 if self.tok_sym.get(t, "").upper().replace(".E", "") in STABLES else 0.0

    async def attempt(self, user, hf, debt_usd, coll_usd, block="latest", w3=None, t_trig=None):
        if t_trig and self.price_task:
            await self.price_task                       # prices were fetched in parallel with the account check
        if self.nr_known(("A", user)):
            async with self.plan_sem:                     # v9.7: known no-route re-tries use the free read nodes,
                plan = await self.plan(user, hf, debt_usd, coll_usd, block, self.w3)   # never the Alchemy quota
        else:
            plan = await self.plan(user, hf, debt_usd, coll_usd, block, w3)
        if not plan:
            return
        return await self.act(plan, hf, debt_usd, block, t_trig)

    async def act(self, plan, hf, debt_usd, block="latest", t_trig=None):
        """Shared by the Aave and Morpho sides: bid, money checks, shadow print or send."""
        eth_usd = self.prices.get(WETH, 0) / 1e8 or 1500.0
        prio, fee_win_inr = bid_for(plan["profit_usd"], eth_usd)
        fee_loss_inr = prio * GAS_LOSS / 1e18 * eth_usd * FX + L1_FEE_USD * FX
        net_inr = plan["profit_usd"] * FX * (1 - TAX) - fee_win_inr - L1_FEE_USD * FX
        plan.update(prio_gwei=prio / 1e9, fee_win_inr=round(fee_win_inr, 1), fee_loss_inr=round(fee_loss_inr, 1),
                    net_if_win_inr=round(net_inr, 0))
        line = (f"[{now_ist():%H:%M:%S}] {plan.get('label', 'Aave')} HF {hf:.4f} ${debt_usd:,.0f} -> profit ${plan['profit_usd']:,.2f} | "
                f"net if win Rs {net_inr:,.0f} | fee Rs {fee_win_inr:,.0f} (lose: Rs {fee_loss_inr:,.0f})")
        if net_inr < MIN_NET_USD * FX:
            print(line + " | too small, skipped")
            log_event(kind="too_small", **{k: v for k, v in plan.items() if k != "params"})
            return
        plan["t_decide"] = round(time.time(), 3)
        if t_trig:
            plan["reaction_ms"] = round(1000 * (time.perf_counter() - t_trig))
            line += f" | reaction {plan['reaction_ms']} ms"
        if self.mode == "shadow" or block != "latest":
            print(line + " | SHADOW: would send")
            log_event(kind="would_send", **{k: v for k, v in plan.items() if k != "params"})
            return plan
        log_event(kind="sent", **{k: v for k, v in plan.items() if k != "params"})   # race_judge.py scores these too
        await self.send(plan, prio, fee_loss_inr, eth_usd, line)

    # ---------------------------------------------------------- sending (live only)
    async def send(self, plan, prio, fee_loss_inr, eth_usd, line):
        self.money.roll_day(now_ist().strftime("%Y-%m-%d"))
        why = self.money.may_send(fee_loss_inr, self.crash.day_budget(DAY_BUDGET_INR),
                                  self.crash.streak_cap(MAX_LOSS_STREAK))
        if why == "stop":
            KILL_FLAG.write_text(f"{now_ist():%Y-%m-%d %H:%M} overall result reached -Rs {STOP_INR:,.0f}\n")
            print("Overall stop reached. Bot stopped for good (logs/KILLED.flag).")
            raise SystemExit(3)
        if why:
            print(line + f" | not sent: {why}")
            return
        bal = self.exec_bal or await self.w3.eth.get_balance(self.sender)
        floor = self.crash.wallet_floor(WALLET_FLOOR_ETH)
        if bal / 1e18 < floor:
            print(line + f" | not sent: executor below {floor} ETH")
            return
        if self.in_flight >= MAX_IN_FLIGHT:
            print(line + f" | not sent: {self.in_flight} transactions still pending")
            return
        dbt = plan["debt"]
        usd_d = self.tok_usd(dbt)
        to_debt = lambda usd: int(usd / usd_d * 10 ** self.tok_dec(dbt)) if usd_d else 0
        fee_usd = prio * GAS_WIN / 1e18 * eth_usd
        refill_in = min(to_debt(fee_usd * 1.2), int(plan["profit_raw"] * REFILL_SHARE))
        refill_weth = int(fee_usd * 1.2 / eth_usd * 1e18 * 0.85) if dbt != WETH else 0
        if dbt not in self.meta and dbt != WETH:
            refill_in = 0                                        # no refill from tokens Aave does not list (thin WETH pools)
        i_min, i_max, i_r0, i_r1, i_r2 = plan.get("ix", (10, 11, 12, 13, 14))
        p = list(plan["params"])
        p[i_min] = int(plan["profit_raw"] * 0.8)                 # minProfit: void unless >= 80% of the simulation
        age = time.time() - self.head_t
        if self.head and age < 1.0:                              # v9: no network round trip; Base seals a block every
            head = self.head + int(age / 0.2)                    # 0.2 s, so a head seen <1 s ago is exact enough
        else:
            head = await self.race_w3().eth.block_number
        p[i_max] = head + 3                                      # maxBlock: void after ~0.6 s
        p[i_r0], p[i_r1], p[i_r2] = (refill_in, 500, refill_weth) if refill_in > 0 else (0, 0, 0)
        data = self.c.encode_abi(plan.get("fn", "liquidate"), args=[tuple(p)])
        base = self.base_fee or (await self.w3.eth.get_block("latest")).get("baseFeePerGas", 0)
        if self.in_flight >= MAX_IN_FLIGHT:                      # re-check: another trade may have gone out meanwhile
            print(line + f" | not sent: {self.in_flight} transactions still pending")
            return
        nonce = self.nonce                                       # reserve the nonce before any further await
        self.nonce += 1
        self.in_flight += 1
        tx = {"type": 2, "chainId": CFG["chain_id"], "from": self.sender, "to": self.c.address, "data": data,
              "nonce": nonce, "gas": GAS_LIMIT, "maxPriorityFeePerGas": prio, "maxFeePerGas": 2 * base + prio}
        signed = self.acct.sign_transaction(tx)
        try:
            # send to Base's own endpoint and the fast endpoint at once; the same transaction can only land once
            outs = await asyncio.gather(*(w.eth.send_raw_transaction(signed.raw_transaction)
                                          for w in {id(x): x for x in [self.w3_send, self.fw3, *self.send_extra]}.values()),
                                        return_exceptions=True)
            hs = [o for o in outs if not isinstance(o, Exception)]
            if not hs:
                raise outs[0]
            h = hs[0]
        except Exception as e:
            self.in_flight -= 1
            self.nonce = await self.w3.eth.get_transaction_count(self.sender, "pending")
            print(line + f" | send failed: {str(e)[:80]}")
            return
        print(line + f" | SENT 0x{h.hex().removeprefix('0x')}")
        asyncio.create_task(self.settle(h, plan, eth_usd))

    async def settle(self, h, plan, eth_usd):
        hx = "0x" + h.hex().removeprefix("0x")
        try:
            rc = await self.w3.eth.wait_for_transaction_receipt(h, timeout=20, poll_latency=0.2)
        except Exception:
            self.in_flight -= 1
            print(f"  {hx}: no receipt after 20 s (check Basescan); counted as nothing yet")
            return
        self.in_flight -= 1
        self.exec_bal = 0                                            # re-read after every trade
        l1 = rc.get("l1Fee", 0) or 0
        l1 = int(l1, 16) if isinstance(l1, str) else int(l1)
        fee_eth = (rc["gasUsed"] * rc["effectiveGasPrice"] + l1) / 1e18
        fee_inr = fee_eth * eth_usd * FX
        if rc["status"] == 1:
            got_raw = 0
            for lg in rc["logs"]:
                if lg["topics"] and lg["topics"][0] == LIQUIDATED_TOPIC and cs(lg["address"]) == self.c.address:
                    got_raw = self.w3.codec.decode(["address", "address", "uint256", "uint256"], lg["data"])[2]
            got_usd = got_raw / 10 ** self.tok_dec(plan["debt"]) * self.tok_usd(plan["debt"])
            net = got_usd * FX * (1 - TAX) - fee_inr
            self.money.record(True, net)
            ledger.append_trade(block_number=rc["blockNumber"], tx_hash=hx, chain="Base (8453)",
                                borrow_token_address=plan["debt"], route_token_addresses=f"{plan['debt']}>{plan['collateral']}>{plan['debt']}",
                                pools=f"{'Morpho Blue' if plan.get('side') == 'morpho' else 'Aave V3'} liquidation of {plan['user']}", gross_profit_raw=got_raw,
                                gross_profit_usd=round(got_usd, 4), gas_used=rc["gasUsed"], gas_cost_bnb=round(fee_eth, 8),
                                gas_cost_usd_not_deductible=round(fee_eth * eth_usd, 4),
                                notes="LiquidatorV2 win; profit swept to owner wallet; gas cost in ETH")
            print(f"  WIN {hx}: ${got_usd:,.2f} to your wallet | fee Rs {fee_inr:,.0f} | net after tax Rs {net:,.0f}")
            log_event(kind="win", tx=hx, usd=got_usd, fee_inr=fee_inr, net_inr=net)
            self.crash.result(True)
        else:
            self.money.record(False, -fee_inr)
            ledger.append_revert(block_number=rc["blockNumber"], tx_hash=hx, reason="lost race / reverted", gas_cost_bnb=round(fee_eth, 8))
            print(f"  LOST {hx}: fee Rs {fee_inr:,.0f} | today lost Rs {self.money.day_lost:,.0f} of {DAY_BUDGET_INR:,.0f} | "
                  f"overall Rs {self.money.total_net:,.0f}")
            log_event(kind="loss", tx=hx, fee_inr=fee_inr)
            off = self.crash.result(False)
            if off:
                print(f"[{now_ist():%H:%M:%S}] {off}")
        if self.money.total_net <= -STOP_INR:
            KILL_FLAG.write_text(f"{now_ist():%Y-%m-%d %H:%M} overall result reached -Rs {STOP_INR:,.0f}\n")
            print("Overall stop reached: the bot will not send again (logs/KILLED.flag).")

    # ---------------------------------------------------------- pre-built trades for hot accounts
    def liq_calls(self, w3):
        """Flash-loan liquidity of every token: what Morpho holds, and what Aave's reserve holds."""
        out = []
        for a, m in self.meta.items():
            out += [(a, enc(w3, "balanceOf(address)", ["address"], [cs(CFG["morpho"])])),
                    (a, enc(w3, "balanceOf(address)", ["address"], [m["aToken"]]))]
        return out

    def parse_liq(self, r):
        return {a: ((dec_words(r[2 * i], 1) or [0])[0], (dec_words(r[2 * i + 1], 1) or [0])[0])
                for i, a in enumerate(self.meta)}

    async def prepare(self, users: list[str] | None = None, block="latest"):
        """Reads the positions of the hottest accounts ahead of time, so the race path skips that read."""
        w3 = self.w3
        hot = users if users is not None else sorted(
            (u for u, st in self.users.items() if st["hf"] < PREP_HF and st["debt"] >= MIN_DEBT_USD),
            key=lambda u: self.users[u]["hf"])[:PREP_MAX]
        lc = self.liq_calls(w3)
        if not hot:
            self.flash_liq = self.parse_liq(await multicall(w3, lc, block))
            return
        pool = CFG["aave_pool"]
        r = await multicall(w3, [(pool, enc(w3, "getUserConfiguration(address)", ["address"], [u])) for u in hot] + lc, block)
        bits_of = {u: (dec_words(x, 1) or [0])[0] for u, x in zip(hot, r[:len(hot)])}
        self.flash_liq = self.parse_liq(r[len(hot):])
        calls, idx = [], []
        for u in hot:
            b = bits_of[u]
            for a, m in self.meta.items():
                if (b >> (2 * m["id"] + 1)) & 1:
                    calls.append((m["aToken"], enc(w3, "balanceOf(address)", ["address"], [u]))); idx.append((u, a, 0))
                if (b >> (2 * m["id"])) & 1:
                    calls.append((m["vDebt"], enc(w3, "balanceOf(address)", ["address"], [u]))); idx.append((u, a, 1))
        r2 = await multicall(w3, calls, block) if calls else []
        now, fresh = time.time(), {}
        for (u, a, k), x in zip(idx, r2):
            v = (dec_words(x, 1) or [0])[0]
            e = fresh.setdefault(u, {"bits": bits_of[u], "bal": {}, "t": now})
            c, d = e["bal"].get(a, (0, 0))
            e["bal"][a] = (v, d) if k == 0 else (c, v)
        for u in hot:                                   # pools for every pair these accounts could need
            fresh.setdefault(u, {"bits": bits_of[u], "bal": {}, "t": now})
        self.prepared = fresh
        self.prep_count = len(fresh)

    async def prepare_loop(self):
        while True:
            try:
                await self.prepare()
            except Exception:
                pass                                    # free nodes hiccup now and then; the race path falls back to a live read
            await asyncio.sleep(PREP_EVERY)

    # ---------------------------------------------------------- fast path: pushed price updates
    async def find_feeds(self):
        """Every contract whose events mean 'an Aave price just changed': each asset's source and what sits behind it."""
        w3, found = self.w3, set()
        assets = list(self.meta)
        srcs = await multicall(w3, [(self.oracle, enc(w3, "getSourceOfAsset(address)", ["address"], [a])) for a in assets])
        per = {a: {chain.dec_addr(x)} - {None} for a, x in zip(assets, srcs)}   # asset -> every contract behind its price
        layer = set().union(*per.values()) if per else set()
        parent = {c: {a for a, cs_ in per.items() if c in cs_} for c in layer}
        sigs = ("aggregator()", "BASE_TO_USD_AGGREGATOR()", "ASSET_TO_USD_AGGREGATOR()")
        for _ in range(3):
            found |= layer
            lay = sorted(layer)
            calls = [(c, enc(w3, sig)) for c in lay for sig in sigs]
            out = await multicall(w3, calls) if calls else []
            nxt = set()
            for i, x in enumerate(out):
                d = chain.dec_addr(x)
                if not d:
                    continue
                for a in parent.get(lay[i // len(sigs)], ()):
                    per[a].add(d)
                    parent.setdefault(d, set()).add(a)
                if d not in found:
                    nxt.add(d)
            layer = nxt
            if not layer:
                break
        self.gate.set_asset_feeds(per)
        om = C.ROOT / "gate-base-24h" / "oracle_map.json"
        if om.exists():
            for f in json.loads(om.read_text()).get("feeds", []):
                if f.get("watch_this_contract"):
                    found.add(cs(f["watch_this_contract"]))
        if self.ms:
            found |= {cs(f) for f in self.ms.feeds}
        self.feeds = sorted(found)

    async def ws_loop(self, url=None):
        from web3 import AsyncWeb3
        try:
            from web3 import WebSocketProvider
        except ImportError:
            from web3.providers.persistent import WebSocketProvider
        while True:
            try:
                async with AsyncWeb3(WebSocketProvider(url or self.ws_url)) as w:
                    # newHeads every 0.2 s would burn a free Alchemy quota; on by request only (V2_WS_HEADS=1)
                    heads = await w.eth.subscribe("newHeads") if C.env("V2_WS_HEADS", 0, int) else None
                    await w.eth.subscribe("logs", {"address": self.feeds})
                    host = (url or self.ws_url).split("//")[-1].split("/")[0].split(".")[0]
                    print(f"  push feed connected ({host}): listening to {len(self.feeds)} price contracts")
                    async for msg in w.socket.process_subscriptions():
                        res = msg["result"]
                        if msg["subscription"] == heads:
                            n = res["number"]
                            self.head = int(n, 16) if isinstance(n, str) else int(n)
                            self.head_t = time.time()
                            bf = res.get("baseFeePerGas")
                            if bf is not None:
                                self.base_fee = int(bf, 16) if isinstance(bf, str) else int(bf)
                        else:
                            bn = res.get("blockNumber")
                            bn = int(bn, 16) if isinstance(bn, str) else int(bn or 0)
                            if bn > self.head:
                                self.head, self.head_t = bn, time.time()
                            self.gate.note(res)
                            if bn > self.fast_block:           # several feeds/logs in one block -> one check
                                self.fast_block = bn
                                asyncio.create_task(self.fast_check(time.perf_counter()))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"  push feed dropped ({str(e)[:80]}); reconnecting in 2 s, slow path still running")
                await asyncio.sleep(2)

    def race_w3(self):
        """The fast node, unless it refused us in the last 60 s; then the public read pool."""
        return self.fw3 if time.time() >= self.fw3_off_until else self.w3

    async def fast_check(self, t_trig: float):
        """A price contract just updated: fetch prices and re-check every account near the line, in parallel.
        If the fast node refuses (rate limit, timeout), the same check is re-run at once on a public node."""
        ev = asyncio.Event()
        gate_task = asyncio.create_task(self.gate.run(t_trig, self.race_w3(), ev))   # fast estimate goes FIRST
        try:
            await asyncio.wait_for(ev.wait(), 0.02)      # ~1-3 ms; the full check (safety net) starts right after
            if self.gate.busy:                           # a candidate is being confirmed and planned: give it the
                await asyncio.wait_for(asyncio.shield(gate_task), 0.25)   # network to itself (max 250 ms)
        except asyncio.TimeoutError:
            pass
        tnow = time.time()
        users = sorted((u for u, s in self.users.items() if s["hf"] < RACE_HF and s["debt"] >= MIN_DEBT_USD
                        and self.nr_ok(("A", u), tnow)), key=lambda u: self.users[u]["hf"])
        for attempt_no in (1, 2):
            if SAFETY_READ and self.gate.on:      # v9.8: the safety-net check runs on the free read nodes (measured
                w3 = self.w3 if attempt_no == 1 else self.race_w3()   # as fast as Alchemy); Alchemy = race + backup
            else:
                w3 = self.race_w3() if attempt_no == 1 else self.w3
            seen_before = dict(self.seen)
            mseen_before = dict(self.ms.seen) if self.ms else {}
            try:
                self.price_task = asyncio.create_task(self.price_moved(w3=w3))
                if self.ms:
                    await asyncio.gather(self.check(users, w3=w3, t_trig=t_trig), self.ms.fast_check(w3, t_trig))
                else:
                    await self.check(users, w3=w3, t_trig=t_trig)
                await self.price_task
                if gate_task.done():
                    self.gate.audit_after_full_check()
                self.fast_runs += 1
                self.fast_ms.append(1000 * (time.perf_counter() - t_trig))
                self.fast_ms = self.fast_ms[-200:]
                return
            except SystemExit:
                raise
            except Exception as e:
                if self.price_task and not self.price_task.done():
                    self.price_task.cancel()
                if attempt_no == 1 and w3 is self.fw3 and self.fw3 is not self.w3:
                    self.fw3_off_until = time.time() + 60
                    self.fallbacks += 1
                    self.seen = seen_before                 # let the retry attempt the same accounts
                    if self.ms:
                        self.ms.seen = mseen_before
                    print(f"  fast node refused ({str(e)[:60]}); switching race path to public node for 60 s")
                    continue
                if attempt_no == 1 and SAFETY_READ and self.gate.on and w3 is self.w3:
                    self.seen = seen_before                 # read node hiccup: retry the safety net once on Alchemy
                    if self.ms:
                        self.ms.seen = mseen_before
                    continue
                print(f"  fast check error: {str(e)[:100]}")
                return

    async def refresher(self):
        """Keeps block number, base fee and the executor balance fresh so sending needs no extra network calls."""
        n = 0
        while True:
            try:
                blk = await self.w3.eth.get_block("latest")
                if blk["number"] > self.head:
                    self.head, self.head_t = blk["number"], time.time()
                self.base_fee = blk.get("baseFeePerGas", self.base_fee)
                if self.mode == "live" and (n % 5 == 0 or not self.exec_bal):
                    self.exec_bal = await self.w3.eth.get_balance(self.sender)
            except Exception:
                pass
            n += 1
            await asyncio.sleep(1)

    # ---------------------------------------------------------- main loop
    async def run(self, interval: float):
        await self.setup()
        await self.price_moved()
        asyncio.create_task(self.refresher())
        asyncio.create_task(self.prepare_loop())
        if self.ws_url:
            await self.find_feeds()
            try:
                await self.gate.seed(self.feeds)
            except Exception:
                pass                                            # the gate fills its answers from the first pushes
            print(f"  fast gate: {'on' if self.gate.on else 'OFF'} | {len(self.gate.last)} feed answers loaded, "
                  f"{len(self.gate.asset_of)} feeds mapped to Aave assets, "
                  f"{len(getattr(self.ms, 'roles', {}) or {})} Morpho markets mapped")
            asyncio.create_task(self.ws_loop())
            for u in [x.strip() for x in (C.env("V2_WS_EXTRA") or "").split(",") if x.strip()]:
                asyncio.create_task(self.ws_loop(u))           # v9.5: second push feed; whichever is first triggers
            interval = max(interval, 1.0)                       # the push feed does the racing; the loop is the safety net
        else:
            print("  no BASE_WS_URL / BASE_FAST_RPC set: polling only (slower). See the setup notes.")
        last_status = 0.0
        while True:
            t0 = time.time()
            try:
                if KILL_FLAG.exists():
                    print("Stopped for good (logs/KILLED.flag).")
                    raise SystemExit(3)
                head = await self.w3.eth.block_number
                moved = await self.price_moved()
                self.poll_moves += moved
                users = sorted(self.due(t0), key=lambda u: self.users[u]["hf"])[:MAX_PER_LOOP]
                if moved:                                       # any price moved: re-check everyone close to the line now
                    users = list({*users, *(u for u, s in self.users.items() if s["hf"] < 1.25 and s["debt"] >= MIN_DEBT_USD)})
                for i in range(0, len(users), 300):
                    await self.check(users[i:i + 300], t=t0)
                if self.ms:
                    await self.ms.loop_step(t0, head, moved)
                self.backoff = 1.0
                await self.new_borrowers(head)
                if t0 - last_status > 60:
                    last_status = t0
                    hot = sum(1 for s in self.users.values() if s["hf"] < 1.05 and s["debt"] >= MIN_DEBT_USD)
                    warm = sum(1 for s in self.users.values() if 1.05 <= s["hf"] < 1.25 and s["debt"] >= MIN_DEBT_USD)
                    m = self.money
                    print(f"[status {now_ist():%H:%M}] block {head:,} | accounts {len(self.users):,} (hot {hot}, warm {warm}) | "
                          f"price moves: push {self.fast_runs} / poll {self.poll_moves} | fast-node fallbacks {self.fallbacks}"
                          + (f" (check took {sorted(self.fast_ms)[len(self.fast_ms) // 2]:.0f} ms median)" if self.fast_ms else "")
                          + f" | pre-built {self.prep_count} (used {self.prep_hits})"
                          + (f" | {self.ms.status()}" if self.ms else "") + f" | {self.gate.status()} | "
                          f"wins {m.wins} losses {m.losses} | today lost Rs {m.day_lost:,.0f} | overall Rs {m.total_net:,.0f}"
                          f" | {self.crash.status()}")
            except SystemExit:
                raise
            except Exception as e:
                msg = str(e)[:100] or type(e).__name__
                print(f"loop error (slowing down {self.backoff:.0f} s, next RPC): {msg}")
                self.rotate()
                await asyncio.sleep(self.backoff)
                self.backoff = min(self.backoff * 2, 30.0)
            await asyncio.sleep(max(0.0, interval - (time.time() - t0)))


async def amain():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["shadow", "live"], default="shadow")
    ap.add_argument("--interval", type=float, default=0.3, help="seconds between price checks")
    a = ap.parse_args()
    await BotV2(a.mode).run(a.interval)


if __name__ == "__main__":
    asyncio.run(amain())
