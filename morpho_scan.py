"""Morpho history scan: every Morpho Blue liquidation on Base over the last 12 months.
Answers: how many, how big, and how many could a public bot like ours actually reach?

    .venv/bin/python morpho_scan.py            # last 12 months   (about 15-40 min)
    .venv/bin/python morpho_scan.py --days 90  # shorter test     (about 5-10 min)

Read-only. Free public nodes only: no Alchemy, no key, no money. Safe to run while the bot runs.
Resumable: Ctrl+C saves progress in gate-base-24h/morpho_state.json; run the same command to continue.
Output: gate-base-24h/morpho_liquidations.csv and a printed summary.

How each liquidation is classed (by the price-feed contracts of that market's oracle):
  bundled     - the price update is inside the SAME transaction (oracle auction, like Aave's SVR): unreachable
  same-block  - price update earlier in the same block: someone was already queued, very hard to beat
  race        - liquidation 1+ blocks after the last price update: a public speed race, OUR target
  no-feed     - no push-feed update found in the last hour (interest build-up, or a non-Chainlink oracle):
                usually slow and open to anyone
"""
import argparse
import csv
import json
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests
from web3 import Web3

MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
AAVE_ORACLE = "0x2Cc0Fc26eD4563A5ce5e8bdcfe1A2878676Ae156"
DEPLOY_BLOCK = 13_900_000            # Morpho Blue reached Base in mid-2024; scanning starts no earlier than this
PUBLIC = ["https://base-rpc.publicnode.com", "https://base.api.pocket.network",
          "https://rpc.degenprotocol.io/base", "https://rpc.nodeflare.app/base/public"]
CHUNK, MIN_SPLIT, LOOKBACK = 10_000, 250, 1_800      # LOOKBACK: 1,800 blocks = 1 hour
TOO_BIG = ("too many", "limit", "exceed", "range", "response size", "10000", "query returned more")
GATE = Path("gate-base-24h")
STATE = GATE / "morpho_state.json"
OUT = GATE / "morpho_liquidations.csv"
FX, TAX = 92.98, 0.312
IST = timezone(timedelta(hours=5, minutes=30))

LIQ_TOPIC = Web3.keccak(text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)").hex()
LIQ_TOPIC = "0x" + LIQ_TOPIC.removeprefix("0x")
sel = lambda sig: Web3.keccak(text=sig)[:4].hex().removeprefix("0x")

ap = argparse.ArgumentParser()
ap.add_argument("--days", type=int, default=365)
args = ap.parse_args()
GATE.mkdir(exist_ok=True)
_local = threading.local()


def post(url, method, params, timeout=25):
    if not hasattr(_local, "s"):
        _local.s = requests.Session()
    r = _local.s.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=timeout)
    if r.status_code == 429:
        raise RuntimeError("rate limited 429")
    r.raise_for_status()
    j = r.json()
    if "error" in j:
        raise RuntimeError(str(j["error"])[:200])
    return j["result"]


def public(method, params, idx=0):
    last = None
    for k in range(len(PUBLIC) * 2):
        try:
            return post(PUBLIC[(idx + k) % len(PUBLIC)], method, params)
        except Exception as e:
            last = e
            time.sleep(0.4 * (k + 1))
    raise RuntimeError(last)


def call(to, data, idx=0):
    """eth_call at the latest block; returns hex string without 0x, or None if it reverts."""
    try:
        return public("eth_call", [{"to": to, "data": "0x" + data}, "latest"], idx)[2:]
    except Exception:
        return None


def ts(block):
    return int(public("eth_getBlockByNumber", [hex(block), False], block % 4)["timestamp"], 16)


def block_at(t, lo, hi):
    while lo < hi:
        mid = (lo + hi) // 2
        if ts(mid) < t:
            lo = mid + 1
        else:
            hi = mid
    return lo


