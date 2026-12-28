"""What-if crash simulator for the FlashArb bot (Base: Aave V3 + Morpho Blue).

    .venv/bin/python stress_test.py                 (about 5-10 minutes; free public nodes only, never Alchemy)

What it does, in plain words:
  1. Reads every loan our bot tracks RIGHT NOW (Aave accounts from positions.json, Morpho borrowers from
     morpho_borrowers.json) with their real collateral and debt, token by token.
  2. For each crash size (ETH -3% ... -30%) it re-prices every loan and finds the ones that would fall below
     health 1.0: how many, how much debt could be repaid, and the liquidation bonus on offer.
  3. It then removes the part we can't win (oracle auctions: Chainlink SVR on Aave, Atlas on some Morpho markets,
     and junk collateral with no swap route), and plays out the open races against the competition 3,000 times
     (Monte Carlo) for four crash speeds: 10 minutes, 1 hour, 2 hours, 24 hours.
  4. It applies the bot's real rules: $3 minimum net profit, a 10% tip capped at Rs 200, 31.2% tax, and the
     Rs 1,600 daily loss budget.
  Output: tables on screen + logs/stress_test.json.

The loan data is real and current. The competition part is a MODEL with stated assumptions (printed at the end):
treat its rupee figures as rough ranges, not promises. Read-only: it never sends anything.
"""
import json
import random
import sys
import time
from collections import defaultdict
from pathlib import Path

import requests
from eth_abi import decode, encode
from web3 import Web3

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bot import config as C  # noqa: E402

# ------------------------------------------------------------------ settings and model assumptions
AAVE_POOL = "0xA238Dd80C259a72e81d7e4664a9801593F98d1c5"
MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
MC3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
RPCS = ["https://base-rpc.publicnode.com", "https://mainnet.base.org"]
PAUSE = 0.25                      # seconds between batches, so the live bot's free nodes aren't flooded
FX = float(C.USD_INR)
TAX = 0.312
BID_SHARE, MAX_FEE_INR = 0.10, float(C.env("V2_MAX_FEE_PER_ATTEMPT_INR", 200, float))
DAY_BUDGET_INR = float(C.env("V2_DAY_BUDGET_INR", 1600, float))
MIN_NET_USD, MIN_DEBT_USD = 3.0, 20.0

DROPS = [3, 5, 8, 10, 15, 20, 30]                 # ETH drop, %
BTC_BETA, ALT_BETA = 0.7, 1.3                     # BTC falls 0.7x ETH's drop, other coins 1.3x (capped at 95%)
SPEEDS = {"10 min (sudden crash)": 3.0, "1 hour": 1.6, "2 hours": 1.2, "24 hours (slow bleed)": 0.8}
AAVE_AUCTION = 0.73              # share of Aave liquidations on Base taken via Chainlink SVR auctions (research)
MORPHO_AUCTION = 0.50            # assumed share of Morpho liquidations taken via Atlas-style auctions
P_WIN = [(1_000, 0.08), (10_000, 0.03), (float("inf"), 0.01)]   # our chance in ONE open race, by debt repaid
P_CAP = 0.35
ROUTE_P = {"A": 1.0, "B": 0.4, "J": 0.0}         # chance a profitable swap route exists, by token tier
SWAP_COST = {"A": 0.003, "B": 0.015, "J": 1.0}   # price impact + pool fee, share of the seized collateral
RUNS = 3000
MAX_TAKE_USD = 100_000           # biggest slice our bot repays in one trade (it tries $1k-$100k slices)
IMPACT_PER_10K = {"A": 0.002, "B": 0.01, "J": 1.0}   # extra price impact per $10k of collateral sold

STABLE = {"USDC", "USDBC", "USDT", "DAI", "USDS", "GHO", "USDE", "SUSDE", "PYUSD", "USDT0", "EURC", "FRXUSD",
          "USD₮0", "SUSDS", "USDZ", "CRVUSD", "LUSD", "USR"}
TIER_A = {"WETH", "WSTETH", "CBETH", "WEETH", "RETH", "EZETH", "WRSETH", "SUPEROETHB", "CBBTC", "WBTC", "LBTC",
          "TBTC", "USDC", "USDBC", "EURC", "DAI", "USDT", "GHO", "USDE", "SUSDE", "AERO", "VIRTUAL", "CBXRP",
          "CBDOGE", "CBADA", "CBLTC", "CBZEC", "USDS", "SUSDS"}
