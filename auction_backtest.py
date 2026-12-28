"""What could we have won in the PAST auctions? A backtest that does not depend on the shadow bidder having been
running (or listening on time): it rebuilds every Atlas auction liquidation from the chain itself.

    .venv/bin/python auction_backtest.py --hours 72        (about 3-6 minutes; read-only)

For every liquidation sent through the Atlas auction it reads, from the winning transaction:
  * exactly what was repaid and how much collateral was seized (the liquidation events),
  * the winner's bid (the WETH they unwrapped to pay it),
and then values the seized collateral the way OUR contract would have sold it, at that very block:
  * Uniswap V3 quotes (single pool, all fee tiers, and 2-hop via WETH) read at the block before the liquidation
    (needs an archive node: uses BASE_RPC_URL / Alchemy, roughly 30-40 compute units per liquidation),
  * minus our gas (about 350k + 500k per loan, at the auction's fixed 15 gwei).
Our MAX BID = sale proceeds - repaid - gas. If it is above the winner's bid, we could have won that auction
(bidding $1 more) and kept the difference. Uniswap only, so it is slightly conservative (no Aerodrome or aggregator).
"""
import argparse
import sys
import time
from collections import defaultdict
from pathlib import Path

import requests
from eth_abi import decode, encode
from web3 import Web3

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stress_test as ST            # noqa: E402
from bot import config as C        # noqa: E402

ATLAS = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"
MORPHO = ST.MORPHO.lower()
WETH = Web3.to_checksum_address("0x4200000000000000000000000000000000000006")
QUOTER = Web3.to_checksum_address("0x3d4e44Eb1374240CE5F1B871ab261CD16335B76a")
k = lambda s: "0x" + Web3.keccak(text=s).hex().removeprefix("0x")
T_MORPHO = k("Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)")
T_AAVE = k("LiquidationCall(address,address,address,uint256,uint256,address,bool)")
T_WITHDRAW = k("Withdrawal(address,uint256)")
GAS_PRICE = 15 * 10 ** 9
FX, TAX = float(C.USD_INR), ST.TAX

ap = argparse.ArgumentParser()
ap.add_argument("--hours", type=float, default=72)
a = ap.parse_args()
ARCHIVE_CANDIDATES = [u for u in (C.env("BASE_ARCHIVE_RPC"), C.env("BASE_FAST_RPC"), C.env("BASE_RPC_URL"),
                                    "https://base-rpc.publicnode.com", "https://mainnet.base.org") if u and u.startswith("http")]
ARCHIVE = None


def pick_archive(old_block):
    """First node that can still answer questions about an old block (needs 'archive' history)."""
    for u in ARCHIVE_CANDIDATES:
        try:
            r = requests.post(u, json={"jsonrpc": "2.0", "id": 1, "method": "eth_getBalance",
                                       "params": [ST.MC3, hex(old_block)]}, timeout=15).json()
            if "result" in r:
                return u
        except Exception:
            pass
    return None


def words(h):
    h = h.removeprefix("0x")
    return [int(h[i:i + 64], 16) for i in range(0, len(h) - len(h) % 64, 64)]


def addr(t):
    return Web3.to_checksum_address("0x" + t[-40:])


def mc_at(calls, block):
    """Multicall3 at a past block on the archive node. Returns bytes or None per call."""
    data = ST.sel("aggregate3((address,bool,bytes)[])") + encode(["(address,bool,bytes)[]"], [[(t, True, d) for t, d in calls]])
    body = {"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": ST.MC3, "data": "0x" + data.hex()}, hex(block)]}
    for _ in range(3):
        try:
            r = requests.post(ARCHIVE, json=body, timeout=20).json()
            if "result" in r:
                return [b if ok and b else None for ok, b in decode(["(bool,bytes)[]"], bytes.fromhex(r["result"][2:]))[0]]
        except Exception:
            pass
        time.sleep(1)
    return [None] * len(calls)