def get_logs(flt, a, b, idx):
    """getLogs with automatic range splitting when a node says the range is too big."""
    errors = []
    for k in range(len(PUBLIC) * 2):
        try:
            return post(PUBLIC[(idx + k) % len(PUBLIC)], "eth_getLogs", [dict(flt, fromBlock=hex(a), toBlock=hex(b))])
        except Exception as e:
            msg = str(e).lower(); errors.append(msg)
            limited = "429" in msg or "rate" in msg or "too many requests" in msg
            if not limited and any(t in msg for t in TOO_BIG) and b - a + 1 > MIN_SPLIT:
                m = (a + b) // 2
                return get_logs(flt, a, m, idx + 1) + get_logs(flt, m + 1, b, idx + 2)
            time.sleep(0.5 * (k + 1))
    raise RuntimeError(f"{a}-{b}: {errors[-1] if errors else '?'}")


def fetch_liqs(a, b, idx):
    out = []
    for lg in get_logs({"address": MORPHO, "topics": [LIQ_TOPIC]}, a, b, idx):
        d = lg["data"][2:]
        word = lambda i: int(d[64 * i:64 * i + 64], 16)
        out.append({"block": int(lg["blockNumber"], 16), "log": int(lg["logIndex"], 16), "tx": lg["transactionHash"],
                    "market": lg["topics"][1], "caller": "0x" + lg["topics"][2][-40:],
                    "borrower": "0x" + lg["topics"][3][-40:], "repaid": str(word(0)), "seized": str(word(2)),
                    "bad_debt": str(word(3))})
    return out


def addr(h):
    return "0x" + h[24:64] if h and len(h) >= 64 and int(h[:64], 16) else None


def symbol_dec(token):
    s = call(token, sel("symbol()"))
    try:
        ln = int(s[64:128], 16); sym = bytes.fromhex(s[128:128 + 2 * ln]).decode(errors="ignore")
    except Exception:
        sym = bytes.fromhex(s[:64]).rstrip(b"\0").decode(errors="ignore") if s else token[:8]
    d = call(token, sel("decimals()"))
    return sym or token[:8], int(d[:64], 16) if d else 18


def market_info(mid, idx):
    """Loan/collateral token, LLTV, and the aggregator contracts whose events mean 'price updated'."""
    h = call(MORPHO, sel("idToMarketParams(bytes32)") + mid[2:].rjust(64, "0"), idx)
    if not h:
        return None
    loan, coll, oracle = "0x" + h[24:64], "0x" + h[88:128], "0x" + h[152:192]
    lltv = int(h[256:320], 16) / 1e18
    sources = set()
    for f in ("BASE_FEED_1()", "BASE_FEED_2()", "QUOTE_FEED_1()", "QUOTE_FEED_2()"):
        feed = addr(call(oracle, sel(f), idx))
        if not feed:
            continue
        agg = addr(call(feed, sel("aggregator()"), idx))
        sources.add((agg or feed).lower())
    lsym, ldec = symbol_dec(loan)
    csym, _ = symbol_dec(coll)
    p = call(AAVE_ORACLE, sel("getAssetPrice(address)") + loan[2:].rjust(64, "0"), idx)
    usd = int(p[:64], 16) / 1e8 if p and int(p[:64], 16) else (1.0 if "USD" in lsym.upper() else 0.0)
    return {"loan": loan, "coll": coll, "oracle": oracle, "lltv": lltv, "sources": sorted(sources),
            "lsym": lsym, "ldec": ldec, "csym": csym, "loan_usd": usd}


def classify(ev, m, idx):
    if not m or not m["sources"]:
        return "no-feed", ""
    b = ev["block"]
    logs = get_logs({"address": m["sources"]}, max(b - LOOKBACK, 0), b, idx)
    before = [lg for lg in logs if (int(lg["blockNumber"], 16), int(lg["logIndex"], 16)) < (b, ev["log"])]
    if not before:
        return "no-feed", ""
    last = max(before, key=lambda lg: (int(lg["blockNumber"], 16), int(lg["logIndex"], 16)))
    ub = int(last["blockNumber"], 16)
    if last["transactionHash"] == ev["tx"]:
        return "bundled", 0
    if ub == b:
        return "same-block", 0
    return "race", b - ub


def lif(lltv):
    return min(1.15, 1 / (0.3 * lltv + 0.7))


