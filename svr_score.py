"""Phase 0 scorecard: compares what svr_shadow.py WOULD have bid with what the real Atlas winners actually paid.

    .venv/bin/python svr_score.py --hours 24        (about 1-3 minutes; free public nodes only)

For every liquidation that went through the Atlas auction contract in the window it finds:
  * which borrowers were liquidated and how much was repaid,
  * the winning bid (read from the WETH the winner unwrapped to pay it; shown as "not visible" if paid another way),
  * whether our shadow bidder had foreseen those loans, and our break-even bid for that auction.
The key number is the EDGE = our break-even bid minus the winner's bid:
  positive -> we could have outbid the winner and still made money (about that many dollars, before tax);
  negative -> the winner paid more than the deal was worth to us, so we'd have lost that auction (or lost money).
Read-only.
"""
import argparse
import json
import sys
import time
from collections import defaultdict
from pathlib import Path

from web3 import Web3

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stress_test as ST            # noqa: E402
from bot import config as C        # noqa: E402

ATLAS = "0x583dcfef0d240dc80753f0f0b26513fee27d9b77"
MORPHO = ST.MORPHO
WETH = "0x4200000000000000000000000000000000000006"
T_MORPHO = ST.Web3.keccak(text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)").hex()
T_AAVE = ST.Web3.keccak(text="LiquidationCall(address,address,address,uint256,uint256,address,bool)").hex()
T_WITHDRAW = ST.Web3.keccak(text="Withdrawal(address,uint256)").hex()
fix = lambda h: "0x" + h.removeprefix("0x")
T_MORPHO, T_AAVE, T_WITHDRAW = fix(T_MORPHO), fix(T_AAVE), fix(T_WITHDRAW)
FX = float(C.USD_INR)

ap = argparse.ArgumentParser()
ap.add_argument("--hours", type=float, default=24)
a = ap.parse_args()


def words(h):
    h = h.removeprefix("0x")
    return [int(h[i:i + 64], 16) for i in range(0, len(h) - len(h) % 64, 64)]