def best_sale(tok_in, tok_out, amount, block):
    """Most tok_out our contract's routes (Uniswap V3) would give for `amount` of tok_in at `block`."""
    if tok_in == tok_out or amount <= 0:
        return amount
    calls = [(QUOTER, ST.cd("quoteExactInputSingle((address,address,uint256,uint24,uint160))",
                            ["(address,address,uint256,uint24,uint160)"], [(tok_in, tok_out, int(amount), f, 0)]))
             for f in (100, 500, 3000, 10000)]
    if WETH not in (tok_in, tok_out):
        for f1 in (500, 3000):
            for f2 in (500, 3000):
                path = bytes.fromhex(tok_in[2:]) + f1.to_bytes(3, "big") + bytes.fromhex(WETH[2:]) + f2.to_bytes(3, "big") \
                       + bytes.fromhex(tok_out[2:])
                calls.append((QUOTER, ST.cd("quoteExactInput(bytes,uint256)", ["bytes", "uint256"], [path, int(amount)])))
    return max((int.from_bytes(b[:32], "big") for b in mc_at(calls, block) if b), default=0)


def main():
    global ARCHIVE
    head = int(ST.rpc("eth_blockNumber", []), 16)
    start = head - int(a.hours * 3600 / 0.2)
    ARCHIVE = pick_archive(start)
    if not ARCHIVE:
        sys.exit("No node with history back to the start of the window. Try a shorter --hours (e.g. 24).")
    print(f"Historical prices from: {ARCHIVE.split('//')[1].split('/')[0].split('.')[0]}... (key hidden)", flush=True)
    print(f"Scanning blocks {start:,} .. {head:,} ({a.hours:g} h) for Atlas auction liquidations ...", flush=True)
    logs, b = [], start
    while b <= head:
        e = min(b + 1999, head)
        logs += ST.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(e), "address": ST.MORPHO, "topics": [T_MORPHO]}])
        logs += ST.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(e), "address": ST.AAVE_POOL, "topics": [T_AAVE]}])
        b = e + 1
        time.sleep(0.03)
    by_tx = defaultdict(list)
    for lg in logs:
        by_tx[lg["transactionHash"]].append(lg)
    # token info + market params
    r = ST.mc([(ST.AAVE_POOL, ST.cd("ADDRESSES_PROVIDER()"))])
    prov = Web3.to_checksum_address("0x" + r[0][-20:].hex())
    oracle = Web3.to_checksum_address("0x" + ST.mc([(prov, ST.cd("getPriceOracle()"))])[0][-20:].hex())
    mids = sorted({lg["topics"][1] for lg in logs if lg["address"].lower() == MORPHO})
    mp = ST.mc([(ST.MORPHO, ST.cd("idToMarketParams(bytes32)", ["bytes32"], [bytes.fromhex(m[2:])])) for m in mids]) if mids else []
    mkt = {m: (Web3.to_checksum_address("0x" + p[12:32].hex()), Web3.to_checksum_address("0x" + p[44:64].hex()))
           for m, p in zip(mids, mp) if p}
    toks = {t for pair in mkt.values() for t in pair} | {WETH}
    toks |= {addr(lg["topics"][i]) for lg in logs if lg["address"].lower() != MORPHO for i in (1, 2)}
    ST.load_tokens(toks, oracle)
    eth_usd = ST.TOK[WETH]["px"] or 1300

    rows = []
    atlas_txs = [(h, l) for h, l in by_tx.items()]
    print(f"Checking {len(atlas_txs)} liquidation transactions for Atlas ...", flush=True)
    for txh, lgs in atlas_txs:
        tx = ST.rpc("eth_getTransactionByHash", [txh]) or {}
        if (tx.get("to") or "").lower() != ATLAS:
            continue
        rc = ST.rpc("eth_getTransactionReceipt", [txh]) or {}
        blk = int(lgs[0]["blockNumber"], 16)
        ts = int(ST.rpc("eth_getBlockByNumber", [hex(blk), False])["timestamp"], 16)
        repaid_usd = proceeds_usd = 0.0
        callers, n, pairs = set(), 0, set()
        for lg in lgs:
            d = words(lg["data"])
            if lg["address"].lower() == MORPHO:
                loan, coll = mkt.get(lg["topics"][1], (None, None))
                if not loan:
                    continue
                callers.add(("0x" + lg["topics"][2][-40:]).lower())
                repaid, seized = d[0], d[2]                    # repaidAssets, seizedAssets
            else:
                coll, loan = addr(lg["topics"][1]), addr(lg["topics"][2])
                callers.add(("0x" + format(d[2], "064x")[-40:]).lower())
                repaid, seized = d[0], d[1]                    # debtToCover, liquidatedCollateralAmount
            lt = ST.TOK.get(loan, {"dec": 18, "px": 0})
            out = best_sale(coll, loan, seized, blk - 1)
            repaid_usd += repaid / 10 ** lt["dec"] * (lt["px"] or 0)
            proceeds_usd += out / 10 ** lt["dec"] * (lt["px"] or 0)
            n += 1
            pairs.add(f"{ST.TOK.get(coll, {}).get('sym', '?')}->{lt.get('sym', '?')}")
        if not n:
            continue
        gas_usd = (350_000 + 500_000 * n) * GAS_PRICE / 1e18 * eth_usd
        our_max = proceeds_usd - repaid_usd - gas_usd
        bid_eth = sum(words(x["data"])[0] for x in rc.get("logs", [])
                      if x["address"].lower() == WETH.lower() and x["topics"] and x["topics"][0] == T_WITHDRAW
                      and ("0x" + x["topics"][1][-40:]).lower() in callers) / 1e18
        rows.append({"t": ts, "pairs": ",".join(sorted(pairs)), "n": n, "repaid": repaid_usd, "proceeds": proceeds_usd,
                     "gas": gas_usd, "our_max": our_max, "bid": bid_eth * eth_usd if bid_eth else None})
        time.sleep(0.05)

    rows.sort(key=lambda r: r["t"])
    print(f"\nAtlas auction liquidations found: {len(rows)}   (values in USD; Rs = after {TAX:.1%} tax at Rs {FX:.0f}/$)\n")
    print(f"{'time (IST)':<16}{'pair':<18}{'loans':>5}{'repaid':>10}{'sale-repay':>11}{'our max':>9}{'winner':>9}{'edge':>8}")
    wins, total_edge, comparable = 0, 0.0, []
    for r in rows:
        when = time.strftime("%d %b %H:%M:%S", time.gmtime(r["t"] + 5.5 * 3600))
        edge = (r["our_max"] - r["bid"]) if r["bid"] is not None else None
        if edge is not None:
            comparable.append((r["our_max"], r["bid"]))
            if edge > 0:
                wins += 1
                total_edge += edge
        f = lambda v: f"${v:,.0f}" if v is not None else "n/a"
        print(f"{when:<16}{r['pairs'][:17]:<18}{r['n']:>5}{f(r['repaid']):>10}{f(r['proceeds'] - r['repaid']):>11}"
              f"{f(r['our_max']):>9}{f(r['bid']):>9}{(f'{edge:+,.0f}' if edge is not None else 'n/a'):>8}")
    vis = [r for r in rows if r["bid"] is not None]
    print("\nSUMMARY")
    print(f"  Auctions with a visible winning bid: {len(vis)}   winners paid in total: ${sum(r['bid'] for r in vis):,.0f}")
    print(f"  Our max bid above the winner's (we could have won): {wins} of {len(comparable)}")
    print(f"  Profit if we had bid $1 above the winner in those: about ${total_edge:,.0f} before tax "
          f"(about Rs {total_edge * FX * (1 - TAX):,.0f} after tax)")
    if comparable:
        print("\n  BID POLICY (we always bid this share of our max bid)")
        print(f"  {'share':>6} {'won':>5} {'profit before tax':>18} {'after tax (Rs)':>16}")
        for s in [x / 100 for x in range(50, 100, 5)]:
            won = [(m, w) for m, w in comparable if m > 0 and m * s > w]
            prof = sum(m * (1 - s) for m, _ in won)
            print(f"  {s:>6.0%} {len(won):>5} {f'${prof:,.0f}':>18} {f'Rs {prof * FX * (1 - TAX):,.0f}':>16}")
    print("\n  Notes: Uniswap V3 quotes only (no Aerodrome/aggregators), so our max bid is a little conservative.")
    print("  This assumes we saw every auction in time; the shadow bidder (v8) is what tests that part.")


if __name__ == "__main__":
    main()
