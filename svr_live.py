"""Live, precise valuation for the SVR shadow bidder (svr_shadow.py). Used for every Base auction.

What it adds over the 6-hour snapshot:
  * LIVE positions: at auction time it re-reads, in one batch at the same block, every candidate loan in the markets
    that use the auctioned feed (Morpho: market totals, interest rate, positions, oracle price; Aave: account totals,
    the auctioned asset's balances, eMode), so new, repaid and changed loans are all up to date.
  * EXACT price maths: new oracle price = live oracle price x (auction price / live feed answer). This is right whether
    or not the update being auctioned has already landed. Morpho interest is accrued up to "now".
  * New borrowers: Morpho and Aave Borrow events are followed every minute, so loans opened after the snapshot count.
  * REAL selling prices: the seized collateral is quoted at its true size on the KyberSwap aggregator (all Base DEXes,
    split routes, like the professional winners), with Uniswap V3 QuoterV2 and then a rough estimate as fallbacks.
  * Profit = what the collateral sells for - the debt repaid - gas. The break-even bid is the sum over the loans.
  * Timing of every stage, so we know whether this fits inside the 2-second auction.
Read-only: free public nodes for chain reads, KyberSwap's public API for quotes.
"""
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor

import requests
from eth_abi import decode, encode
from web3 import Web3

import stress_test as ST
from bot import config as C

MORPHO = Web3.to_checksum_address(ST.MORPHO)
POOL = Web3.to_checksum_address(ST.AAVE_POOL)
WETH = Web3.to_checksum_address("0x4200000000000000000000000000000000000006")
QUOTER_V2 = Web3.to_checksum_address(C.env("SVR_UNI_QUOTER", "0x3d4e44Eb1374240CE5F1B871ab261CD16335B76a"))
KYBER = C.env("SVR_KYBER_URL", "https://aggregator-api.kyberswap.com/base/api/v1/routes")
T_MORPHO_BORROW = "0x" + Web3.keccak(text="Borrow(bytes32,address,address,address,uint256,uint256)").hex().removeprefix("0x")
T_MORPHO_LIQ = "0x" + Web3.keccak(text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)").hex().removeprefix("0x")
T_AAVE_BORROW = "0x" + Web3.keccak(text="Borrow(address,address,address,uint256,uint8,uint256,uint16)").hex().removeprefix("0x")
MAX_CANDIDATES = 1500          # positions read per auction at most (the closest to the line first)
AAVE_MAX = 120                 # Aave accounts read in full per auction (closest to the line first)
CAND_HF = 1.6                  # loans above this health (at snapshot) can't fall below 1.0 on one update
HOT_HF = 1.06                  # v8: per auction, read only loans whose health (re-measured every minute) is below this
WARM_HF = 1.3                  # v8: loans re-measured every minute; the rest every 10 minutes
GAS_BASE, GAS_PER_LIQ, GAS_PER_SWAP = 350_000, 250_000, 250_000
POOLX = ThreadPoolExecutor(max_workers=6)


def w(b, i=0, signed=False):
    return int.from_bytes(b[32 * i:32 * i + 32], "big", signed=signed) if b and len(b) >= 32 * (i + 1) else 0


def addr_of(b, i=0):
    return Web3.to_checksum_address("0x" + b[32 * i + 12:32 * i + 32].hex())


def mc_par(calls, batch=300):
    """Multicall in parallel batches (both public nodes), keeps order."""
    chunks = [calls[i:i + batch] for i in range(0, len(calls), batch)]
    res = list(POOLX.map(lambda ch: ST.mc(ch, batch=batch), chunks))
    return [x for r in res for x in r]


PUBLIC_RPCS = ["https://base-rpc.publicnode.com", "https://mainnet.base.org"]


def rpc_public(method, params):
    """Log scans on the free nodes only: trial/paid nodes often cap eth_getLogs ranges and charge more for them."""
    saved = ST.RPCS
    ST.RPCS = PUBLIC_RPCS
    try:
        return ST.rpc(method, params)
    finally:
        ST.RPCS = saved