KNOWN_ALTS = {"AERO", "VIRTUAL", "SOL", "CBSOL", "CBXRP", "CBDOGE", "CBADA", "CBLTC", "CBZEC", "ZEC", "VVV", "PRIME",
              "BRETT", "DEGEN", "TOSHI", "ZRO", "MORPHO", "WELL", "KAITO", "EIGEN", "LINK", "UNI", "AAVE", "COMP",
              "CRV", "LDO", "PENDLE", "OP", "ARB", "XRP", "DOGE", "SUI", "HYPE", "ENA", "AIXBT", "CLANKER", "ZORA"}
JUNK = {"USR", "KTA", "WBCOIN", "RLP", "WXRWA1", "TOSHI", "MOCK", "WSTUSR", "WMTX", "SKI"}


# ------------------------------------------------------------------ RPC helpers
def rpc(method, params):
    last = None
    for k in range(8):
        try:
            j = requests.post(RPCS[k % 2], json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                              timeout=40).json()
            if "error" in j:
                raise RuntimeError(str(j["error"])[:150])
            return j["result"]
        except Exception as e:
            last = e
            time.sleep(0.8 * (k + 1))
    raise RuntimeError(str(last)[:150])


def sel(sig):
    return Web3.keccak(text=sig)[:4]


def cd(sig, types=(), args=()):
    return sel(sig) + (encode(list(types), list(args)) if types else b"")