def main():
    st = json.loads(STATE.read_text()) if STATE.exists() else {}
    if st.get("days") != args.days:
        st = {}
    if "first" not in st:
        head = int(public("eth_blockNumber", []), 16)
        print("Finding the start block (about 1 min)...", flush=True)
        first = max(DEPLOY_BLOCK, block_at(ts(head) - args.days * 86400, DEPLOY_BLOCK, head))
        st = {"days": args.days, "first": first, "head": head, "done": [], "events": [], "markets": {}, "classes": {}}
    first, head = st["first"], st["head"]

    # 1) all Liquidate events
    done = set(st["done"]); events = st["events"]
    todo = [s for s in range(first, head + 1, CHUNK) if s not in done]
    total = len(range(first, head + 1, CHUNK))
    print(f"Step 1/3: finding liquidations in blocks {first:,}..{head:,} ({len(todo):,} of {total:,} ranges to go)", flush=True)
    pool = ThreadPoolExecutor(max_workers=10)
    failed = []
    try:
        futs = {pool.submit(fetch_liqs, s, min(s + CHUNK - 1, head), i): s for i, s in enumerate(todo)}
        for n, f in enumerate(as_completed(futs), 1):
            try:
                events += f.result(); done.add(futs[f])
            except Exception:
                failed.append(futs[f])
            if n % 100 == 0:
                st["done"], st["events"] = sorted(done), events; STATE.write_text(json.dumps(st))
                print(f"\r  ranges {len(done):,}/{total:,} | liquidations so far {len(events):,}", end="", flush=True)
    except KeyboardInterrupt:
        pool.shutdown(wait=False, cancel_futures=True)
        st["done"], st["events"] = sorted(done), events; STATE.write_text(json.dumps(st))
        raise SystemExit("\nStopped; progress saved. Run the same command to continue.")
    st["done"], st["events"] = sorted(done), events; STATE.write_text(json.dumps(st))
    print(f"\n  found {len(events):,} liquidations" + (f" ({len(failed)} ranges failed: run again to retry)" if failed else ""))
    if not events:
        return

    # 2) market details (tokens, LLTV, price feeds)
    mk = st["markets"]
    need = sorted({e["market"] for e in events} - set(mk))
    print(f"Step 2/3: reading {len(need)} markets' tokens and price feeds", flush=True)
    with ThreadPoolExecutor(max_workers=8) as p:
        for mid, info in zip(need, p.map(lambda a: market_info(a[1], a[0]), enumerate(need))):
            mk[mid] = info
    st["markets"] = mk; STATE.write_text(json.dumps(st))

    # 3) where was the last price update before each liquidation?
    cl = st["classes"]
    left = [e for e in events if f'{e["tx"]}:{e["log"]}' not in cl]
    print(f"Step 3/3: checking the price update before each liquidation ({len(left):,} to go)", flush=True)
    pool = ThreadPoolExecutor(max_workers=10)
    try:
        futs = {pool.submit(classify, e, mk.get(e["market"]), i): e for i, e in enumerate(left)}
        for n, f in enumerate(as_completed(futs), 1):
            e = futs[f]
            try:
                cl[f'{e["tx"]}:{e["log"]}'] = f.result()
            except Exception:
                pass
            if n % 100 == 0:
                st["classes"] = cl; STATE.write_text(json.dumps(st))
                print(f"\r  checked {n:,}/{len(left):,}", end="", flush=True)
    except KeyboardInterrupt:
        pool.shutdown(wait=False, cancel_futures=True)
        st["classes"] = cl; STATE.write_text(json.dumps(st))
        raise SystemExit("\nStopped; progress saved. Run the same command to continue.")
    st["classes"] = cl; STATE.write_text(json.dumps(st))

    # timestamps for months: interpolate from a few sampled blocks
    t_first, t_head = ts(first), ts(head)
    when = lambda b: datetime.fromtimestamp(t_first + (b - first) * (t_head - t_first) / max(head - first, 1), IST)

    rows = []
    for e in sorted(events, key=lambda x: (x["block"], x["log"])):
        m = mk.get(e["market"]) or {}
        c = cl.get(f'{e["tx"]}:{e["log"]}')
        if not c or not m:
            continue
        repaid = int(e["repaid"]) / 10 ** m["ldec"]
        repaid_usd = repaid * m["loan_usd"]
        bonus_usd = repaid_usd * (lif(m["lltv"]) - 1)
        rows.append({"date": when(e["block"]).strftime("%Y-%m-%d"), "block": e["block"], "tx": e["tx"],
                     "pair": f'{m["csym"]}/{m["lsym"]}', "lltv": round(m["lltv"], 3), "class": c[0],
                     "delay_blocks": c[1], "repaid_usd": round(repaid_usd, 2), "bonus_usd": round(bonus_usd, 2),
                     "bad_debt": int(e["bad_debt"]) > 0, "caller": e["caller"]})
    with OUT.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)

    # ---------------- summary
    print("\n" + "=" * 92)
    print(f"MORPHO ON BASE, last {args.days} days: {len(rows):,} liquidations, repaid ${sum(r['repaid_usd'] for r in rows):,.0f}, "
          f"bonus ${sum(r['bonus_usd'] for r in rows):,.0f}")
    names = {"bundled": "bundled with price update (auction, unreachable)",
             "same-block": "same block as price update (very hard)",
             "race": "public race, 1+ blocks later (OUR TARGET)",
             "no-feed": "no push update in last hour (slow / interest / other oracle)"}
    by = defaultdict(list)
    for r in rows:
        by[r["class"]].append(r)
    print(f"\n{'class':<62}{'count':>7}{'share':>7}{'bonus $':>13}")
    for k in ("bundled", "same-block", "race", "no-feed"):
        g = by.get(k, [])
        print(f"{names[k]:<62}{len(g):>7}{100 * len(g) / len(rows):>6.0f}%{sum(r['bonus_usd'] for r in g):>13,.0f}")
    reach = by.get("race", []) + by.get("no-feed", [])
    print(f"\nReachable for a public bot (race + no-feed): {len(reach):,} = {100 * len(reach) / len(rows):.0f}% "
          f"(Aave on Base in our tests: about 27%)")
    race = by.get("race", [])
    if race:
        d = Counter("1 block" if r["delay_blocks"] == 1 else "2-5" if r["delay_blocks"] <= 5 else
                    "6-25" if r["delay_blocks"] <= 25 else "26+" for r in race)
        print("Race delay after the price update (1 block = 0.2 s): " +
              ", ".join(f"{k}: {d.get(k, 0)}" for k in ("1 block", "2-5", "6-25", "26+")))

    big = [r for r in reach if r["bonus_usd"] >= 20]
    print(f"\nReachable with bonus >= $20 (worth a trade): {len(big):,}, bonus ${sum(r['bonus_usd'] for r in big):,.0f}")
    print(f"  if we won ALL of them: about Rs {sum(r['bonus_usd'] for r in big) * 0.85 * FX * (1 - TAX):,.0f} net after "
          f"swap costs (~15%) and tax (upper limit, like the Aave 16.6 lakh figure)")

    print(f"\n{'month':<9}{'all':>6}{'reachable':>11}{'reachable bonus $':>19}")
    mon = defaultdict(lambda: [0, 0, 0.0])
    for r in rows:
        x = mon[r["date"][:7]]; x[0] += 1
        if r["class"] in ("race", "no-feed"):
            x[1] += 1; x[2] += r["bonus_usd"]
    for k in sorted(mon):
        print(f"{k:<9}{mon[k][0]:>6}{mon[k][1]:>11}{mon[k][2]:>19,.0f}")

    print("\nTop pairs (reachable bonus):")
    pb = defaultdict(lambda: [0, 0.0])
    for r in reach:
        pb[r["pair"]][0] += 1; pb[r["pair"]][1] += r["bonus_usd"]
    for p, (n, v) in sorted(pb.items(), key=lambda x: -x[1][1])[:8]:
        print(f"  {p:<28}{n:>6} liquidations  ${v:>10,.0f}")
    callers = Counter(r["caller"] for r in reach)
    print(f"\nCompetition: {len(callers)} different liquidator contracts won the reachable ones; top 3 took "
          f"{100 * sum(n for _, n in callers.most_common(3)) / max(len(reach), 1):.0f}%")
    print(f"\nSaved: {OUT}")


if __name__ == "__main__":
    main()