class Live:
    def __init__(self, book):
        ST.PAUSE = 0.02                     # live reads: no politeness pause between batches (they run in parallel)
        # v6: never borrow the main bot's sending node (V2_SEND_EXTRA, a capped trial plan): only a node set
        # explicitly for the shadow bidder (SVR_READ_RPC) is used, otherwise the free public nodes
        fast = [u for u in (C.env("SVR_READ_RPC"),) if u and u.startswith("http")]
        if fast:
            ST.RPCS = list(dict.fromkeys([fast[0], *ST.RPCS]))
        self.book = book
        self.mparams = {}                   # mid -> dict(loan, coll, oracle, irm, lltv)
        self.reserves = {}                  # asset -> dict(aToken, vDebt, lt, bonus, dec)
        self.emode = {}                     # category -> (lt, bonus)
        self.new_morpho = {}                # mid -> set(users) seen in Borrow events since start
        self.new_aave = set()
        self.hf_m = {}                      # v8: (market id, user lower) -> health measured in the background
        self.hf_a = {}                      # v8: Aave user lower -> health measured in the background
        self.hf_round = 0
        self.last_block = 0
        self.aave_oracle = None
        self.sim = None

    # ---------------------------------------------------------------- set-up
    def setup(self):
        r = ST.mc([(POOL, ST.cd("ADDRESSES_PROVIDER()")), (POOL, ST.cd("getReservesList()"))])
        prov = addr_of(r[0])
        self.aave_oracle = addr_of(ST.mc([(prov, ST.cd("getPriceOracle()"))])[0])
        assets = [Web3.to_checksum_address(a) for a in decode(["address[]"], r[1])[0]]
        rd = ST.mc([(POOL, ST.cd("getReserveData(address)", ["address"], [a])) for a in assets])
        ST.load_tokens(assets, self.aave_oracle)
        for a, raw in zip(assets, rd):
            if raw:
                conf = w(raw, 0)
                self.reserves[a] = {"aToken": addr_of(raw, 8), "vDebt": addr_of(raw, 10), "id": w(raw, 7),
                                    "lt": ((conf >> 16) & 0xFFFF) / 1e4, "bonus": ((conf >> 32) & 0xFFFF) / 1e4,
                                    "pfee": ((conf >> 152) & 0xFFFF) / 1e4,      # Aave's cut of the bonus
                                    "dec": ST.TOK[a]["dec"]}
        try:
            self.sim = Sim(self)
            self.sim.setup()
        except BaseException as e:                       # load_artifact raises SystemExit if the build output is missing
            self.sim = None
            print(f"  simulation unavailable: {str(e)[:120]}")
        head = int(ST.rpc("eth_blockNumber", []), 16)
        # catch up on borrowers the snapshot can't contain: the snapshot is built from the main bot's borrower index
        # files, so start from the OLDEST of the snapshot and those files (at most 3 days back)
        ages = [time.time() - (self.book.mtime or time.time())]
        for f in (C.ROOT / "gate-base-24h" / "morpho_borrowers.json", C.ROOT / "gate-base-24h" / "positions.json"):
            if f.exists():
                ages.append(time.time() - f.stat().st_mtime)
        since = max(0.0, max(ages))
        self.backfill_h = round(min(since, 3 * 86400) / 3600, 1)
        self.last_block = head - int(min(since, 3 * 86400) / 0.2)

    def market(self, mid):
        if mid not in self.mparams:
            b = ST.mc([(MORPHO, ST.cd("idToMarketParams(bytes32)", ["bytes32"], [bytes.fromhex(mid[2:])]))])[0]
            if not b:
                return None
            self.mparams[mid] = {"loan": addr_of(b, 0), "coll": addr_of(b, 1), "oracle": addr_of(b, 2),
                                 "irm": addr_of(b, 3), "lltv": w(b, 4)}
            ST.load_tokens([self.mparams[mid]["loan"], self.mparams[mid]["coll"]], self.aave_oracle)
        return self.mparams[mid]

    def emode_cfg(self, cat):
        """(liquidation threshold, bonus, bitmap of reserve ids that get them) for an eMode category."""
        if cat not in self.emode:
            r = ST.mc([(POOL, ST.cd("getEModeCategoryCollateralConfig(uint8)", ["uint8"], [cat])),
                       (POOL, ST.cd("getEModeCategoryCollateralBitmap(uint8)", ["uint8"], [cat]))])
            b, bm = r[0], r[1]
            self.emode[cat] = ((w(b, 1) / 1e4) or None, (w(b, 2) / 1e4) or None, w(bm) if bm else None) if b else (None, None, None)
        return self.emode[cat]

    def refresh_health(self):
        """v8: re-measure every tracked loan's health in the background (warm ones every minute, all every 10 minutes),
        so an auction only has to read the few loans that are actually close to the line."""
        full = self.hf_round % 10 == 0
        self.hf_round += 1
        # Morpho
        pairs = {}
        for l in self.book.morpho:
            pairs.setdefault(l["mid"], set()).add(l["user"].lower())
        for mid, us in list(self.new_morpho.items()):
            pairs.setdefault(mid, set()).update(u.lower() for u in list(us))
        todo = {m: [u for u in us if full or self.hf_m.get((m, u), 0) < WARM_HF] for m, us in pairs.items()}
        mids = [m for m in todo if todo[m] and self.market(m)]
        calls = []
        for m in mids:
            p = self.mparams[m]
            calls += [(p["oracle"], ST.cd("price()")), (MORPHO, ST.cd("market(bytes32)", ["bytes32"], [bytes.fromhex(m[2:])]))]
            calls += [(MORPHO, ST.cd("position(bytes32,address)", ["bytes32", "address"],
                                     [bytes.fromhex(m[2:]), Web3.to_checksum_address(u)])) for u in todo[m]]
        res = mc_par(calls) if calls else []
        i = 0
        for m in mids:
            p = self.mparams[m]
            price, mk = (w(res[i]) if res[i] else 0), res[i + 1]
            i += 2
            tba, tbs = (w(mk, 2), w(mk, 3)) if mk else (0, 0)
            for u in todo[m]:
                b = res[i]
                i += 1
                if not b or not price or not mk:
                    continue
                bsh, coll = w(b, 1), w(b, 2)
                if not bsh:
                    self.hf_m[(m, u)] = 99.0
                    continue
                debt = -(-bsh * (tba + 1) // (tbs + 10 ** 6))
                self.hf_m[(m, u)] = (coll * price / 1e36) * (p["lltv"] / 1e18) / debt if debt else 99.0
        # Aave: one call per account gives its health at current prices
        users = {l["user"].lower() for l in self.book.aave} | {u.lower() for u in list(self.new_aave)}
        au = [u for u in users if full or self.hf_a.get(u, 0) < WARM_HF]
        res = mc_par([(POOL, ST.cd("getUserAccountData(address)", ["address"], [Web3.to_checksum_address(u)]))
                      for u in au]) if au else []
        for u, b in zip(au, res):
            if b:
                debt, hf = w(b, 1), w(b, 5) / 1e18
                self.hf_a[u] = hf if debt else 99.0
        return sum(1 for v in self.hf_m.values() if v < HOT_HF) + sum(1 for v in self.hf_a.values() if v < HOT_HF)

    def follow_borrows(self):
        """Adds borrowers that appeared since start-up (called every minute)."""
        head = int(ST.rpc("eth_blockNumber", []), 16)
        b = self.last_block + 1
        while b <= head:
            e = min(b + 1999, head)
            for lg in rpc_public("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(e), "address": MORPHO,
                                              "topics": [T_MORPHO_BORROW]}]):
                self.new_morpho.setdefault(lg["topics"][1].lower(), set()).add("0x" + lg["topics"][2][-40:])
            for lg in rpc_public("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(e), "address": MORPHO,
                                              "topics": [T_MORPHO_LIQ]}]):          # v7: partly liquidated loans
                self.new_morpho.setdefault(lg["topics"][1].lower(), set()).add("0x" + lg["topics"][3][-40:])
            for lg in rpc_public("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(e), "address": POOL,
                                              "topics": [T_AAVE_BORROW]}]):
                self.new_aave.add(Web3.to_checksum_address("0x" + lg["topics"][2][-40:]))
            b = e + 1
        self.last_block = head

    # ---------------------------------------------------------------- quotes
    def quote(self, tok_in, tok_out, amount_in):
        """(amount_out_raw, source). Aggregator first (true best route, split across DEXes), then Uniswap V3."""
        if amount_in <= 0:
            return 0, "none"
        try:
            r = requests.get(KYBER, params={"tokenIn": tok_in, "tokenOut": tok_out, "amountIn": str(int(amount_in))},
                             headers={"x-client-id": "flasharb-shadow"}, timeout=1.5).json()
            out = int(r["data"]["routeSummary"]["amountOut"])
            if out > 0:
                return out, "kyberswap"
        except Exception:
            pass
        calls = [(QUOTER_V2, ST.cd("quoteExactInputSingle((address,address,uint256,uint24,uint160))",
                                   ["(address,address,uint256,uint24,uint160)"], [(tok_in, tok_out, int(amount_in), f, 0)]))
                 for f in (100, 500, 3000, 10000)]
        if WETH not in (tok_in, tok_out):
            for f1 in (500, 3000):
                for f2 in (500, 3000):
                    path = (bytes.fromhex(tok_in[2:]) + f1.to_bytes(3, "big") + bytes.fromhex(WETH[2:]) +
                            f2.to_bytes(3, "big") + bytes.fromhex(tok_out[2:]))
                    calls.append((QUOTER_V2, ST.cd("quoteExactInput(bytes,uint256)", ["bytes", "uint256"], [path, int(amount_in)])))
        try:
            best = max((w(b) for b in ST.mc(calls) if b), default=0)
            if best > 0:
                return best, "uniswap-v3"
        except Exception:
            pass
        return 0, "none"

    # ---------------------------------------------------------------- the analysis
    def analyse(self, agg, new_price, gas_price_wei, targets):
        t0 = time.perf_counter()
        ms = {}
        aave_assets = sorted({t[1] for t in targets if t[0] == "aave"})
        roles = {}
        for t in targets:
            if t[0] == "morpho":
                roles.setdefault(t[1], set()).add(t[2])
        # v8 candidates: only loans whose background-measured health is below HOT_HF (plus any not measured yet)
        m_cands = {}
        seen = set()
        for l in self.book.morpho:
            if l["mid"] in roles:
                seen.add((l["mid"], l["user"].lower()))
        for mid in roles:
            for u in list(self.new_morpho.get(mid, ())):
                seen.add((mid, u.lower()))
        for (mid, u) in seen:
            hf = self.hf_m.get((mid, u))
            if (hf is None and self.hf_round == 0) or (hf is not None and hf < HOT_HF):
                m_cands.setdefault(mid, []).append(u)
        a_users = [l["user"] for l in self.book.aave if any(a in aave_assets for a, _ in l["c"] + l["d"])]
        a_users += [u for u in list(self.new_aave)] if aave_assets else []
        a_cands = sorted({u for u in a_users if self.hf_a.get(u.lower(), 9) < HOT_HF},
                         key=lambda u: self.hf_a.get(u.lower(), 9))
        n_m = sum(len(v) for v in m_cands.values())
        if n_m + len(a_cands) > MAX_CANDIDATES:                     # safety cap: keep the closest to the line
            a_cands = a_cands[:MAX_CANDIDATES // 4]
            budget = MAX_CANDIDATES - len(a_cands)
            for mid in m_cands:
                m_cands[mid] = sorted(m_cands[mid], key=lambda u: self.hf_m.get((mid, u), 0))[
                    :max(20, budget * len(m_cands[mid]) // max(n_m, 1))]
        # one batch, same block: feed answer, oracle prices, market state, interest rates, positions, Aave accounts
        calls = [(Web3.to_checksum_address(agg), ST.cd("latestAnswer()"))]
        proxies = sorted({t[3] for t in targets if len(t) > 3 and t[3]})
        calls += [(Web3.to_checksum_address(px), ST.cd("latestAnswer()")) for px in proxies]
        mids = [m for m in m_cands if self.market(m)]
        for m in mids:
            p = self.mparams[m]
            calls += [(p["oracle"], ST.cd("price()")),
                      (MORPHO, ST.cd("market(bytes32)", ["bytes32"], [bytes.fromhex(m[2:])]))]
        for m in mids:
            for u in m_cands[m]:
                calls.append((MORPHO, ST.cd("position(bytes32,address)", ["bytes32", "address"],
                                            [bytes.fromhex(m[2:]), Web3.to_checksum_address(u)])))
        rlist = list(self.reserves)
        if a_cands:
            a_cands = a_cands[:AAVE_MAX]
            calls.append((self.aave_oracle, ST.cd("getAssetsPrices(address[])", ["address[]"], [rlist])))
        for u in a_cands:
            uu = Web3.to_checksum_address(u)
            calls += [(POOL, ST.cd("getUserConfiguration(address)", ["address"], [uu])),
                      (POOL, ST.cd("getUserEMode(address)", ["address"], [uu]))]
            for a in rlist:
                r = self.reserves[a]
                calls += [(r["aToken"], ST.cd("balanceOf(address)", ["address"], [uu])),
                          (r["vDebt"], ST.cd("balanceOf(address)", ["address"], [uu]))]
        res = mc_par(calls)
        ms["read"] = round(1000 * (time.perf_counter() - t0))
        live_answer = w(res[0], signed=True)
        if live_answer <= 0 or not new_price:
            return {"note": "couldn't read the live feed answer"}
        k_agg = new_price / live_answer
        # SVR feeds: the aggregator itself may already show the new price (its normal report lands first), while the
        # price contracts the PROTOCOLS read keep the old price until the auctioned update. So the move that matters is
        # the auction price vs what each protocol price contract answers now (same units after a decimals fix).
        ks, answers = [], {}
        for j, px in enumerate(proxies):
            a = w(res[1 + j], signed=True)
            if a > 0:
                d = round(math.log10(live_answer / a)) if live_answer > 0 else 0
                answers[px] = a
                ks.append(new_price / (a * 10 ** d))
        k_feed = sorted(ks)[len(ks) // 2] if ks else k_agg
        fakes = {px: int(a * k_feed) for px, a in answers.items()}   # what each protocol price contract should answer
        i = 1 + len(proxies)
        mstate = {}
        for m in mids:
            mstate[m] = (w(res[i]), res[i + 1])
            i += 2
        # interest accrual (Morpho): one extra small batch for the markets' current borrow rates
        rate_calls = []
        for m in mids:
            p, mk = self.mparams[m], mstate[m][1]
            if mk:
                rate_calls.append((p["irm"], ST.cd("borrowRateView((address,address,address,address,uint256),(uint128,uint128,uint128,uint128,uint128,uint128))",
                                                   ["(address,address,address,address,uint256)", "(uint128,uint128,uint128,uint128,uint128,uint128)"],
                                                   [(p["loan"], p["coll"], p["oracle"], p["irm"], p["lltv"]), tuple(w(mk, j) for j in range(6))])))
        rates = ST.mc(rate_calls) if rate_calls else []
        ms["read"] = round(1000 * (time.perf_counter() - t0))
        now = time.time()
        opps = []
        already = 0
        ri = 0
        for m in mids:
            p = self.mparams[m]
            price, mk = mstate[m]
            rate = w(rates[ri]) / 1e18 if (mk and ri < len(rates)) else 0.0
            ri += 1 if mk else 0
            if not mk or not price:
                i += len(m_cands[m])
                continue
            tba, tbs, last = w(mk, 2), w(mk, 3), w(mk, 4)
            x = rate * max(0.0, now - last)
            tba = int(tba * (1 + x + x * x / 2 + x ** 3 / 6))        # Morpho's own compounding formula
            kk = (k_feed if "base" in roles[m] else 1.0) / (k_feed if "quote" in roles[m] else 1.0)
            price_new = int(price * kk)
            lif = min(1.15, 1 / (1 - 0.3 * (1 - p["lltv"] / 1e18)))
            lt, ct = ST.TOK[p["loan"]], ST.TOK[p["coll"]]
            if not lt["px"]:                                          # loan token not priced by Aave's oracle: skip
                i += len(m_cands[m])
                continue
            for u in m_cands[m]:
                b = res[i]
                i += 1
                if not b:
                    continue
                bsh, coll = w(b, 1), w(b, 2)
                if not bsh:
                    continue
                debt = -(-bsh * (tba + 1) // (tbs + 10 ** 6))
                coll_val = coll * price_new // 10 ** 36                 # in loan-token units
                if debt == 0 or coll_val * p["lltv"] // 10 ** 18 >= debt:
                    continue
                if coll * price // 10 ** 36 * p["lltv"] // 10 ** 18 < debt:   # already liquidatable before the update:
                    already += 1                                              # an open race, not won by this auction
                    continue
                repay = debt
                seize = repay * int(lif * 1e18) // 10 ** 18 * 10 ** 36 // price_new
                if seize > coll:                                          # not enough collateral: bad debt
                    seize = coll
                    repay = coll * price_new // 10 ** 36 * 10 ** 18 // int(lif * 1e18)
                opps.append({"p": "Morpho", "user": u, "mid": m, "hf": round(coll_val * p["lltv"] / 1e18 / debt, 4),
                             "shares": bsh, "bad_debt": seize == coll,
                             "coll": ct["sym"], "debt_tok": lt["sym"], "coll_addr": p["coll"], "debt_addr": p["loan"],
                             "repay_raw": repay, "seize_raw": seize, "repay": repay / 10 ** lt["dec"] * (lt["px"] or 0),
                             "bonus_usd": repay / 10 ** lt["dec"] * (lt["px"] or 0) * (lif - 1)})
        # Aave: exact health at the new price, from the full position (collateral flags, eMode, every reserve)
        if a_cands:
            prices = decode(["uint256[]"], res[i])[0] if res[i] else [0] * len(rlist)
            i += 1
            aave_set = {Web3.to_checksum_address(a) for a in aave_assets}
            px_new = {a: (p * k_feed if a in aave_set else p) for a, p in zip(rlist, prices)}
        for u in a_cands:
            bits, em = w(res[i]), w(res[i + 1])
            i += 2
            bal = {}
            for a in rlist:
                bal[a] = (w(res[i]), w(res[i + 1]))
                i += 2
            elt, ebonus, ebitmap = self.emode_cfg(em) if em else (None, None, None)
            coll_w = debt_v = coll_v = 0.0
            colls, debts = [], []
            for a in rlist:
                r = self.reserves[a]
                ab, vb = bal[a]
                usd_c = ab * px_new[a] / 10 ** r["dec"] / 1e8
                usd_d = vb * px_new[a] / 10 ** r["dec"] / 1e8
                in_e = bool(em and ebitmap is not None and (ebitmap >> r["id"]) & 1)
                if ab and (bits >> (2 * r["id"] + 1)) & 1:               # supplied AND used as collateral
                    lt = elt if (in_e and elt) else r["lt"]
                    coll_w += usd_c * lt
                    coll_v += usd_c
                    colls.append((a, usd_c, ebonus if (in_e and ebonus) else r["bonus"], ab))
                if vb:
                    debt_v += usd_d
                    debts.append((a, usd_d, vb))
            if not debt_v or coll_w / debt_v >= 1.0:
                continue
            if k_feed != 1.0 and aave_set:                            # health at the CURRENT prices
                cw0 = sum(bal[a][0] * p0 / 10 ** self.reserves[a]["dec"] / 1e8 *
                          ((elt if (em and ebitmap is not None and (ebitmap >> self.reserves[a]["id"]) & 1 and elt)
                            else self.reserves[a]["lt"]))
                          for a, p0 in zip(rlist, prices) if bal[a][0] and (bits >> (2 * self.reserves[a]["id"] + 1)) & 1)
                dv0 = sum(bal[a][1] * p0 / 10 ** self.reserves[a]["dec"] / 1e8 for a, p0 in zip(rlist, prices) if bal[a][1])
                if dv0 and cw0 / dv0 < 1.0:
                    already += 1
                    continue
            hf_new = coll_w / debt_v
            cf = 1.0 if (hf_new < 0.95 or coll_v < 2000 or debt_v < 2000) else 0.5
            ca, c_usd, bonus, c_raw = max(colls, key=lambda z: z[1] * z[2]) if colls else (None, 0, 1, 0)
            da, d_usd, d_raw = max(debts, key=lambda z: z[1])
            if not ca:
                continue
            repay_usd = min(d_usd * cf, c_usd / bonus)
            seize_usd = repay_usd * bonus
            fee_usd = (seize_usd - repay_usd) * self.reserves[ca]["pfee"]   # Aave keeps this part of the bonus
            got_usd = seize_usd - fee_usd
            rc, rd = self.reserves[ca], self.reserves[da]
            opps.append({"p": "Aave", "user": u, "hf": round(hf_new, 4), "coll": ST.TOK[ca]["sym"],
                         "debt_tok": ST.TOK[da]["sym"], "coll_addr": ca, "debt_addr": da,
                         "repay": repay_usd, "bonus_usd": got_usd - repay_usd, "emode": em,
                         "repay_raw": int(repay_usd * 1e8 / px_new[da] * 10 ** rd["dec"]) if px_new[da] else 0,
                         "seize_raw": int(got_usd * 1e8 / px_new[ca] * 10 ** rc["dec"]) if px_new[ca] else 0})
        ms["maths"] = round(1000 * (time.perf_counter() - t0)) - ms["read"]
        # real selling prices for the biggest ones (quotes in parallel)
        t1 = time.perf_counter()
        top = sorted(opps, key=lambda o: -o["bonus_usd"])[:6]
        quotes = list(POOLX.map(lambda o: self.quote(o["coll_addr"], o["debt_addr"], o["seize_raw"])
                                if o["coll_addr"] != o["debt_addr"] else (o["seize_raw"], "same token"), top))
        ms["quotes"] = round(1000 * (time.perf_counter() - t1))
        eth = ST.TOK.get(WETH, {}).get("px") or 1400
        total = 0.0
        for o, (out, src) in zip(top, quotes):
            dtk = ST.TOK[o["debt_addr"]]
            if out:
                proceeds = out / 10 ** dtk["dec"] * (dtk["px"] or 1)
                o["proceeds_usd"] = round(proceeds, 2)
                o["quote"] = src
                o["profit_usd"] = round(proceeds - o["repay"], 2)
                seized_oracle = o["repay"] + o["bonus_usd"]
                o["sell_cost_pct"] = round((1 - proceeds / seized_oracle) * 100, 3) if seized_oracle else None
            else:
                o["quote"] = "estimate"
                imp = ST.SWAP_COST["B"] + ST.IMPACT_PER_10K["B"] * o["repay"] / 10_000
                o["profit_usd"] = round(o["bonus_usd"] - (o["repay"] + o["bonus_usd"]) * imp, 2)
            total += max(0.0, o["profit_usd"])
        # v7: the winner takes EVERY liquidatable loan in one go, so value the rest too (estimated selling cost)
        rest = sorted(opps, key=lambda o: -o["bonus_usd"])[6:]
        for o in rest:
            imp = ST.SWAP_COST["B"] + ST.IMPACT_PER_10K["B"] * o["repay"] / 10_000
            o["profit_usd"] = round(o["bonus_usd"] - (o["repay"] + o["bonus_usd"]) * imp, 2)
            o["quote"] = "estimate"
            total += max(0.0, o["profit_usd"])
        n_used = sum(1 for o in top + rest if o["profit_usd"] > 0)
        gas_usd = (GAS_BASE + (GAS_PER_LIQ + GAS_PER_SWAP) * n_used) * gas_price_wei / 1e18 * eth
        brk = max(0.0, total - gas_usd)
        # full-transaction simulation of our real contract at the auctioned price (top 3 deals)
        sim_info = {}
        worth = [o for o in top[:2] if o.get("profit_usd", 0) >= 20]        # v6: simulate only deals worth $20+
        if self.sim and self.sim.ok and worth and fakes:
            t2 = time.perf_counter()
            try:
                head = int(ST.rpc("eth_blockNumber", []), 16)
                n_calls = self.sim.run(worth, fakes, head)
                sim_total = sum(max(0.0, o.get("sim_profit_usd", 0)) for o in worth)
                n_sim = sum(1 for o in worth if o.get("sim_profit_usd", 0) > 0)
                sim_gas = (GAS_BASE + (GAS_PER_LIQ + GAS_PER_SWAP) * n_sim) * gas_price_wei / 1e18 * eth
                sim_info = {"max_bid_sim_usd": round(max(0.0, sim_total - sim_gas), 2), "sim_calls": n_calls}
            except Exception as e:
                sim_info = {"sim_note": f"simulation failed: {str(e)[:100]}"}
            ms["sim"] = round(1000 * (time.perf_counter() - t2))
        elif self.sim and not self.sim.ok:
            sim_info = {"sim_note": self.sim.why[:120]}
        ms["total"] = round(1000 * (time.perf_counter() - t0))
        return {"mode": "live", "feed_vs_live": round(k_feed, 8), "price_move_pct": round((k_feed - 1) * 100, 3),
                "move_vs_aggregator_pct": round((k_agg - 1) * 100, 3), "already_liquidatable": already,
                "candidates": n_m + len(a_cands), "n_liquidatable": len(opps),
                "repay_usd": round(sum(o["repay"] for o in opps)), "bonus_usd": round(sum(o["bonus_usd"] for o in opps)),
                "gas_usd": round(gas_usd, 2), "max_bid_usd": round(brk, 2),
                "bids_usd": {s: round(brk * float(s), 2) for s in ("0.3", "0.5", "0.7")}, "ms": ms, **sim_info,
                "loans": [{k: (round(v, 4) if isinstance(v, float) else v) for k, v in o.items()
                           if k not in ("repay_raw", "seize_raw", "coll_addr", "debt_addr", "shares")} for o in top],
                "users": [o["user"] for o in opps][:200]}                 # v7: every borrower, for the scorecard


# ======================================================================================================================
# Full-transaction simulation: our real LiquidatorV2 contract, run as a free test call (eth_call) with "state override":
#   * the contract's code is placed at a dummy address with a dummy executor (exactly like the bot's shadow mode),
#   * every price feed the auctioned update touches is replaced by a tiny fake feed that answers the auction's price,
# so the node executes the whole liquidation (flash loan -> liquidate -> sell -> repay) as if the update had landed,
# and returns our exact profit. Nothing is signed or sent; it costs nothing.
# ======================================================================================================================
from bot import chain                                                # noqa: E402
from bot import liquidator_v2 as V                                   # noqa: E402

SEL_LATEST_ANSWER, SEL_DECIMALS = 0x50d25bcd, 0x313ce567


def fake_feed_code(answer: int, decimals: int = 8) -> str:
    """EVM runtime code of a feed that answers latestAnswer() / decimals() / latestRoundData() (and anything else)
    with fixed values. Hand-assembled; checked on-chain by Sim.self_test() before use."""
    now = int(time.time())
    p32 = lambda v: "7f" + (v % 2 ** 256).to_bytes(32, "big").hex()
    store = lambda v, off: p32(v) + "60" + format(off, "02x") + "52"        # PUSH32 v PUSH1 off MSTORE
    head_len = 2 + 1 + 2 + 1 + 1 + 5 + 1 + 3 + 1 + 1 + 5 + 1 + 3 + 1        # dispatcher size (bytes)
    round_part = store(1, 0) + store(answer, 0x20) + store(now, 0x40) + store(now, 0x60) + store(1, 0x80) + "60a06000f3"
    l_ans = head_len + len(round_part) // 2
    ans_part = "5b" + store(answer, 0) + "60206000f3"
    l_dec = l_ans + len(ans_part) // 2
    dec_part = "5b" + store(decimals, 0) + "60206000f3"
    head = ("600035" "60e01c"                                              # selector = calldata[0:4]
            "80" "63" + format(SEL_LATEST_ANSWER, "08x") + "14" "61" + format(l_ans, "04x") + "57"
            "80" "63" + format(SEL_DECIMALS, "08x") + "14" "61" + format(l_dec, "04x") + "57")
    assert len(head) // 2 == head_len
    return "0x" + head + round_part + ans_part + dec_part


class Sim:
    def __init__(self, live):
        self.live = live
        self.ok = False
        self.why = ""
        self.aero_pools = {}

    def setup(self):
        art = chain.load_artifact("LiquidatorV2")
        self.c = Web3().eth.contract(address=V.SHADOW_V2, abi=art["abi"])
        w = lambda v: "0x" + int(v).to_bytes(32, "big").hex()
        diff = {w(0): w(int(V.SHADOW_EXEC, 16)), w(1): w(int(V.SHADOW_EXEC, 16)), w(3): w(int(V.CFG["aave_pool"], 16)),
                w(4): w(int(V.CFG["morpho"], 16)), w(5): w(int(V.CFG["swap_router02"], 16)), w(6): w(int(V.AERO_ROUTER, 16)),
                w(7): w(int(V.WETH, 16)), w(8): w(int(0.03e18))}
        self.base_override = {V.SHADOW_V2: {"code": art["deployedBytecode"]["object"], "stateDiff": diff},
                              V.SHADOW_EXEC: {"balance": hex(int(0.01e18))}}
        self.self_test()

    def call(self, reqs):
        """Batch of eth_call with state override. reqs: [(tx, override)]. Returns raw result or error text per call."""
        body = [{"jsonrpc": "2.0", "id": i, "method": "eth_call", "params": [tx, "latest", ov]}
                for i, (tx, ov) in enumerate(reqs)]
        last = None
        for url in PUBLIC_RPCS:                                            # v6: free nodes only
            try:
                out = requests.post(url, json=body, timeout=8).json()
                if isinstance(out, dict):                                  # some nodes reject batches
                    raise RuntimeError(str(out.get("error", out))[:120])
                by_id = {o.get("id"): o for o in out}
                return [by_id.get(i, {}).get("result") or ("ERR " + str(by_id.get(i, {}).get("error", {}).get("message", "?"))[:120])
                        for i in range(len(reqs))]
            except Exception as e:
                last = e
        return ["ERR " + str(last)[:120]] * len(reqs)

    def self_test(self):
        """The fake feed must really change what Aave's oracle sees. Uses WETH: Aave's oracle reads its source."""
        L = self.live
        src = addr_of(ST.mc([(L.aave_oracle, ST.cd("getSourceOfAsset(address)", ["address"], [WETH]))])[0])
        target = 123_456 * 10 ** 8
        data = "0x" + ST.cd("getAssetPrice(address)", ["address"], [WETH]).hex()
        r = self.call([({"to": L.aave_oracle, "data": data}, {src: {"code": fake_feed_code(target)}})])[0]
        got = int(r, 16) if r and not str(r).startswith("ERR") else None
        rd = self.call([({"to": src, "data": "0xfeaf968c"}, {src: {"code": fake_feed_code(target)}})])[0]
        rd_ok = bool(rd) and not str(rd).startswith("ERR") and int(rd[2 + 64:2 + 128], 16) == target
        self.ok = got == target and rd_ok
        self.why = "" if self.ok else f"self-test failed (oracle saw {got}, latestRoundData ok={rd_ok}, raw={str(r)[:60]})"

    def aero_spacings(self, a, b):
        key = tuple(sorted((a, b)))
        if key not in self.aero_pools:
            out = ST.mc([(V.AERO_FACTORY, ST.cd("getPool(address,address,int24)", ["address", "address", "int24"], [a, b, sp]))
                         for sp in V.AERO_SPACINGS])
            self.aero_pools[key] = [sp for sp, x in zip(V.AERO_SPACINGS, out) if x and int.from_bytes(x[-20:], "big")]
        return self.aero_pools[key]

    def routes(self, col, dbt):
        if col == dbt:
            return [(V.R_SINGLE, 500, b"")]
        rts = [(V.R_SINGLE, f, b"") for f in V.UNI_FEES]
        if V.WETH not in (col, dbt):
            rts += [(V.R_PATH, 0, V.uni_path([col, V.WETH, dbt], [f1, f2])) for f1 in (500, 3000) for f2 in (500, 3000)]
        try:
            rts += [(V.R_AERO, 0, b"", sp) for sp in self.aero_spacings(col, dbt)]
        except Exception:
            pass
        return rts

    def run(self, opps, fakes, head):
        """fakes: {feed address: fake answer}. Adds sim_* fields to each opportunity (best size x route)."""
        override = dict(self.base_override)
        for addr, ans in fakes.items():
            override[Web3.to_checksum_address(addr)] = {"code": fake_feed_code(int(ans))}
        reqs, idx = [], []
        for n, o in enumerate(opps):
            rts = self.routes(o["coll_addr"], o["debt_addr"])
            if o["p"] == "Morpho":
                m = self.live.mparams[o["mid"]]
                sizes = [(0, o["shares"])] if o.get("shares") and not o.get("bad_debt") else [(o["seize_raw"], 0)]
                sizes += [(int(o["seize_raw"] * 0.5), 0)]                  # v6: full + half only
                for sz in sizes:
                    for rt in rts:
                        p = ((m["loan"], m["coll"], m["oracle"], m["irm"], m["lltv"]), Web3.to_checksum_address(o["user"]),
                             int(sz[0]), int(sz[1]), rt[0], rt[1], rt[3] if len(rt) > 3 else 0, rt[2], 0, 0, head + 10_000, 0, 0, 0)
                        reqs.append(({"to": V.SHADOW_V2, "from": V.SHADOW_EXEC, "gas": hex(V.GAS_LIMIT),
                                      "data": self.c.encode_abi("liquidateMorpho", args=[p])}, override))
                        idx.append((n, sz, rt))
            else:
                for cov in (o["repay_raw"],):                                  # v6: fewer test calls
                    for src in (V.SRC_MORPHO,):
                        for rt in rts:
                            p = (src, rt[0], o["coll_addr"], o["debt_addr"], Web3.to_checksum_address(o["user"]), int(cov),
                                 rt[1], rt[3] if len(rt) > 3 else 0, rt[2], 0, 0, head + 10_000, 0, 0, 0)
                            reqs.append(({"to": V.SHADOW_V2, "from": V.SHADOW_EXEC, "gas": hex(V.GAS_LIMIT),
                                          "data": self.c.encode_abi("liquidate", args=[p])}, override))
                            idx.append((n, cov, rt))
        out = []
        for i in range(0, len(reqs), 10):                                   # v6: batches of 10, gentle on free nodes
            out += self.call(reqs[i:i + 10])
            time.sleep(0.05)
        best = {}
        errors = {}
        for (n, sz, rt), r in zip(idx, out):
            if r and not str(r).startswith("ERR") and len(r) >= 66:
                v = int(r[2:66], 16)
                if v > best.get(n, (0,))[0]:
                    best[n] = (v, sz, rt)
            else:
                errors.setdefault(n, set()).add(str(r)[4:60])
        for n, o in enumerate(opps):
            dt = ST.TOK[o["debt_addr"]]
            if n in best:
                v, sz, rt = best[n]
                o["sim_profit_usd"] = round(v / 10 ** dt["dec"] * (dt["px"] or 1), 2)
                o["sim_route"] = {0: "uni-v3", 1: "uni-v3 2-hop", 2: "aerodrome"}.get(rt[0], "?") + (f" fee {rt[1]}" if rt[1] else "")
                o["sim_size"] = "full" if (isinstance(sz, tuple) and sz[1]) or sz == o.get("repay_raw") else "partial"
            else:
                o["sim_profit_usd"] = 0.0
                o["sim_error"] = "; ".join(sorted(errors.get(n, {"no result"})))[:160]
        return len(reqs)
