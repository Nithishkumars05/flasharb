"""Why didn't the shadow bidder foresee the auction liquidations?  For every liquidation that went through the Atlas
auction in the window, this checks each step of the shadow bidder's chain and says where it broke:

  1. which price feed (aggregator) was updated inside the winning transaction,
  2. whether the shadow bidder received and logged an auction for that feed around that time (and what it concluded),
  3. whether our feed map links that feed to the liquidated market / asset,
  4. whether the liquidated borrower is in our loan snapshot, and at what health (the snapshot keeps health 1.0-1.8).

    .venv/bin/python svr_diag.py --hours 24          (about 2-3 minutes; free public nodes only, no Alchemy)

Read-only. Writes nothing except its printout.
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
MORPHO = ST.MORPHO.lower()
k = lambda s: "0x" + ST.Web3.keccak(text=s).hex().removeprefix("0x")
T_MORPHO = k("Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)")
T_AAVE = k("LiquidationCall(address,address,address,uint256,uint256,address,bool)")
T_ANSWER = k("AnswerUpdated(int256,uint256,uint256)")
T_TRANSMIT = k("NewTransmission(uint32,int192,address,uint32,int192[],bytes,int192,bytes32,uint40)")

ap = argparse.ArgumentParser()
ap.add_argument("--hours", type=float, default=24)
ap.add_argument("--max", type=int, default=20, help="most liquidations to explain (largest first)")
a = ap.parse_args()


def words(h):
    h = h.removeprefix("0x")
    return [int(h[i:i + 64], 16) for i in range(0, len(h) - len(h) % 64, 64)]


def addr(t):
    return ("0x" + t[-40:]).lower()


def main():
    head = int(ST.rpc("eth_blockNumber", []), 16)
    start = head - int(a.hours * 3600 / 0.2)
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

    # Morpho market params (loan token) and token prices, to size each liquidation
    r = ST.mc([(ST.AAVE_POOL, ST.cd("ADDRESSES_PROVIDER()"))])
    prov = Web3.to_checksum_address("0x" + r[0][-20:].hex())
    oracle = Web3.to_checksum_address("0x" + ST.mc([(prov, ST.cd("getPriceOracle()"))])[0][-20:].hex())
    mids = sorted({lg["topics"][1] for lg in logs if lg["address"].lower() == MORPHO})
    mp = ST.mc([(ST.MORPHO, ST.cd("idToMarketParams(bytes32)", ["bytes32"], [bytes.fromhex(m[2:])])) for m in mids]) if mids else []
    mkt = {}
    for m, p in zip(mids, mp):
        if p:
            mkt[m] = {"loan": Web3.to_checksum_address("0x" + p[12:32].hex()),
                      "coll": Web3.to_checksum_address("0x" + p[44:64].hex()),
                      "oracle": Web3.to_checksum_address("0x" + p[76:96].hex())}
    toks = {v["loan"] for v in mkt.values()} | {v["coll"] for v in mkt.values()}
    toks |= {Web3.to_checksum_address(addr(lg["topics"][i])) for lg in logs if lg["address"].lower() != MORPHO for i in (1, 2)}
    ST.load_tokens(toks, oracle)
    TOK = dict(ST.TOK)

    rows = []
    for txh, lgs in by_tx.items():
        tx = ST.rpc("eth_getTransactionByHash", [txh]) or {}
        if (tx.get("to") or "").lower() != ATLAS:
            continue
        rc = ST.rpc("eth_getTransactionReceipt", [txh]) or {}
        blk = int(lgs[0]["blockNumber"], 16)
        ts = int(ST.rpc("eth_getBlockByNumber", [hex(blk), False])["timestamp"], 16)
        aggs = sorted({x["address"].lower() for x in rc.get("logs", []) if x["topics"] and x["topics"][0] in (T_ANSWER, T_TRANSMIT)})
        emit = {}                                       # every contract that emitted an event in the tx -> its first event id
        for x in rc.get("logs", []):
            if x["topics"]:
                emit.setdefault(x["address"].lower(), x["topics"][0][:10])
        items = []
        for lg in lgs:
            d = words(lg["data"])
            if lg["address"].lower() == MORPHO:
                m = lg["topics"][1]
                t = TOK.get(mkt.get(m, {}).get("loan", ""), {"dec": 18, "px": 0, "sym": "?"})
                c = TOK.get(mkt.get(m, {}).get("coll", ""), {"sym": "?"})
                items.append({"p": "Morpho", "user": addr(lg["topics"][3]), "mid": m, "pair": f"{c.get('sym', '?')}->{t.get('sym', '?')}",
                              "repaid": d[0] / 10 ** t["dec"] * (t["px"] or 0)})
            else:
                col, dbt = Web3.to_checksum_address(addr(lg["topics"][1])), Web3.to_checksum_address(addr(lg["topics"][2]))
                t, c = TOK.get(dbt, {"dec": 18, "px": 0, "sym": "?"}), TOK.get(col, {"sym": "?"})
                items.append({"p": "Aave", "user": addr(lg["topics"][3]), "col": col, "dbt": dbt,
                              "pair": f"{c.get('sym', '?')}->{t.get('sym', '?')}", "repaid": d[0] / 10 ** t["dec"] * (t["px"] or 0)})
        rows.append({"tx": txh, "t": ts, "aggs": aggs, "emit": emit, "items": items, "repaid": sum(i["repaid"] for i in items)})
        time.sleep(0.05)
    print(f"Atlas auction liquidation transactions: {len(rows)}", flush=True)
    if not rows:
        return

    # shadow records
    recs = []
    p = C.LOGS / "svr_shadow.jsonl"
    t0 = time.time() - a.hours * 3600 - 120
    if p.exists():
        for line in p.read_text().splitlines():
            try:
                x = json.loads(line)
            except Exception:
                continue
            if x.get("t", 0) >= t0:
                recs.append(x)
    by_agg = defaultdict(list)
    for x in recs:
        by_agg[str(x.get("aggregator") or "").lower()].append(x)
    print(f"Shadow records in the window: {len(recs)} (feeds seen: {len(by_agg)})", flush=True)

    # our loan book and feed map (same code as the shadow bidder)
    import svr_shadow as SH
    book = SH.Book()
    book.maybe_reload()
    snap_m = {(l["mid"], l["user"].lower()): l for l in book.morpho}
    snap_a = {l["user"].lower(): l for l in book.aave}

    verdicts = defaultdict(int)
    for r_ in sorted(rows, key=lambda x: -x["repaid"])[:a.max]:
        when = time.strftime("%d %b %H:%M:%S", time.gmtime(r_["t"] + 5.5 * 3600))
        print("=" * 110)
        print(f"{when} IST  repaid ${r_['repaid']:,.0f}  tx {r_['tx']}")
        for i in r_["items"]:
            print(f"   {i['p']:<6} {i['pair']:<22} borrower {i['user']}  repaid ${i['repaid']:,.0f}"
                  + (f"  market {i['mid'][:18]}…" if i["p"] == "Morpho" else ""))
        # step 1: feed updated in the tx. SVR feeds may use other event formats, so also match ANY contract that emitted
        # an event in the tx against the aggregators named in the auctions we received
        if not r_["aggs"]:
            r_["aggs"] = sorted(set(r_["emit"]) & set(by_agg))
            if r_["aggs"]:
                print(f"   1. (no standard price event; matched an auctioned feed among the tx's event emitters)")
        if not r_["aggs"]:
            print("   1. price update in the tx: NOT IDENTIFIED. Contracts that emitted events in the tx (address: event id):")
            for ad, tp in list(r_["emit"].items())[:12]:
                print(f"        {ad}: {tp}")
            near_any = [x for x in recs if -40 <= r_["t"] - x.get("t", 0) <= 10]
            print(f"      shadow records from 40 s before to 10 s after: {len(near_any)}")
            for x in near_any[-6:]:
                print(f"        {r_['t'] - x['t']:+.1f} s  feed {str(x.get('aggregator'))[:42]}  move {x.get('price_move_pct', '?')}%  "
                      f"under {x.get('n_liquidatable', 0)}  note: {str(x.get('note', '-'))[:60]}")
            verdicts["price update not identified in tx"] += 1
            continue
        print(f"   1. feed(s) updated in the tx: {', '.join(r_['aggs'])}")
        # step 2: did we get the auction?
        near = [x for ag in r_["aggs"] for x in by_agg.get(ag, []) if -40 <= r_["t"] - x.get("t", 0) <= 10]
        anyday = sum(len(by_agg.get(ag, [])) for ag in r_["aggs"])
        if not near:
            print(f"   2. shadow auction record for that feed near this time: NONE  (records for that feed in the whole window: {anyday})")
            verdicts["auction not received/logged" if anyday == 0 else "auction for this update not logged"] += 1
            reason_done = True
        else:
            for x in sorted(near, key=lambda z: z["t"])[-3:]:
                print(f"   2. shadow record {r_['t'] - x['t']:+.1f} s before landing: mode {x.get('mode', 'snapshot')} | "
                      f"matched by {x.get('matched_by', '?')} | move {x.get('price_move_pct', '?')}% | "
                      f"candidates {x.get('candidates', '?')} | went under {x.get('n_liquidatable', 0)} | note: {x.get('note', '-')}")
            reason_done = False
        # step 3 + 4: feed map and snapshot
        tg = []
        for ag in r_["aggs"]:
            t_, how, _ = book.targets(ag)
            tg += [(t, how) for t in t_]
        for i in r_["items"]:
            if i["p"] == "Morpho":
                linked = [t for t, _ in tg if t[0] == "morpho" and t[1] == i["mid"]]
                inmkt = sum(1 for l in book.morpho if l["mid"] == i["mid"])
                snap = snap_m.get((i["mid"], i["user"]))
            else:
                linked = [t for t, _ in tg if t[0] == "aave" and t[1] in (i["col"], i["dbt"])]
                inmkt = None
                snap = snap_a.get(i["user"])
            how = tg[0][1] if tg else "no match"
            print(f"   3. feed map links this feed to this {'market' if i['p'] == 'Morpho' else 'asset'}: "
                  f"{'YES' if linked else 'NO'} (feed matched by {how}; feed reaches {len(tg)} market/asset entries)"
                  + (f" | loans of this market in snapshot: {inmkt}" if inmkt is not None else ""))
            if snap:
                cand = "yes" if snap.get("hf", 9) < 1.6 else "NO (health above 1.6)"
                print(f"   4. borrower in snapshot: YES, health {snap.get('hf', '?')} at snapshot time | used as a candidate: {cand}")
            else:
                print("   4. borrower in snapshot: NO (snapshot keeps health 1.0-1.8 only; new borrowers are added live)")
            if not reason_done:
                if not linked:
                    verdicts["feed map does not link feed to market/asset"] += 1
                elif not snap:
                    verdicts["borrower not in snapshot"] += 1
                elif snap.get("hf", 9) >= 1.6:
                    verdicts["borrower above candidate health"] += 1
                else:
                    verdicts["borrower checked but not found liquidatable (valuation)"] += 1
                reason_done = True
    print("=" * 110)
    print("WHERE THE CHAIN BROKE (first failing step per liquidation):")
    for v, n in sorted(verdicts.items(), key=lambda z: -z[1]):
        print(f"   {n:>3} x {v}")


if __name__ == "__main__":
    main()
