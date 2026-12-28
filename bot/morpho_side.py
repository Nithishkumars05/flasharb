"""Morpho Blue side of the go-live bot (runs inside bot/liquidator_v2.py, same wallet, same limits, same contract).

How it works, in plain words:
  * Every borrower Morpho has on Base is known from its Borrow events (one-time index: morpho_index.py, then the bot
    keeps it up to date 2,000 blocks at a time).
  * A borrower's health = what their collateral may borrow (collateral x oracle price x LLTV) divided by what they owe
    (their borrow shares x the market's total borrow, with interest grown since the last update). Below 1 = liquidatable.
  * Riskiest accounts are checked every 2 s, then 10 s, then ~5 min, exactly like the Aave side; a pushed price update
    re-checks everything near the line at once.
  * For a liquidatable account it tries a few sizes (repay everything, or take half / quarter / tenth of the collateral)
    on Uniswap and Aerodrome routes, simulating the real contract call (liquidateMorpho) before anything is sent.
  * Sending, bidding, money limits and the ledger are the Aave side's own code (bot.act), so both share one budget.
"""
import asyncio
import json
import random
import time

from web3 import Web3

from . import chain
from . import config as C
from .chain import dec_words, enc

WAD = 10 ** 18
VIRTUAL_SHARES, VIRTUAL_ASSETS = 10 ** 6, 1
STABLES = {"USDC", "USDBC", "USDT", "DAI", "USDS", "GHO", "USDE", "PYUSD", "USD₮0", "USDT0", "FRXUSD", "USR"}
BORROW_SIG = "0x" + Web3.keccak(text="Borrow(bytes32,address,address,address,uint256,uint256)").hex().removeprefix("0x")
CACHE = C.ROOT / "gate-base-24h" / "morpho_borrowers.json"
FRACTIONS = (0.5, 0.25, 0.1)          # partial sizes tried on top of the full liquidation (price impact)
REFINE = (0.35, 0.6, 1.5, 2.5)        # second pass around the best size found
SLICES_USD = (1_000, 3_000, 10_000, 30_000, 100_000)   # fixed-dollar slices: big positions are taken bite by bite,
                                                       # because selling $1M+ of collateral at once moves the price
RATE_EVERY = 60.0                     # refresh each market's interest rate this often (rates move slowly)


def lif(lltv: int) -> float:
    """Morpho's liquidation incentive factor: min(1.15, 1 / (1 - 0.3 x (1 - LLTV)))."""
    return min(1.15, 1 / (1 - 0.3 * (1 - lltv / WAD)))


def b32(h: str) -> bytes:
    return bytes.fromhex(h.removeprefix("0x").rjust(64, "0"))