def main():
    head = int(ST.rpc("eth_blockNumber", []), 16)
    start = head - int(a.hours * 3600 / 0.2)
    print(f"Scanning blocks {start:,} .. {head:,} ({a.hours:g} h) for liquidations sent through the Atlas auction ...")
    logs = []
    b = start
    while b <= head:
        e = min(b + 1999, head)
        logs += ST.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(e), "address": MORPHO, "topics": [T_MORPHO]}])
        logs += ST.rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(e), "address": ST.AAVE_POOL, "topics": [T_AAVE]}])
        b = e + 1
        time.sleep(0.03)
    # prices / decimals
    r = ST.mc([(ST.AAVE_POOL, ST.cd("ADDRESSES_PROVIDER()"))])
    prov = Web3.to_checksum_address("0x" + r[0][-20:].hex())
    oracle = Web3.to_checksum_address("0x" + ST.mc([(prov, ST.cd("getPriceOracle()"))])[0][-20:].hex())
    mids = sorted({lg["topics"][1] for lg in logs if lg["address"].lower() == MORPHO.lower()})
    mp = ST.mc([(MORPHO, ST.cd("idToMarketParams(bytes32)", ["bytes32"], [bytes.fromhex(m[2:])])) for m in mids]) if mids else []
    loan_of = {m: Web3.to_checksum_address("0x" + p[12:32].hex()) for m, p in zip(mids, mp) if p}
    aave_debt = {Web3.to_checksum_address("0x" + lg["topics"][2][-40:]) for lg in logs if lg["address"].lower() == ST.AAVE_POOL.lower()}
    ST.load_tokens(set(loan_of.values()) | aave_debt | {Web3.to_checksum_address(WETH)}, oracle)
    eth_usd = ST.TOK[Web3.to_checksum_address(WETH)]["px"] or 1400
    # group by transaction, keep only those sent to Atlas
    by_tx = defaultdict(list)
    for lg in logs:
        by_tx[lg["transactionHash"]].append(lg)
    rows = []
    for txh, lgs in by_tx.items():
        tx = ST.rpc("eth_getTransactionByHash", [txh]) or {}
        if (tx.get("to") or "").lower() != ATLAS:
            continue
        rc = ST.rpc("eth_getTransactionReceipt", [txh]) or {}
        blk = int(lgs[0]["blockNumber"], 16)
        ts = int(ST.rpc("eth_getBlockByNumber", [hex(blk), False])["timestamp"], 16)
        borrowers, callers, repaid = set(), set(), 0.0
        for lg in lgs:
            d = words(lg["data"])
            if lg["address"].lower() == MORPHO.lower():
                borrowers.add(("0x" + lg["topics"][3][-40:]).lower())
                callers.add(("0x" + lg["topics"][2][-40:]).lower())
                t = ST.TOK.get(loan_of.get(lg["topics"][1], ""), {"dec": 18, "px": 0})
            else:
                borrowers.add(("0x" + lg["topics"][3][-40:]).lower())
                callers.add(("0x" + format(d[2], "064x")[-40:]).lower())
                t = ST.TOK.get(Web3.to_checksum_address("0x" + lg["topics"][2][-40:]), {"dec": 18, "px": 0})
            repaid += d[0] / 10 ** t["dec"] * t["px"]
        bid_eth = sum(words(x["data"])[0] for x in rc.get("logs", [])
                      if x["address"].lower() == WETH and x["topics"] and x["topics"][0] == T_WITHDRAW
                      and ("0x" + x["topics"][1][-40:]).lower() in callers) / 1e18
        rows.append({"tx": txh, "t": ts, "block": blk, "borrowers": borrowers, "repaid": repaid,
                     "bid_usd": bid_eth * eth_usd if bid_eth else None})
        time.sleep(0.05)
    # our shadow records
    shadow = []
    p = C.LOGS / "svr_shadow.jsonl"
    if p.exists():
        t0 = time.time() - a.hours * 3600
        for line in p.read_text().splitlines():
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if rec.get("t", 0) >= t0:
                shadow.append(rec)
    seen_with_loans = [s for s in shadow if s.get("n_liquidatable")]
    print(f"\nShadow bidder: {len(shadow)} Base auctions received, {len(seen_with_loans)} where it found loans going under.")
    print(f"Atlas auction liquidations on-chain: {len(rows)} transactions.\n")
    print(f"{'time (IST)':<15}{'repaid':>10}{'winner bid':>12}{'our max bid':>13}{'edge':>10}  foreseen?")
    edges, wins, comparable = [], 0, []
    for r_ in sorted(rows, key=lambda x: x["t"]):
        match = None
        for s in shadow:
            if -1.5 <= r_["t"] - s.get("t", 0) <= 15 and r_["borrowers"] & ({l["user"].lower() for l in s.get("loans", [])} | {u.lower() for u in s.get("users", [])}):
                match = s if not match or s.get("max_bid_usd", 0) > match.get("max_bid_usd", 0) else match
        when = time.strftime("%d %b %H:%M:%S", time.gmtime(r_["t"] + 5.5 * 3600))
        bid = r_["bid_usd"]
        mx = (match.get("max_bid_sim_usd") or match.get("max_bid_usd")) if match else None   # full simulation if we have it
        edge = (mx - bid) if (mx is not None and bid is not None) else None
        if edge is not None:
            edges.append(edge)
            comparable.append((mx, bid))
            wins += edge > 0
        f = (lambda v: f"${v:,.0f}" if v is not None else "n/a")
        print(f"{when:<15}{f(r_['repaid']):>10}{f(bid):>12}{f(mx):>13}{(f'${edge:+,.0f}' if edge is not None else 'n/a'):>10}  "
              f"{'yes' if match else 'NO'}")
    print("\nSUMMARY")
    fore = sum(1 for r_ in rows if any(-1.5 <= r_["t"] - s.get("t", 0) <= 15 and
                                       r_["borrowers"] & ({l["user"].lower() for l in s.get("loans", [])} | {u.lower() for u in s.get("users", [])}) for s in shadow))
    print(f"  Foreseen by the shadow bidder: {fore} of {len(rows)} auction liquidations")
    vis = [r_ for r_ in rows if r_["bid_usd"] is not None]
    if vis:
        print(f"  Winning bids visible for {len(vis)}: total ${sum(r_['bid_usd'] for r_ in vis):,.0f}")
    if edges:
        gain = sum(e for e in edges if e > 0)
        print(f"  Auctions we could have won profitably (edge > 0): {wins} of {len(edges)} comparable")
        print(f"  Profit if we had just outbid the winner in those: about ${gain:,.0f} before tax "
              f"(about Rs {gain * FX * (1 - ST.TAX):,.0f} after 31.2% tax)")
    # bid-policy backtest: if we had always bid f x our break-even, how many would we have won, and for how much?
    pairs = [(mx, bid) for mx, bid in comparable if mx and bid is not None]
    if pairs:
        print("\n  BID POLICY BACKTEST (we bid this share of our break-even in every auction)")
        print(f"  {'share':>6} {'won':>5} {'profit before tax':>20} {'after 31.2% tax (Rs)':>22}")
        best = None
        for f in [x / 100 for x in range(30, 100, 5)]:
            won = [(mx, bid) for mx, bid in pairs if mx * f > bid]
            prof = sum(mx * (1 - f) for mx, _ in won)
            best = max(best or (0, 0, 0), (prof, f, len(won)))
            print(f"  {f:>6.0%} {len(won):>5} {f'${prof:,.0f}':>20} {f'Rs {prof * FX * (1 - ST.TAX):,.0f}':>22}")
        print(f"  Best fixed share: {best[1]:.0%} ({best[2]} wins, ${best[0]:,.0f} before tax). "
              f"Ceiling if we had bid $1 above each winner: "
              f"${sum(mx - bid for mx, bid in pairs if mx > bid):,.0f} before tax.")
    print("  Edge > 0 means our break-even bid beat the winner's bid. Several days of data are needed before deciding.")


if __name__ == "__main__":
    main()
