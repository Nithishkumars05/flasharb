"""Why did we miss it?  For every real Morpho liquidation on Base in the last N hours, this explains WHY our bot
didn't take it, in plain words.

    .venv/bin/python why_missed.py --hours 24          (about 1-3 minutes)
    .venv/bin/python why_missed.py --tx 0xabc...       (explain one liquidation transaction only)

For each liquidation it checks:
  1. The market: collateral -> loan token, LLTV, liquidation bonus, and what kind of price oracle it uses
     (Chainlink-style feeds our fast gate can watch, or something else).
  2. The winning transaction: who sent it, and whether the PRICE UPDATE happened inside the SAME transaction or
     block as the liquidation (an oracle-auction / OEV bundle, e.g. FastLane Atlas). If so, nobody outside the
     auction could have seen the loan go underwater before it was already liquidated.
  3. The borrower's health factor 1 block, ~1 minute and ~5 minutes BEFORE the liquidation (historical state).
     If it was already below 1.0 for a while, it was an open race that we should have been able to see.
  4. Our side: is the market and the borrower in our bot's borrower index, and did our bot log anything about them.

Read-only. Logs come from free public nodes. The few historical state reads (about 10 per liquidation) use your
BASE_RPC_URL (Alchemy, archive data) because public nodes don't keep old state: roughly 300 compute units per
liquidation, which is nothing against the monthly allowance.
"""
import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path

import requests
from web3 import Web3

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bot import config as C  # noqa: E402

MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
AAVE_POOL = "0xA238Dd80C259a72e81d7e4664a9801593F98d1c5"
WETH = "0x4200000000000000000000000000000000000006"
OURS = (C.env("LIQUIDATOR_V2_ADDRESS") or "").lower()   # your deployed LiquidatorV2
KNOWN = {"0x583dcfef0d240dc80753f0f0b26513fee27d9b77": "FastLane Atlas (oracle-auction contract)"}


def topic(sig):
    return "0x" + Web3.keccak(text=sig).hex().removeprefix("0x")


T_LIQ = topic("Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)")
T_ANSWER = topic("AnswerUpdated(int256,uint256,uint256)")         # Chainlink aggregator price update
T_NEWROUND = topic("NewTransmission(uint32,int192,address,uint32,int192[],bytes,uint32,bytes32,uint40)")
STABLE = {"USDC", "USDBC", "USDT", "DAI", "USDS", "GHO", "USDE", "PYUSD", "USDT0", "EURC"}
PUBLIC = ["https://base-rpc.publicnode.com", "https://mainnet.base.org"]
ARCHIVE = [u for u in [C.env("BASE_RPC_URL")] if u] + PUBLIC
FX = C.USD_INR
MIN_DEBT_USD = float(C.env("V2_MIN_DEBT_USD", 20.0, float))

ap = argparse.ArgumentParser()
ap.add_argument("--hours", type=float, default=24)
ap.add_argument("--tx", default="", help="explain only this liquidation transaction hash")
ap.add_argument("--max", type=int, default=15, help="explain at most this many (largest first)")
a = ap.parse_args()


# ------------------------------------------------------------------ small RPC helpers
def rpc(method, params, urls=PUBLIC, tries=6):
    last = None
    for k in range(tries):
        url = urls[k % len(urls)]
        try:
            j = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                              timeout=25).json()
            if "error" in j:
                raise RuntimeError(str(j["error"])[:160])
            return j["result"]
        except Exception as e:
            last = e
            time.sleep(0.5 * (k + 1))
    raise RuntimeError(str(last)[:160])


def sel(sig):
    return Web3.keccak(text=sig).hex().removeprefix("0x")[:8]


def call(to, sig, args_hex="", block="latest", archive=False):
    blk = block if isinstance(block, str) else hex(block)
    return rpc("eth_call", [{"to": Web3.to_checksum_address(to), "data": "0x" + sel(sig) + args_hex}, blk],
               ARCHIVE if archive else PUBLIC, tries=4)


def words(h):
    h = h.removeprefix("0x")
    return [int(h[i:i + 64], 16) for i in range(0, len(h) - len(h) % 64, 64)]


def addr(w):
    return Web3.to_checksum_address("0x" + format(w, "040x")[-40:])


def pad(x):
    return x.lower().removeprefix("0x").rjust(64, "0")


def safe(f, default=None):
    try:
        return f()
    except Exception:
        return default


tok_cache = {}
AAVE_ORACLE = None