class MorphoSide:
    def __init__(self, bot, V):
        self.bot, self.V = bot, V                    # V = the liquidator_v2 module (shared helpers and limits)
        self.morpho = Web3.to_checksum_address(V.CFG["morpho"])
        self.markets: dict[str, dict] = {}           # id -> params, decimals, symbols, USD price of the loan token
        self.mstate: dict[str, dict] = {}            # id -> last market() read + interest rate
        self.pos: dict[tuple, dict] = {}             # (id, user) -> {"hf", "debt", "next"}
        self.seen: dict[tuple, float] = {}
        self.log_block = 0
        self.feeds: set[str] = set()
        self.roles: dict[str, tuple] = {}            # market id -> (base feeds, quote feeds), for the fast gate
        self.fast_runs = self.found = 0
        self.rate_t = 0.0
        self.last_plan = None

    # ------------------------------------------------------------------ setup
    async def setup(self, load_cache=True):
        w3 = self.bot.w3
        pairs = {}
        if load_cache and CACHE.exists():
            d = json.loads(CACHE.read_text())
            pairs = d.get("pairs", {})
            self.log_block = int(d.get("head", 0))
        elif load_cache:
            print("  Morpho: no borrower index yet (run morpho_index.py once); starting with new borrowers only")
        await self.add_markets(list(pairs))
        now = time.time()
        for mid, users in pairs.items():
            if mid in self.markets:
                for u in users:
                    self.pos[(mid, Web3.to_checksum_address(u))] = {"hf": 9.0, "debt": 0.0, "next": now + random.uniform(0, 300)}
        if not self.log_block:
            self.log_block = await w3.eth.block_number - int(C.env("V2_BORROW_LOOKBACK", 450_000, int))
        await self.refresh_rates(force=True)
        print(f"  Morpho: {len(self.markets)} markets, {len(self.pos):,} borrower positions, "
              f"{len(self.feeds)} price contracts")

    async def add_markets(self, ids: list[str]):
        """Reads market parameters (they never change), token decimals/symbols, and each oracle's price feeds."""
        w3 = self.bot.w3
        ids = [i for i in ids if i not in self.markets]
        for k in range(0, len(ids), 100):
            chunk = ids[k:k + 100]
            r = await self.V.multicall(w3, [(self.morpho, enc(w3, "idToMarketParams(bytes32)", ["bytes32"], [b32(i)]))
                                            for i in chunk])
            raw = {}
            for mid, x in zip(chunk, r):
                w = dec_words(x, 5)
                if w and w[0] and w[1]:
                    raw[mid] = {"loan": f"0x{w[0]:040x}", "coll": f"0x{w[1]:040x}", "oracle": f"0x{w[2]:040x}",
                                "irm": f"0x{w[3]:040x}", "lltv": w[4]}
            toks = sorted({Web3.to_checksum_address(m[t]) for m in raw.values() for t in ("loan", "coll")})
            info = await self.token_info(toks)
            feed_calls = []
            for mid, m in raw.items():
                for f in ("BASE_FEED_1()", "BASE_FEED_2()", "QUOTE_FEED_1()", "QUOTE_FEED_2()"):
                    feed_calls.append((Web3.to_checksum_address(m["oracle"]), enc(w3, f)))
            fr = await self.V.multicall(w3, feed_calls) if feed_calls else []
            feeds = sorted({chain.dec_addr(x) for x in fr if chain.dec_addr(x)})
            agg = {}
            if feeds:
                ag = await self.V.multicall(w3, [(f, enc(w3, "aggregator()")) for f in feeds])
                agg = {f: (chain.dec_addr(a) or f) for f, a in zip(feeds, ag)}
                self.feeds |= set(agg.values())
            for i, mid in enumerate(raw):                # v9 fast gate: which feeds push this market's price up / down
                four = [chain.dec_addr(x) for x in fr[4 * i:4 * i + 4]]
                base = {agg.get(f, f) for f in four[:2] if f}
                quote = {agg.get(f, f) for f in four[2:] if f}
                if base or quote:
                    self.roles[mid] = (base, quote)
            for mid, m in raw.items():
                loan, coll = Web3.to_checksum_address(m["loan"]), Web3.to_checksum_address(m["coll"])
                ld, ls = info.get(loan, (18, "?"))
                cd, csym = info.get(coll, (18, "?"))
                self.markets[mid] = {"loan": loan, "coll": coll, "oracle": Web3.to_checksum_address(m["oracle"]),
                                     "irm": Web3.to_checksum_address(m["irm"]), "lltv": m["lltv"], "ldec": ld,
                                     "cdec": cd, "lsym": ls, "csym": csym, "lif": lif(m["lltv"])}
                self.bot.tok_extra.setdefault(loan, ld)
                self.bot.tok_extra.setdefault(coll, cd)
                self.bot.tok_sym.setdefault(loan, ls)
                self.bot.tok_sym.setdefault(coll, csym)

    async def token_info(self, toks):
        w3 = self.bot.w3
        r = await self.V.multicall(w3, [(t, enc(w3, s)) for t in toks for s in ("decimals()", "symbol()")])
        out = {}
        for i, t in enumerate(toks):
            d = dec_words(r[2 * i], 1)
            sym = "?"
            s = r[2 * i + 1]
            try:
                if s and len(s) >= 96:
                    n = int.from_bytes(s[32:64], "big")
                    sym = s[64:64 + n].decode(errors="ignore")
                elif s:
                    sym = s[:32].rstrip(b"\0").decode(errors="ignore")
            except Exception:
                pass
            out[t] = (d[0] if d else 18, sym or "?")
        return out

    def loan_usd(self, m) -> float:
        p = self.bot.prices.get(m["loan"], 0)
        if p:
            return p / 1e8
        return 1.0 if m["lsym"].upper().replace(".E", "") in STABLES else 0.0

    # ------------------------------------------------------------------ interest rates (slow, background)
    async def refresh_rates(self, force=False, block="latest"):
        """Per-second borrow rate of every market that has tracked borrowers (from its IRM's borrowRateView)."""
        if not force and time.time() - self.rate_t < RATE_EVERY:
            return
        self.rate_t = time.time()
        w3 = self.bot.w3
        ids = sorted({mid for mid, _ in self.pos} & set(self.markets))
        for k in range(0, len(ids), 100):
            chunk = ids[k:k + 100]
            r = await self.V.multicall(w3, [(self.morpho, enc(w3, "market(bytes32)", ["bytes32"], [b32(i)])) for i in chunk], block)
            calls, keep = [], []
            for mid, x in zip(chunk, r):
                w = dec_words(x, 6)
                if not w:
                    continue
                m = self.markets[mid]
                mp = (m["loan"], m["coll"], m["oracle"], m["irm"], m["lltv"])
                if int(m["irm"], 16) == 0:
                    self.mstate.setdefault(mid, {})["rate"] = 0
                    continue
                calls.append((m["irm"], enc(w3, "borrowRateView((address,address,address,address,uint256),"
                                                "(uint128,uint128,uint128,uint128,uint128,uint128))",
                                            ["(address,address,address,address,uint256)",
                                             "(uint128,uint128,uint128,uint128,uint128,uint128)"], [mp, tuple(w)])))
                keep.append(mid)
            if calls:
                rr = await self.V.multicall(w3, calls, block)
                for mid, x in zip(keep, rr):
                    v = dec_words(x, 1)
                    self.mstate.setdefault(mid, {})["rate"] = v[0] if v else 0

    # ------------------------------------------------------------------ health
    def health(self, mid, pos_w, mkt_w, price, now_ts):
        """(health factor, debt raw, collateral raw, borrow shares). Same maths as Morpho's _isHealthy, plus the
        interest that has built up since the market was last touched."""
        _, bshares, coll = pos_w
        tba, tbs, last = mkt_w[2], mkt_w[3], mkt_w[4]
        rate = self.mstate.get(mid, {}).get("rate", 0)
        dt = max(0, now_ts - last)
        x = rate * dt / WAD                             # Morpho grows debt by e^(rate x time) - 1 (Taylor, 3 terms)
        tba = int(tba * (1 + x + x * x / 2 + x * x * x / 6))
        debt = -(-bshares * (tba + VIRTUAL_ASSETS) // (tbs + VIRTUAL_SHARES)) if bshares else 0
        m = self.markets[mid]
        max_borrow = coll * price // 10 ** 36 * m["lltv"] // WAD
        hf = max_borrow / debt if debt else 99.0
        return hf, debt, coll, bshares

    def schedule(self, key, hf, debt_usd, t):
        s = self.pos[key]
        s["hf"], s["debt"] = hf, debt_usd
        if debt_usd < 1:
            s["next"] = t + 86_400 * random.uniform(0.7, 1.3)   # no debt: look again in ~a day, spread out so the
                                                                 # 190k closed loans don't all come due at once
        elif hf < 1.05:
            s["next"] = t + 2
        elif hf < 1.25:
            s["next"] = t + 10
        else:
            s["next"] = t + 300 * random.uniform(0.8, 1.2)

    async def check(self, keys, block="latest", w3=None, t_trig=None, now_ts=None):
        """Reads positions + markets + oracle prices in one batch; plans and acts on any account below 1."""
        if not keys:
            return
        w3 = w3 or self.bot.w3
        V = self.V
        ids = sorted({mid for mid, _ in keys})
        calls = [(self.morpho, enc(w3, "market(bytes32)", ["bytes32"], [b32(i)])) for i in ids]
        calls += [(self.markets[i]["oracle"], enc(w3, "price()")) for i in ids]
        calls += [(self.morpho, enc(w3, "position(bytes32,address)", ["bytes32", "address"], [b32(mid), u])) for mid, u in keys]
        r = await V.multicall(w3, calls, block)
        n = len(ids)
        mk = {i: dec_words(r[k], 6) for k, i in enumerate(ids)}
        pr = {i: (dec_words(r[n + k], 1) or [0])[0] for k, i in enumerate(ids)}
        t = time.time()
        now_ts = now_ts or int(t)
        todo = []
        for k, key in enumerate(keys):
            mid = key[0]
            pw, mw, price = dec_words(r[2 * n + k], 3), mk.get(mid), pr.get(mid, 0)
            if not pw or not mw or not price:
                continue
            hf, debt, coll, bshares = self.health(mid, pw, mw, price, now_ts)
            m = self.markets[mid]
            usd = self.loan_usd(m)
            debt_usd = debt / 10 ** m["ldec"] * usd
            if key in self.pos:
                self.schedule(key, hf, debt_usd, t)
            if hf < 1.0 and debt_usd >= V.MIN_DEBT_USD and usd and t - self.seen.get(key, 0) > 2 \
                    and self.bot.nr_ok(("M", key), t):
                self.seen[key] = t
                todo.append((key, hf, debt_usd, (debt, coll, bshares, price)))
        if todo:
            await asyncio.gather(*(self.attempt(key, hf, du, data, block, w3, t_trig) for key, hf, du, data in todo))
        return todo

    # ------------------------------------------------------------------ planning
    def mtuple(self, m, user, seized, shares, route, *, min_profit, max_block, refill=(0, 0, 0)):
        kind, fee, path = route[0], route[1], route[2]
        spacing = route[3] if len(route) > 3 else 0
        return ((m["loan"], m["coll"], m["oracle"], m["irm"], m["lltv"]), user, int(seized), int(shares), kind, fee,
                spacing, path, 0, int(min_profit), int(max_block), int(refill[0]), int(refill[1]), int(refill[2]))

    async def call_liq(self, p, block, w3) -> int:
        b = self.bot
        tx = {"to": b.c.address, "data": b.c.encode_abi("liquidateMorpho", args=[p]), "from": b.sender, "gas": self.V.GAS_LIMIT}
        raw = await (w3.eth.call(tx, block, b.override) if b.override else w3.eth.call(tx, block))
        return w3.codec.decode(["uint256"], raw)[0]

    async def plan(self, key, hf, debt_usd, data, block="latest", w3=None):
        V, b = self.V, self.bot
        w3 = w3 or b.w3
        mid, user = key
        m = self.markets[mid]
        debt, coll, bshares, price = data
        loan, col = m["loan"], m["coll"]
        head = (b.head or await w3.eth.block_number) if block == "latest" else block
        # sizes: Morpho has no close factor, so a full repayment is allowed; partial sizes help with price impact
        full_seize = int(debt * m["lif"] * 10 ** 36 / price) if price else coll
        opts = []
        if full_seize < coll * 0.995:
            opts.append((0, bshares))                     # repay all borrow shares
            base = full_seize
        else:
            opts.append((coll, 0))                        # under water: take all the collateral
            base = coll
        # slices worth a fixed dollar amount of debt (what winners actually take from huge positions)
        usd = self.loan_usd(m)
        slices = []
        if usd and price and debt_usd > SLICES_USD[0] * 1.5:
            for s_usd in SLICES_USD:
                if s_usd < debt_usd * 0.6:
                    s_raw = s_usd / usd * 10 ** m["ldec"]               # debt to repay, in loan-token units
                    seize = int(s_raw * m["lif"] * 10 ** 36 / price)    # collateral that buys, Morpho's own formula
                    if 0 < seize < base:
                        slices.append((seize, 0))
        opts += [(int(base * f), 0) for f in FRACTIONS if int(base * f) > 0]
        opts += [o for o in slices if o not in opts]
        routes = [(V.R_SINGLE, f, b"") for f in V.UNI_FEES] if col != loan else [(V.R_SINGLE, 500, b"")]
        if col != loan and V.WETH not in (col, loan):
            routes += [(V.R_PATH, 0, V.uni_path([col, V.WETH, loan], [f1, f2])) for f1 in (500, 3000) for f2 in (500, 3000)]
        if col != loan and b.aero_on:
            routes += [(V.R_AERO, 0, b"", sp) for sp in await b.aero_spacings(col, loan, w3)]

        async def sim(o, rt):
            p = self.mtuple(m, user, o[0], o[1], rt, min_profit=0, max_block=head + 10_000)
            try:
                return await self.call_liq(p, block, w3), p
            except Exception as e:
                return V.why(e), p

        mem = b.route_memory.get((col, loan))
        uni = [rt for rt in routes if rt[0] == V.R_SINGLE and rt[1] in (500, 3000) and rt != mem]
        aero = [rt for rt in routes if rt[0] == V.R_AERO and rt != mem]
        fast_routes = (([mem] if mem else []) + uni[: (1 if mem else 2)] + aero[:1]) or routes[:2]
        # stage A: full size, half, and the ~$10k slice (if any) on the likeliest routes
        mid_slice = slices[len(slices) // 2] if slices else None
        fast_opts = list(dict.fromkeys([o for o in (opts[0], opts[1] if len(opts) > 1 else None, mid_slice) if o]))
        tried = {(o, rt) for o in fast_opts for rt in fast_routes}
        results = list(await asyncio.gather(*(sim(o, rt) for o, rt in tried)))
        # stage B (only if A found nothing, or only found the big sizes losing to price impact):
        # every size on the main routes first, then the remaining routes
        if not any(isinstance(v, int) for v, _ in results) or slices:
            main = [rt for rt in routes if (rt[0] == V.R_SINGLE and rt[1] in (500, 3000)) or rt[0] == V.R_AERO]
            more = [(o, rt) for o in opts for rt in main if (o, rt) not in tried]   # every size: fractions and slices
            results += await asyncio.gather(*(sim(o, rt) for o, rt in more))
            tried |= set(more)
            if not any(isinstance(v, int) for v, _ in results):
                rest = [(o, rt) for o in opts for rt in routes if (o, rt) not in tried]
                results += await asyncio.gather(*(sim(o, rt) for o, rt in rest))
        ok = [(v, p) for v, p in results if isinstance(v, int)]
        rec = {"side": "morpho", "user": user, "market": mid, "hf": round(hf, 4), "debt_usd": round(debt_usd, 2),
               "collateral": col, "debt": loan, "lif": round(m["lif"], 4), "block": head}
        if not ok:
            reasons = sorted({v for v, _ in results if isinstance(v, str)})
            b.last_reasons = reasons
            V.log_event(kind="no_route", **rec, reasons=reasons[:4])
            b.nr_mark(("M", key))
            print(f"[{V.now_ist():%H:%M:%S}] Morpho HF {hf:.4f} ${debt_usd:,.0f} {m['csym']}->{m['lsym']}: "
                  f"no route ({', '.join(reasons[:2])}) | next try in {b.noroute[('M', key)][0] - time.time():.0f} s")
            return None
        profit_raw, p = max(ok, key=lambda x: x[0])
        # refine: the best size depends on how deep the pool is, so try a few sizes around the winner (one batch)
        if profit_raw > 0:
            best_seize = p[2] or min(full_seize, coll)
            best_rt = (p[4], p[5], p[7], p[6]) if p[4] == V.R_AERO else (p[4], p[5], p[7])
            around = {(min(int(best_seize * f), base), 0) for f in REFINE}
            around = [o for o in around if o[0] > 0 and (o, best_rt) not in tried]
            if around:
                more = [r for r in await asyncio.gather(*(sim(o, best_rt) for o in around)) if isinstance(r[0], int)]
                if more:
                    profit_raw, p = max([(profit_raw, p)] + more, key=lambda x: x[0])
        rt = (p[4], p[5], p[7], p[6]) if p[4] == V.R_AERO else (p[4], p[5], p[7])
        b.route_memory[(col, loan)] = rt
        profit_usd = profit_raw / 10 ** m["ldec"] * self.loan_usd(m)
        self.found += 1
        return {**rec, "fn": "liquidateMorpho", "ix": (9, 10, 11, 12, 13), "params": p, "profit_raw": profit_raw,
                "profit_usd": profit_usd, "label": f"Morpho {m['csym']}->{m['lsym']}"}

    async def attempt(self, key, hf, debt_usd, data, block="latest", w3=None, t_trig=None):
        if t_trig and self.bot.price_task:
            await self.bot.price_task
        if self.bot.nr_known(("M", key)):
            async with self.bot.plan_sem:                 # v9.7: re-tries of known no-route positions use free nodes
                plan = await self.plan(key, hf, debt_usd, data, block, self.bot.w3)
        else:
            plan = await self.plan(key, hf, debt_usd, data, block, w3)
        self.last_plan = plan
        if plan:
            return await self.bot.act(plan, hf, debt_usd, block, t_trig)

    # ------------------------------------------------------------------ loops
    def due(self, t):
        return [k for k, s in self.pos.items() if s["next"] <= t]

    def hot(self, limit_hf):
        t, nr = time.time(), self.bot.noroute          # skip positions parked after "no route" (junk tokens, bad debt)
        return sorted((k for k, s in self.pos.items() if s["hf"] < limit_hf and s["debt"] >= self.V.MIN_DEBT_USD
                       and t >= nr.get(("M", k), (0, 0))[0]), key=lambda k: self.pos[k]["hf"])

    async def fast_check(self, w3, t_trig):
        keys = self.hot(self.V.RACE_HF)[:600]          # the 600 closest to the line, to spare the fast node's quota
        for i in range(0, len(keys), 300):
            await self.check(keys[i:i + 300], w3=w3, t_trig=t_trig)
        self.fast_runs += 1

    async def loop_step(self, t0, head, moved):
        keys = sorted(self.due(t0), key=lambda k: self.pos[k]["hf"])[: self.V.MAX_PER_LOOP]
        if moved:
            keys = list({*keys, *self.hot(1.25)})
        for i in range(0, len(keys), 300):
            await self.check(keys[i:i + 300])
        await self.new_borrowers(head)
        try:
            await self.refresh_rates()
        except Exception:
            pass

    async def new_borrowers(self, head):
        if head - self.log_block < 50:
            return
        b_, e = self.log_block + 1, min(self.log_block + 2_000, head)
        try:
            logs = await asyncio.wait_for(self.bot.w3_logs.eth.get_logs(
                {"fromBlock": b_, "toBlock": e, "address": self.morpho, "topics": [BORROW_SIG]}), 5)
        except Exception:
            return
        new_ids = set()
        for lg in logs:
            mid = "0x" + lg["topics"][1].hex().removeprefix("0x")
            u = Web3.to_checksum_address("0x" + lg["topics"][2].hex().removeprefix("0x")[-40:])
            if mid not in self.markets:
                new_ids.add(mid)
            self.pos.setdefault((mid, u), {"hf": 1.0, "debt": 0.0, "next": 0})
            self.pos[(mid, u)]["next"] = 0
        if new_ids:
            try:
                await self.add_markets(sorted(new_ids))
            except Exception:
                return
        for k in [k for k in self.pos if k[0] not in self.markets]:
            del self.pos[k]                              # market we cannot price: ignore
        self.log_block = e

    def status(self):
        hot = sum(1 for s in self.pos.values() if s["hf"] < 1.05 and s["debt"] >= self.V.MIN_DEBT_USD)
        parked = sum(1 for k, (u, _) in self.bot.noroute.items() if k[0] == "M" and u > time.time())
        warm = sum(1 for s in self.pos.values() if 1.05 <= s["hf"] < 1.25 and s["debt"] >= self.V.MIN_DEBT_USD)
        return f"morpho {len(self.pos):,} (hot {hot}, warm {warm}, parked {parked}, trades found {self.found})"