def mc(calls, batch=350, label=""):
    """Multicall3 aggregate3 with allowFailure: returns bytes or None per call."""
    out = []
    n = len(calls)
    for i in range(0, n, batch):
        chunk = calls[i:i + batch]
        data = sel("aggregate3((address,bool,bytes)[])") + encode(["(address,bool,bytes)[]"],
                                                                   [[(Web3.to_checksum_address(t), True, d) for t, d in chunk]])
        r = rpc("eth_call", [{"to": MC3, "data": "0x" + data.hex()}, "latest"])
        res = decode(["(bool,bytes)[]"], bytes.fromhex(r[2:]))[0]
        out += [b if ok and b else None for ok, b in res]
        if label and n > batch * 4 and (i // batch) % 20 == 0:
            print(f"    {label}: {min(i + batch, n):,} / {n:,}", flush=True)
        time.sleep(PAUSE)
    return out


def u256(b, i=0):
    return int.from_bytes(b[32 * i:32 * i + 32], "big") if b and len(b) >= 32 * (i + 1) else None


def sym_of(b):
    if not b:
        return "?"
    try:
        if len(b) >= 96:
            return b[64:64 + int.from_bytes(b[32:64], "big")].decode(errors="ignore")
        return b[:32].rstrip(b"\0").decode(errors="ignore")
    except Exception:
        return "?"


def kind(sym):
    s = sym.upper().replace(".E", "")
    if s in STABLE or ("USD" in s and "ETH" not in s and "BTC" not in s):
        return "stable"
    if "ETH" in s:
        return "eth"
    if "BTC" in s:
        return "btc"
    return "alt" if s in KNOWN_ALTS else "other"   # "other" = fund / real-world-asset / unknown tokens


def tier(sym):
    s = sym.upper().replace(".E", "")
    if s in JUNK or s.startswith("PT-"):
        return "J"
    return "A" if s in TIER_A else "B"


def shock(sym, drop):
    k = kind(sym)
    d = drop / 100
    # "other" tokens (tokenised funds, real-world assets, unknown coins) are NOT assumed to fall with ETH
    return {"stable": 0.0, "eth": d, "btc": d * BTC_BETA, "alt": min(0.95, d * ALT_BETA), "other": 0.0}[k]


# ------------------------------------------------------------------ token info (cached)
TOK = {}
UNDER = {"aave": 0, "aave_usd": 0.0, "morpho": 0, "morpho_usd": 0.0}   # already underwater today
UNDER_LOANS = []                  # Morpho loans with health 0.5-1.0 (saved in the snapshot for svr_shadow.py only)


def load_tokens(addrs, oracle):
    new = [a for a in {Web3.to_checksum_address(x) for x in addrs} if a not in TOK]
    if not new:
        return
    calls = []
    for a in new:
        calls += [(a, cd("decimals()")), (a, cd("symbol()")), (oracle, cd("getAssetPrice(address)", ["address"], [a]))]
    r = mc(calls)
    for i, a in enumerate(new):
        dec = u256(r[3 * i]) or 18
        sym = sym_of(r[3 * i + 1])
        px = (u256(r[3 * i + 2]) or 0) / 1e8       # only Aave's oracle is trusted: anyone can make a token called "USDC"
        TOK[a] = {"dec": dec if dec < 80 else 18, "sym": sym, "px": px}


# ------------------------------------------------------------------ Aave
def aave_loans(root):
    print("Aave: reading reserves and accounts ...", flush=True)
    r = mc([(AAVE_POOL, cd("getReservesList()")), (AAVE_POOL, cd("ADDRESSES_PROVIDER()"))])
    reserves = [Web3.to_checksum_address(x) for x in decode(["address[]"], r[0])[0]]
    prov = Web3.to_checksum_address("0x" + r[1][-20:].hex())
    oracle = Web3.to_checksum_address("0x" + mc([(prov, cd("getPriceOracle()"))])[0][-20:].hex())
    load_tokens(reserves, oracle)
    rd = mc([(AAVE_POOL, cd("getReserveData(address)", ["address"], [a])) for a in reserves])
    meta = {}
    for a, raw in zip(reserves, rd):
        if not raw:
            continue
        conf = u256(raw, 0)
        meta[a] = {"id": u256(raw, 7), "aToken": Web3.to_checksum_address("0x" + raw[8 * 32 + 12:9 * 32].hex()),
                   "vDebt": Web3.to_checksum_address("0x" + raw[10 * 32 + 12:11 * 32].hex()),
                   "lt": ((conf >> 16) & 0xFFFF) / 1e4 or 0.9, "bonus": ((conf >> 32) & 0xFFFF) / 1e4}
        if meta[a]["bonus"] <= 1.0:
            meta[a]["bonus"] = 1.05               # eMode-only collateral: typical bonus (the real one is set per eMode)
    by_id = {m["id"]: a for a, m in meta.items()}
    p = root / "gate-base-24h" / "positions.json"
    users = [Web3.to_checksum_address(x["user"]) for x in json.loads(p.read_text())["positions"]] if p.exists() else []
    print(f"  {len(users):,} tracked Aave accounts; reading their current health ...", flush=True)
    acc = mc([(AAVE_POOL, cd("getUserAccountData(address)", ["address"], [u])) for u in users], batch=120,
             label="accounts")
    cand = []
    for u, b in zip(users, acc):
        if not b:
            continue
        debt = u256(b, 1) / 1e8
        hf = u256(b, 5) / 1e18
        if debt >= MIN_DEBT_USD and 1.0 <= hf < 1.8:
            cand.append((u, hf))
        elif debt >= MIN_DEBT_USD and hf < 1.0:
            UNDER["aave"] += 1
            UNDER["aave_usd"] += debt
    print(f"  {len(cand):,} accounts with debt >= ${MIN_DEBT_USD:.0f} and health < 1.8; reading their tokens ...", flush=True)
    cfg = mc([(AAVE_POOL, cd("getUserConfiguration(address)", ["address"], [u])) for u, _ in cand])
    calls, idx = [], []
    for (u, hf), c in zip(cand, cfg):
        bits = u256(c) or 0
        for rid, a in by_id.items():
            if (bits >> (2 * rid + 1)) & 1:
                calls.append((meta[a]["aToken"], cd("balanceOf(address)", ["address"], [u])))
                idx.append((u, a, "c"))
            if (bits >> (2 * rid)) & 1:
                calls.append((meta[a]["vDebt"], cd("balanceOf(address)", ["address"], [u])))
                idx.append((u, a, "d"))
    bal = mc(calls, label="balances")
    per = defaultdict(lambda: {"c": [], "d": []})
    for (u, a, side), b in zip(idx, bal):
        v = u256(b) or 0
        if v:
            t = TOK[a]
            per[u][side].append((a, v / 10 ** t["dec"] * t["px"]))
    loans = []
    for u, hf in cand:
        c, d = per[u]["c"], per[u]["d"]
        if not c or not d:
            continue
        hf_calc = sum(v * meta[a]["lt"] for a, v in c) / max(sum(v for _, v in d), 1e-9)
        if hf_calc <= 0:
            continue
        loans.append({"p": "Aave", "user": u, "hf": hf, "calib": hf / hf_calc, "c": c, "d": d,
                      "lt": {a: meta[a]["lt"] for a, _ in c}, "bonus": {a: meta[a]["bonus"] for a, _ in c}})
    return loans, oracle


def aave_after(loan, drop):
    c = [(a, v * (1 - shock(TOK[a]["sym"], drop))) for a, v in loan["c"]]
    d = [(a, v * (1 - shock(TOK[a]["sym"], drop))) for a, v in loan["d"]]
    debt = sum(v for _, v in d)
    hf = sum(v * loan["lt"][a] for a, v in c) / max(debt, 1e-9) * loan["calib"]
    if hf >= 1.0:
        return None
    coll_total = sum(v for _, v in c)
    big_c = max(c, key=lambda x: x[1])
    cf = 1.0 if (hf < 0.95 or debt < 2_000 or coll_total < 2_000) else 0.5
    bonus = loan["bonus"][big_c[0]]
    repay = min(debt * cf, big_c[1] / bonus)
    sym = TOK[big_c[0]]["sym"]
    return {"p": "Aave", "repay": repay, "bonus_usd": repay * (bonus - 1), "seized": repay * bonus,
            "coll": sym, "debt_tok": TOK[max(d, key=lambda x: x[1])[0]]["sym"], "tier": tier(sym), "hf": hf,
            "auction": AAVE_AUCTION}


# ------------------------------------------------------------------ Morpho
def morpho_loans(root, oracle):
    p = root / "gate-base-24h" / "morpho_borrowers.json"
    if not p.exists():
        print("Morpho: borrower index not found, skipping.")
        return []
    pairs = json.loads(p.read_text()).get("pairs", {})
    mids = list(pairs)
    print(f"Morpho: {len(mids):,} markets, {sum(len(v) for v in pairs.values()):,} borrower records; reading markets ...", flush=True)
    b32 = lambda h: bytes.fromhex(h.removeprefix("0x").rjust(64, "0"))
    mp = mc([(MORPHO, cd("idToMarketParams(bytes32)", ["bytes32"], [b32(m)])) for m in mids])
    mk = mc([(MORPHO, cd("market(bytes32)", ["bytes32"], [b32(m)])) for m in mids])
    params = {}
    for m, a, s in zip(mids, mp, mk):
        if not a or not s or not u256(a, 0) or not u256(a, 1):
            continue
        params[m] = {"loan": Web3.to_checksum_address("0x" + a[12:32].hex()),
                     "coll": Web3.to_checksum_address("0x" + a[44:64].hex()),
                     "oracle": Web3.to_checksum_address("0x" + a[76:96].hex()), "lltv": u256(a, 4),
                     "tba": u256(s, 2), "tbs": u256(s, 3)}
    load_tokens({x for v in params.values() for x in (v["loan"], v["coll"])}, oracle)
    keep = {}
    for m, v in params.items():
        lt = TOK[v["loan"]]
        usd = v["tba"] / 10 ** lt["dec"] * lt["px"]
        if lt["px"] and usd >= 500:
            keep[m] = v
    prices = mc([(v["oracle"], cd("price()")) for v in keep.values()])
    for (m, v), pr in zip(list(keep.items()), prices):
        v["price"] = u256(pr) or 0
    keep = {m: v for m, v in keep.items() if v["price"]}
    pos_calls, pos_idx = [], []
    for m in keep:
        for u in pairs[m]:
            pos_calls.append((MORPHO, cd("position(bytes32,address)", ["bytes32", "address"],
                                         [b32(m), Web3.to_checksum_address(u)])))
            pos_idx.append((m, u))
    print(f"  {len(keep):,} markets with $500+ borrowed; reading {len(pos_calls):,} positions ...", flush=True)
    res = mc(pos_calls, label="positions")
    loans = []
    for (m, u), b in zip(pos_idx, res):
        if not b:
            continue
        bsh, coll = u256(b, 1), u256(b, 2)
        if not bsh:
            continue
        v = keep[m]
        debt_raw = -(-bsh * (v["tba"] + 1) // (v["tbs"] + 10 ** 6))
        lt = TOK[v["loan"]]
        debt_usd = debt_raw / 10 ** lt["dec"] * lt["px"]
        if debt_usd < MIN_DEBT_USD:
            continue
        coll_in_loan = coll * v["price"] / 10 ** 36                    # collateral value in loan-token raw units
        hf = coll_in_loan * v["lltv"] / 1e18 / debt_raw
        if hf >= 1.8 or debt_usd > 2e8:
            continue
        if hf < 1.0:
            UNDER["morpho"] += 1
            UNDER["morpho_usd"] += debt_usd
            if hf >= 0.5:                      # kept for the shadow bidder only (partly liquidated loans come back)
                UNDER_LOANS.append({"p": "Morpho", "user": u, "hf": hf, "debt_usd": debt_usd,
                                    "coll_usd": coll_in_loan / 10 ** lt["dec"] * lt["px"], "lltv": v["lltv"] / 1e18,
                                    "csym": TOK[v["coll"]]["sym"], "lsym": lt["sym"],
                                    "mid": m, "coll": v["coll"], "loan": v["loan"], "oracle": v["oracle"]})
            continue
        loans.append({"p": "Morpho", "user": u, "hf": hf, "debt_usd": debt_usd,
                      "coll_usd": coll_in_loan / 10 ** lt["dec"] * lt["px"], "lltv": v["lltv"] / 1e18,
                      "csym": TOK[v["coll"]]["sym"], "lsym": lt["sym"],
                      "mid": m, "coll": v["coll"], "loan": v["loan"], "oracle": v["oracle"]})   # used by svr_shadow.py
    return loans


def morpho_after(loan, drop):
    sc, sl = shock(loan["csym"], drop), shock(loan["lsym"], drop)
    coll = loan["coll_usd"] * (1 - sc)
    debt = loan["debt_usd"] * (1 - sl)
    hf = coll * loan["lltv"] / max(debt, 1e-9)
    if hf >= 1.0:
        return None
    lif = min(1.15, 1 / (1 - 0.3 * (1 - loan["lltv"])))
    repay = min(debt, coll / lif)
    return {"p": "Morpho", "repay": repay, "bonus_usd": repay * (lif - 1), "seized": repay * lif,
            "coll": loan["csym"], "debt_tok": loan["lsym"], "tier": tier(loan["csym"]), "hf": hf,
            "auction": MORPHO_AUCTION, "bad_debt": max(0.0, debt - coll / lif)}


# ------------------------------------------------------------------ the model of us vs the competition
def our_numbers(o):
    """Net rupees if we win, rupees lost if we try and lose (same maths as bot/liquidator_v2.py)."""
    # we can't take a whole whale loan: our trade is at most MAX_TAKE_USD, and selling more collateral costs more
    take = min(o["repay"], MAX_TAKE_USD)
    f = take / o["repay"] if o["repay"] else 0
    impact = SWAP_COST[o["tier"]] + IMPACT_PER_10K[o["tier"]] * take / 10_000
    profit = o["bonus_usd"] * f - o["seized"] * f * impact - 0.05
    if profit <= 0:
        return None
    fee_usd = min(BID_SHARE * profit, MAX_FEE_INR / FX)
    net_inr = profit * FX * (1 - TAX) - fee_usd * FX - 0.01 * FX
    if net_inr < MIN_NET_USD * FX:
        return None
    loss_inr = fee_usd * FX * 250_000 / 700_000 + 0.01 * FX
    return net_inr, loss_inr


PW_SCALE = [1.0]


def p_win(repay, speed_mult):
    base = next(p for lim, p in P_WIN if repay < lim) * PW_SCALE[0]
    return min(P_CAP, base * speed_mult)


def simulate(opps, speed_mult, rng, budget=DAY_BUDGET_INR):
    # only loans worth trying matter (the rest are skipped by the bot at no cost)
    tr = []
    for o in opps:
        nums = our_numbers(o)
        if nums:
            tr.append((o["auction"], ROUTE_P[o["tier"]], p_win(o["repay"], speed_mult), nums[0], nums[1]))
    runs = RUNS if len(tr) < 300 else max(300, int(900_000 / len(tr)))
    totals, wins_list = [], []
    for _ in range(runs):
        lost = net = 0.0
        wins = 0
        order = tr[:]
        rng.shuffle(order)
        for auction, route_p, pw, win_inr, loss_inr in order:
            if rng.random() < auction or rng.random() >= route_p:
                continue                                    # auction-only (invisible) or no swap route: no cost
            if lost >= budget:
                break                                       # daily loss budget used up: bot pauses for the day
            if rng.random() < pw:
                net += win_inr
                wins += 1
            else:
                lost += loss_inr
                net -= loss_inr
        totals.append(net)
        wins_list.append(wins)
    totals.sort()
    q = lambda f: totals[min(len(totals) - 1, int(f * len(totals)))]
    return {"mean_inr": round(sum(totals) / len(totals)), "p10_inr": round(q(0.10)), "p50_inr": round(q(0.50)),
            "p90_inr": round(q(0.90)), "p_any_win": round(sum(1 for w in wins_list if w) / len(wins_list), 3),
            "mean_wins": round(sum(wins_list) / len(wins_list), 2)}


# ------------------------------------------------------------------ main
def main():
    t0 = time.time()
    root = C.ROOT
    cache = C.LOGS / "stress_loans.json"
    if "--reuse" in sys.argv and cache.exists():
        d = json.loads(cache.read_text())
        aave, morpho = d["aave"], d["morpho"]
        TOK.update(d["tok"])
        UNDER.update(d["under"])
        print("Reusing the loans read last time (logs/stress_loans.json).")
    else:
        aave, oracle = aave_loans(root)
        morpho = morpho_loans(root, oracle)
        tmp = cache.with_suffix(".tmp")
        tmp.write_text(json.dumps({"aave": aave, "morpho": morpho, "morpho_under": UNDER_LOANS, "tok": TOK,
                                   "under": UNDER, "t": time.time()}))
        tmp.replace(cache)                                   # atomic: svr_shadow.py may be reading it
        if "--snapshot" in sys.argv:                         # refresh the loan snapshot only (used by the timer)
            print(f"Snapshot saved: {len(aave):,} Aave + {len(morpho):,} Morpho loans ({time.time() - t0:.0f} s)")
            return
    weth = TOK.get(Web3.to_checksum_address("0x4200000000000000000000000000000000000006"), {}).get("px", 0)
    print(f"\nLoaded {len(aave):,} Aave and {len(morpho):,} Morpho loans near enough to matter "
          f"(health 1.0-1.8). ETH now ${weth:,.0f}. ({time.time() - t0:.0f} s)")
    print(f"Already underwater today (junk/bad debt, left out): Aave {UNDER['aave']} loans ${UNDER['aave_usd']:,.0f}, "
          f"Morpho {UNDER['morpho']} loans ${UNDER['morpho_usd']:,.0f}\n")
    rng = random.Random(42)
    out = {"made_ist": time.strftime("%d %b %Y %H:%M", time.gmtime(time.time() + 5.5 * 3600)), "eth_usd": weth,
           "fx": FX, "aave_loans": len(aave), "morpho_loans": len(morpho), "already_underwater": UNDER,
           "scenarios": [], "assumptions": {
               "btc_beta": BTC_BETA, "alt_beta": ALT_BETA, "aave_auction_share": AAVE_AUCTION,
               "morpho_auction_share": MORPHO_AUCTION, "p_win_by_size": [[str(l), p] for l, p in P_WIN],
               "p_cap": P_CAP, "speed_multipliers": SPEEDS, "route_p": ROUTE_P, "swap_cost": SWAP_COST,
               "tax": TAX, "bid_share": BID_SHARE, "max_fee_inr": MAX_FEE_INR, "day_budget_inr": DAY_BUDGET_INR,
               "min_net_usd": MIN_NET_USD, "runs": RUNS,
               "max_take_usd": MAX_TAKE_USD, "other_tokens_shock": 0, "impact_per_10k": IMPACT_PER_10K}}
    print(f"{'ETH drop':>8} {'ETH $':>7} | {'loans':>5} {'repayable $':>12} {'bonus pool $':>12} {'bad debt $':>10} | "
          f"{'open+route':>10} {'we try':>6}")
    for drop in DROPS:
        opps = [x for x in (aave_after(l, drop) for l in aave) if x] + [x for x in (morpho_after(l, drop) for l in morpho) if x]
        repay = sum(o["repay"] for o in opps)
        pool = sum(o["bonus_usd"] for o in opps)
        bad = sum(o.get("bad_debt", 0) for o in opps)
        open_pool = sum(o["bonus_usd"] * (1 - o["auction"]) * ROUTE_P[o["tier"]] for o in opps)
        tryable = [o for o in opps if our_numbers(o)]
        sc = {"drop_pct": drop, "eth_after": round(weth * (1 - drop / 100)), "n_loans": len(opps),
              "n_aave": sum(o["p"] == "Aave" for o in opps), "n_morpho": sum(o["p"] == "Morpho" for o in opps),
              "repayable_usd": round(repay), "bonus_pool_usd": round(pool), "bad_debt_usd": round(bad),
              "open_bonus_usd": round(open_pool), "n_we_would_try": len(tryable),
              "by_tier": {t: sum(1 for o in opps if o["tier"] == t) for t in "ABJ"},
              "by_size": {"<$1k": sum(1 for o in opps if o["repay"] < 1e3),
                          "$1k-10k": sum(1 for o in opps if 1e3 <= o["repay"] < 1e4),
                          "$10k+": sum(1 for o in opps if o["repay"] >= 1e4)},
              "top": sorted(({k: (round(v, 2) if isinstance(v, float) else v) for k, v in o.items()} for o in opps),
                            key=lambda o: -o["bonus_usd"])[:8],
              "speeds": {}}
        for name, mult in SPEEDS.items():
            sc["speeds"][name] = simulate(opps, mult, rng)
            sc["speeds"][name]["no_budget_limit"] = simulate(opps, mult, rng, budget=1e12)
        sc["sensitivity"] = {}
        for scale in (0.5, 0.25):                       # what if our real odds are half / a quarter of the model's
            PW_SCALE[0] = scale
            sc["sensitivity"][str(scale)] = {n: simulate(opps, SPEEDS[n], rng) for n in ("10 min (sudden crash)", "2 hours")}
        PW_SCALE[0] = 1.0
        out["scenarios"].append(sc)
        print(f"{drop:>7}% {sc['eth_after']:>7,} | {len(opps):>5} {repay:>12,.0f} {pool:>12,.0f} {bad:>10,.0f} | "
              f"{open_pool:>10,.0f} {len(tryable):>6}")
    print("\nWhat our bot would likely bring (rupees, after tax, fees and lost races; 3,000 simulated runs each):")
    print(f"{'ETH drop':>8} | " + " | ".join(f"{n[:22]:^30}" for n in SPEEDS))
    print(f"{'':>8} | " + " | ".join(f"{'chance win / median / mean':^30}" for _ in SPEEDS))
    for sc in out["scenarios"]:
        cells = []
        for n in SPEEDS:
            s = sc["speeds"][n]
            cells.append(f"{s['p_any_win'] * 100:>4.0f}% / {s['p50_inr']:>+7,} / {s['mean_inr']:>+7,}")
        print(f"{sc['drop_pct']:>7}% | " + " | ".join(f"{c:^30}" for c in cells))
    path = C.LOGS / "stress_test.json"
    path.write_text(json.dumps(out, indent=1))
    print(f"\nSaved {path}  ({time.time() - t0:.0f} s total)")
    print("MODEL ASSUMPTIONS (the loan data is real; these are estimates):")
    print(f"  Auctions take {AAVE_AUCTION:.0%} of Aave and {MORPHO_AUCTION:.0%} of Morpho liquidations (we can't win those).")
    print(f"  Our chance in one open race: {P_WIN[0][1]:.0%} under $1k, {P_WIN[1][1]:.0%} for $1k-10k, "
          f"{P_WIN[2][1]:.0%} above; x{SPEEDS['10 min (sudden crash)']} in a sudden crash (pros overloaded), "
          f"capped at {P_CAP:.0%}.")
    print(f"  BTC falls {BTC_BETA}x and other coins {ALT_BETA}x as much as ETH; stablecoins hold. "
          f"Junk collateral has no route; unknown coins have a route {ROUTE_P['B']:.0%} of the time.")


if __name__ == "__main__":
    main()