def tok(t):
    t = Web3.to_checksum_address(t)
    if t in tok_cache:
        return tok_cache[t]
    dec = safe(lambda: words(call(t, "decimals()"))[0], 18)
    sym = "?"
    raw = safe(lambda: bytes.fromhex(call(t, "symbol()").removeprefix("0x")), b"")
    try:
        if len(raw) >= 96:
            sym = raw[64:64 + int.from_bytes(raw[32:64], "big")].decode(errors="ignore")
        elif raw:
            sym = raw[:32].rstrip(b"\0").decode(errors="ignore")
    except Exception:
        pass
    px = safe(lambda: words(call(AAVE_ORACLE, "getAssetPrice(address)", pad(t)))[0] / 1e8, 0.0) if AAVE_ORACLE else 0.0
    if not px and sym.upper().replace(".E", "") in STABLE:
        px = 1.0
    tok_cache[t] = (dec, sym or "?", px)
    return tok_cache[t]


# ------------------------------------------------------------------ Morpho market + oracle
mkt_cache = {}


def market(mid):
    if mid in mkt_cache:
        return mkt_cache[mid]
    w = words(call(MORPHO, "idToMarketParams(bytes32)", pad(mid)))
    m = {"loan": addr(w[0]), "coll": addr(w[1]), "oracle": addr(w[2]), "irm": addr(w[3]), "lltv": w[4]}
    m["lif"] = min(1.15, 1 / (1 - 0.3 * (1 - m["lltv"] / 1e18)))
    m["ldec"], m["lsym"], m["lpx"] = tok(m["loan"])
    m["cdec"], m["csym"], _ = tok(m["coll"])
    # oracle type: MorphoChainlinkOracleV2 exposes BASE_FEED_1/2 and QUOTE_FEED_1/2
    feeds, watch = [], set()
    for f in ("BASE_FEED_1()", "BASE_FEED_2()", "QUOTE_FEED_1()", "QUOTE_FEED_2()"):
        r = safe(lambda f=f: call(m["oracle"], f))
        if r is None:
            continue
        fa = addr(words(r)[0]) if words(r) else None
        if not fa or int(fa, 16) == 0:
            continue
        ag = safe(lambda: addr(words(call(fa, "aggregator()"))[0]))
        desc = "?"
        d = safe(lambda: bytes.fromhex(call(fa, "description()").removeprefix("0x")), b"")
        if len(d) >= 96:
            desc = d[64:64 + int.from_bytes(d[32:64], "big")].decode(errors="ignore")
        feeds.append({"role": f[:-2], "feed": fa, "agg": ag, "desc": desc})
        watch |= {fa.lower()} | ({ag.lower()} if ag else set())
    std = safe(lambda: call(m["oracle"], "BASE_FEED_1()")) is not None
    m["feeds"], m["watch"] = feeds, watch
    m["oracle_kind"] = ("Chainlink-style feeds (MorphoChainlinkOracleV2)" if std and feeds else
                        "standard oracle with no feeds (fixed rate / vault price only)" if std else
                        "CUSTOM oracle (not the standard Chainlink adapter)")
    mkt_cache[mid] = m
    return m


def health_at(mid, user, m, block):
    """(HF, debt USD, oracle price) at a past block, from the archive node. Interest since the market's last update
    is ignored, so the HF shown can be a hair (~0.1%) too high."""
    pos = words(call(MORPHO, "position(bytes32,address)", pad(mid) + pad(user), block, archive=True))
    mk = words(call(MORPHO, "market(bytes32)", pad(mid), block, archive=True))
    price = words(call(m["oracle"], "price()", "", block, archive=True))[0]
    bshares, coll = pos[1], pos[2]
    tba, tbs = mk[2], mk[3]
    debt = -(-bshares * (tba + 1) // (tbs + 10 ** 6)) if bshares else 0
    max_borrow = coll * price // 10 ** 36 * m["lltv"] // 10 ** 18
    hf = max_borrow / debt if debt else 99.0
    return hf, debt / 10 ** m["ldec"] * (m["lpx"] or 0), price


# ------------------------------------------------------------------ our side
def our_index():
    p = C.ROOT / "gate-base-24h" / "morpho_borrowers.json"
    if not p.exists():
        return None
    try:
        d = json.loads(p.read_text())
        return {k.lower(): {u.lower() for u in v} for k, v in d.get("pairs", {}).items()}
    except Exception:
        return None


def our_events():
    out = {}
    p = C.LOGS / "v2_events.jsonl"
    if p.exists():
        for line in p.read_text().splitlines():
            try:
                e = json.loads(line)
            except Exception:
                continue
            u = str(e.get("user", "")).lower()
            if u:
                out.setdefault(u, Counter())[e.get("kind", "?")] += 1
    return out


# ------------------------------------------------------------------ main
def explain(lg, t_head, head, idx, evs):
    blk = int(lg["blockNumber"], 16)
    mid = lg["topics"][1].lower()
    user = Web3.to_checksum_address("0x" + lg["topics"][3][-40:])
    caller = "0x" + lg["topics"][2][-40:]
    d = words(lg["data"])
    m = market(mid)
    repaid = d[0] / 10 ** m["ldec"] * (m["lpx"] or 0)
    bad = d[3] / 10 ** m["ldec"] * (m["lpx"] or 0)
    bonus = repaid * (m["lif"] - 1)
    when = time.strftime("%d %b %H:%M:%S", time.gmtime(t_head - (head - blk) * 0.2 + 5.5 * 3600))
    txh = lg["transactionHash"]
    tx = safe(lambda: rpc("eth_getTransactionByHash", [txh]), {}) or {}
    rc = safe(lambda: rpc("eth_getTransactionReceipt", [txh]), {}) or {}
    to = (tx.get("to") or "?").lower()
    li = int(lg["logIndex"], 16)

    # --- was the price pushed inside the same transaction, or earlier in the same block?
    tx_logs = rc.get("logs", [])
    before = [x for x in tx_logs if int(x["logIndex"], 16) < li]
    same_tx_price = [x for x in before if x["topics"] and x["topics"][0] in (T_ANSWER, T_NEWROUND)]
    same_tx_feed = [x for x in before if x["address"].lower() in m["watch"]]
    emitters = Counter(x["address"].lower() for x in before)
    blk_updates = safe(lambda: rpc("eth_getLogs", [{"fromBlock": hex(blk), "toBlock": hex(blk), "topics": [T_ANSWER]}]), []) or []
    my_tx_i = int(lg["transactionIndex"], 16)
    same_blk_feed = [x for x in blk_updates if x["address"].lower() in m["watch"] and int(x["transactionIndex"], 16) < my_tx_i]

    # --- health factor before the liquidation
    hist = {}
    for label, back in (("1 block before", 1), ("~1 min before", 300), ("~5 min before", 1500)):
        hist[label] = safe(lambda back=back: health_at(mid, user, m, blk - back))
    hf1 = hist["1 block before"][0] if hist["1 block before"] else None
    price_now = safe(lambda: words(call(m["oracle"], "price()", "", blk, archive=True))[0])
    price_before = hist["1 block before"][2] if hist["1 block before"] else None
    price_jump = (price_now / price_before - 1) * 100 if price_now and price_before else None

    # --- our side
    in_mkt = None if idx is None else mid in idx
    in_user = None if idx is None else user.lower() in idx.get(mid, set())
    seen = evs.get(user.lower())

    # --- verdict
    jumped = price_jump is not None and abs(price_jump) > 0.001
    if to == OURS:
        verdict = "WE WON THIS ONE."
    elif repaid < 1 and not bad:
        verdict = "DUST: under $1 repaid, a clean-up of leftovers. Worth nothing; ignore."
    elif (same_tx_price or same_tx_feed) and not (hf1 is not None and hf1 < 1.0):
        verdict = ("AUCTION-ONLY: the price update that made this loan liquidatable arrived INSIDE the winner's own "
                   "transaction (an oracle-extractable-value bundle). Before that transaction the loan was still "
                   "healthy, so no outside bot - however fast - could have seen it. Only joining that auction wins these.")
    elif same_blk_feed:
        verdict = ("RACE IN THE SAME BLOCK: the price feed updated earlier in this same block and the winner landed "
                   "right behind it. Winnable only by reacting to the feed instantly with a high enough tip.")
    elif hf1 is not None and hf1 >= 1.0 and jumped:
        verdict = ("AUCTION-ONLY (very likely): the loan was healthy one block earlier and the oracle price changed in "
                   "this same block, but not through a Chainlink feed we can see (custom or auction-delivered price). "
                   "An outside bot gets no warning before the liquidation.")
    elif hf1 is not None and 1.0 <= hf1 < 1.003:
        verdict = ("BORDERLINE: health was right at about 1.0 just before (it tipped over from interest or a tiny "
                   "move). Winnable in principle, but only by checking this loan every block.")
    elif hf1 is not None and hf1 < 1.0:
        mins = ("for 5+ minutes" if hist["~5 min before"] and hist["~5 min before"][0] < 1 else
                "for about 1-5 minutes" if hist["~1 min before"] and hist["~1 min before"][0] < 1 else
                "for under a minute")
        if repaid and repaid < MIN_DEBT_USD:
            why = f"its debt (${repaid:,.0f}) is under our ${MIN_DEBT_USD:.0f} minimum, so we skip it on purpose."
        elif in_mkt is False:
            why = "this MARKET is not in our bot's borrower index, so we never checked it. FIXABLE: add the market."
        elif in_user is False:
            why = ("this BORROWER is not in our startup index. If they borrowed after the bot started, the live "
                   "borrower scan should have added them; if not, the index is incomplete. FIXABLE: rebuild the index.")
        elif m["oracle_kind"].startswith("CUSTOM"):
            why = ("it uses a custom oracle our fast gate can't watch, so only the slow loop (every few minutes for "
                   "healthy-looking loans) would catch it. FIXABLE: check these markets more often.")
        else:
            why = ("we track this market and borrower, yet our bot didn't act. Most likely our last check had it as "
                   "healthy and it wasn't re-checked in time (check scheduling), or the swap route failed silently.")
        verdict = f"OPEN RACE we missed: the loan was liquidatable {mins} before it was taken, and {why}"
    else:
        verdict = "UNCLEAR: couldn't read the history (archive node didn't answer). Re-run later or check by hand."

    # --- print
    print("=" * 100)
    print(f"{when} IST   Morpho   {m['csym']} -> {m['lsym']}   repaid ${repaid:,.0f}   "
          f"bonus {(m['lif'] - 1) * 100:.1f}% = about ${bonus:,.0f} (Rs {bonus * FX:,.0f}) before swap/gas/bid"
          + (f"   BAD DEBT ${bad:,.0f}" if bad else ""))
    print(f"  tx {txh}")
    print(f"  sent by {tx.get('from', '?')} to {to} {('= ' + KNOWN[to]) if to in KNOWN else ''}")
    print(f"  liquidator (Morpho 'caller') {caller}")
    print(f"  market {mid}   LLTV {m['lltv'] / 1e16:.1f}%")
    print(f"  oracle {m['oracle']}: {m['oracle_kind']}")
    for f in m["feeds"]:
        print(f"     {f['role']:<13} {f['desc'][:40]:<40} feed {f['feed']}")
    print(f"  borrower {user}")
    for label, v in hist.items():
        print(f"     health {label:<15} " + (f"{v[0]:.4f}  (debt ${v[1]:,.0f})" if v else "n/a"))
    if price_jump is not None:
        print(f"     oracle price change across the liquidation block: {price_jump:+.3f}%")
    print(f"  price update inside the winner's tx: {'YES' if (same_tx_price or same_tx_feed) else 'no'}"
          f"   | this market's feed updated earlier in the same block: {'YES' if same_blk_feed else 'no'}")
    if emitters:
        top = ", ".join(f"{k[:10]}..x{n}" for k, n in emitters.most_common(4))
        print(f"  events in the winner's tx before the liquidation: {sum(emitters.values())} (from {top})")
    print(f"  our bot: market in index: {fmt(in_mkt)} | borrower in index: {fmt(in_user)} | "
          f"our logs about this borrower: {dict(seen) if seen else 'none'}")
    print(f"  VERDICT: {verdict}")
    return verdict.split(":")[0]


def fmt(x):
    return "unknown (no index file)" if x is None else ("yes" if x else "NO")


def main():
    global AAVE_ORACLE
    prov = "0x" + call(AAVE_POOL, "ADDRESSES_PROVIDER()")[-40:]
    AAVE_ORACLE = "0x" + call(prov, "getPriceOracle()")[-40:]
    head = int(rpc("eth_blockNumber", []), 16)
    t_head = int(rpc("eth_getBlockByNumber", [hex(head), False])["timestamp"], 16)
    logs = []
    if a.tx:
        rc = rpc("eth_getTransactionReceipt", [a.tx])
        logs = [x for x in rc["logs"] if x["address"].lower() == MORPHO.lower() and x["topics"][0] == T_LIQ]
        print(f"Explaining {len(logs)} Morpho liquidation(s) in tx {a.tx}")
    else:
        start = head - int(a.hours * 3600 / 0.2)
        print(f"Scanning blocks {start:,} .. {head:,} ({a.hours:g} h) for Morpho liquidations on Base ...")
        b = start
        while b <= head:
            e = min(b + 1999, head)
            logs += rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(e), "address": MORPHO, "topics": [T_LIQ]}])
            b = e + 1
            time.sleep(0.03)
        print(f"Found {len(logs)} Morpho liquidations.")
    if not logs:
        return
    idx, evs = our_index(), our_events()
    if idx is None:
        print("(Our borrower index file wasn't found, so 'in index' can't be checked.)")

    def size(lg):
        m = safe(lambda: market(lg["topics"][1].lower()))
        return words(lg["data"])[0] / 10 ** m["ldec"] * (m["lpx"] or 0) if m else 0

    logs.sort(key=size, reverse=True)
    kinds = Counter()
    for lg in logs[: a.max]:
        try:
            kinds[explain(lg, t_head, head, idx, evs)] += 1
        except Exception as e:
            print(f"  (couldn't explain {lg['transactionHash']}: {str(e)[:120]})")
        time.sleep(0.1)
    print("=" * 100)
    print("SUMMARY:")
    for k, n in kinds.most_common():
        print(f"  {n} x {k}")
    print("\nAUCTION-ONLY = can't be won by speed (only by joining that auction).  OPEN RACE = winnable; "
          "the reason shown is what to fix.")


if __name__ == "__main__":
    main()
