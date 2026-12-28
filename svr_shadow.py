"""Phase 0: SVR / Atlas SHADOW BIDDER for Base. Listens to the real Chainlink SVR liquidation auctions and works out,
for every auction, which loans the new price makes liquidatable, what they are worth, and what we WOULD bid.
It never bids, never signs, never sends a transaction and needs no deposit.

    .venv/bin/python svr_shadow.py            (runs until stopped; normally run by systemd as svr-shadow.service)
    .venv/bin/python svr_shadow.py --once 120 (listen for 120 seconds, print what arrived, then exit: a quick test)

Output:
  logs/svr_raw_YYYY-MM-DD.jsonl   every message received from the auction feed, exactly as sent (for later study)
  logs/svr_shadow.jsonl           one line per auction we could analyse: feed, price move, loans that go under,
                                  bonus on offer, our estimated profit and the bids we would have placed
Score it against what the real winners paid with:  .venv/bin/python svr_score.py --hours 24

How it works:
  * Feed: Chainlink's searcher WebSocket (wss://svr-bid-endpoint.chain.link/ws/solver), method solver_subscribe with
    "userOperations". Each notification carries an auction_id and the pending price update with hints (the feed's
    aggregator address and the new median price).
  * Loans: the snapshot written by stress_test.py (logs/stress_loans.json: every Aave and Morpho loan with health
    1.0-1.8, token by token). A systemd timer refreshes it every 6 hours with  stress_test.py --snapshot.
  * Feed map: which Aave assets and Morpho markets read each aggregator (built from on-chain data at start-up and
    whenever the snapshot changes).
  * For each auction: new price / current price = ratio; re-price the loans that use that feed; list those that fall
    below health 1.0; value the bonus, swap cost and gas; "max bid" = the most we could pay and still break even.
Read-only. Uses free public nodes for the few on-chain reads.
"""
import asyncio
import json
import math
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import websockets
from web3 import Web3

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stress_test as ST            # noqa: E402  (reuses its RPC helpers, token info and liquidation maths)
import svr_live                     # noqa: E402  (live, precise valuation with real selling quotes)
from bot import config as C        # noqa: E402

WS_URL = C.env("SVR_WS_URL", "wss://svr-bid-endpoint.chain.link/ws/solver")
CHAIN_ID = 8453
DAPP_CONTROL = C.env("SVR_DAPP_CONTROL", "0xa5E1a36938769cbd5a26f5e19D8FCB379f597c83").lower()
ATLAS = "0x583dcFef0D240DC80753F0F0B26513feE27D9B77"
SNAP = C.LOGS / "stress_loans.json"
OUT = C.LOGS / "svr_shadow.jsonl"
IST = timezone(timedelta(hours=5, minutes=30))
SOLVER_GAS = 1_200_000          # gas we assume our solver operation would use (winners used 1-3M for big bundles)
MAX_TAKE_USD = 1e12             # no slice cap here: in an auction the whole liquidation is taken at once
BID_SHARES = (0.3, 0.5, 0.7)    # bids we record as "what we'd have offered": 30/50/70% of our break-even bid
WETH = Web3.to_checksum_address("0x4200000000000000000000000000000000000006")


def now_ist():
    return datetime.now(IST)


# ------------------------------------------------------------------ loans and feed map
class Book:
    def __init__(self):
        self.mtime = 0.0
        self.aave, self.morpho = [], []
        self.by_agg: dict[str, list] = {}       # aggregator or proxy (lower) -> [("aave", asset) | ("morpho", mid, role)]
        self.desc: dict[str, str] = {}          # aggregator (lower) -> description, cached
        self.by_desc: dict[str, list] = {}      # "btc / usd" -> targets (fallback when the SVR aggregator differs)
        self.desc_key: dict[str, str] = {}      # "btc / usd" -> one protocol price proxy with that description
        self.base: dict[str, int] = {}          # feed address (lower) -> its price when the loan snapshot was loaded

    def maybe_reload(self):
        if not SNAP.exists():
            print("No loan snapshot yet (logs/stress_loans.json). Run: .venv/bin/python stress_test.py --snapshot")
            return
        m = SNAP.stat().st_mtime
        if m == self.mtime:
            return
        d = json.loads(SNAP.read_text())
        ST.TOK.update(d["tok"])                 # v7: no clear() - analyses may be reading it in other threads
        self.aave, self.morpho = d["aave"], d["morpho"] + d.get("morpho_under", [])   # v7: + partly liquidated loans
        if self.morpho and "mid" not in self.morpho[0]:
            print("Loan snapshot is from an older stress_test.py (no market ids). Morpho is skipped until the next "
                  "refresh: .venv/bin/python stress_test.py --snapshot")
            self.morpho = []
        self.build_map()
        self.mtime = m
        age = (time.time() - d.get("t", m)) / 3600
        print(f"[{now_ist():%H:%M:%S}] loan snapshot: {len(self.aave):,} Aave + {len(self.morpho):,} Morpho loans "
              f"(made {age:.1f} h ago); {len(self.by_agg):,} price feeds mapped", flush=True)

    def build_map(self):
        by = {}
        # Aave: asset -> Aave oracle source (Chainlink proxy) -> aggregator
        r = ST.mc([(ST.AAVE_POOL, ST.cd("ADDRESSES_PROVIDER()"))])
        prov = Web3.to_checksum_address("0x" + r[0][-20:].hex())
        oracle = Web3.to_checksum_address("0x" + ST.mc([(prov, ST.cd("getPriceOracle()"))])[0][-20:].hex())
        assets = sorted({a for l in self.aave for a, _ in l["c"] + l["d"]})
        src = ST.mc([(oracle, ST.cd("getSourceOfAsset(address)", ["address"], [Web3.to_checksum_address(a)])) for a in assets])
        proxies = {a: Web3.to_checksum_address("0x" + b[-20:].hex()) for a, b in zip(assets, src) if b}
        aggs = ST.mc([(p, ST.cd("aggregator()")) for p in proxies.values()])
        descs = ST.mc([(p, ST.cd("description()")) for p in proxies.values()])
        bydesc = {}
        for (a, p), g, dsc in zip(proxies.items(), aggs, descs):
            for key in {p.lower(), ("0x" + g[-20:].hex()).lower() if g else None} - {None}:
                by.setdefault(key, []).append(("aave", a, None, p))          # p = the address Aave's oracle reads
            if dsc:
                bydesc.setdefault(ST.sym_of(dsc).strip().lower(), []).append(("aave", a, None, p))
                self.desc_key.setdefault(ST.sym_of(dsc).strip().lower(), p.lower())
        # Morpho: market oracle -> BASE/QUOTE feeds (proxies) -> aggregators
        oracles = {}
        for l in self.morpho:
            oracles.setdefault(l["oracle"], set()).add(l["mid"])
        calls, idx = [], []
        for o in oracles:
            for f in ("BASE_FEED_1()", "BASE_FEED_2()", "QUOTE_FEED_1()", "QUOTE_FEED_2()"):
                calls.append((o, ST.cd(f)))
                idx.append((o, "base" if f.startswith("BASE") else "quote"))
        res = ST.mc(calls)
        feeds = [(o, role, Web3.to_checksum_address("0x" + b[-20:].hex())) for (o, role), b in zip(idx, res)
                 if b and int.from_bytes(b[-20:], "big")]
        aggs = ST.mc([(f, ST.cd("aggregator()")) for _, _, f in feeds]) if feeds else []
        descs = ST.mc([(f, ST.cd("description()")) for _, _, f in feeds]) if feeds else []
        for (o, role, f), g, dsc in zip(feeds, aggs, descs):
            for key in {f.lower(), ("0x" + g[-20:].hex()).lower() if g else None} - {None}:
                for mid in oracles[o]:
                    by.setdefault(key, []).append(("morpho", mid, role, f))     # f = the feed Morpho's oracle reads
            if dsc:
                self.desc_key.setdefault(ST.sym_of(dsc).strip().lower(), f.lower())
                for mid in oracles[o]:
                    bydesc.setdefault(ST.sym_of(dsc).strip().lower(), []).append(("morpho", mid, role, f))
        self.by_agg = by
        # prices at snapshot time: the loans' USD values were measured at these prices, so an auction's new price is
        # compared with THESE (not with the live price, which may already include the update being auctioned)
        keys = list(by)
        ans = ST.mc([(Web3.to_checksum_address(k), ST.cd("latestAnswer()")) for k in keys])
        self.base = {k: int.from_bytes(v[:32], "big", signed=True) for k, v in zip(keys, ans) if v}
        self.by_desc = {k: list(dict.fromkeys(v)) for k, v in bydesc.items() if k and k != "?"}

    def targets(self, agg: str):
        """Loans that read this feed. SVR auctions name their own aggregator, which can differ from the one behind a
        protocol's price proxy, so fall back to matching the feed's description (e.g. "BTC / USD")."""
        t = self.by_agg.get(agg.lower())
        if t:
            return t, "address", self.base.get(agg.lower())
        if agg.lower() not in self.desc:
            r = ST.mc([(Web3.to_checksum_address(agg), ST.cd("description()"))])[0]
            self.desc[agg.lower()] = ST.sym_of(r).strip().lower() if r else ""
        d = self.desc[agg.lower()]
        t = self.by_desc.get(d, [])
        base = None
        pk = self.desc_key.get(d)
        if t and pk and self.base.get(pk):
            # the SVR aggregator may use other decimals: convert the snapshot price into its units
            r = ST.mc([(Web3.to_checksum_address(agg), ST.cd("latestAnswer()")),
                       (Web3.to_checksum_address(pk), ST.cd("latestAnswer()"))])
            a_now, p_now = (int.from_bytes(x[:32], "big", signed=True) if x else 0 for x in r)
            if a_now > 0 and p_now > 0:
                base = self.base[pk] * 10 ** round(math.log10(a_now / p_now))
        return t, (f"description '{d}'" if d else "unknown"), base


# ------------------------------------------------------------------ message parsing (defensive: format may vary)
def find(obj, names):
    """First value whose key (case-insensitive, ignoring _ ) is in names, searching nested dicts/lists."""
    want = {n.lower().replace("_", "") for n in names}
    stack = [obj]
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            for k, v in x.items():
                if k.lower().replace("_", "") in want:
                    return v
            stack.extend(x.values())
        elif isinstance(x, list):
            stack.extend(x)
    return None


def as_int(v):
    if v is None:
        return None
    try:
        return int(v, 16) if isinstance(v, str) and v.startswith("0x") else int(v)
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------ valuation
def value_opp(o, gas_usd):
    """Our estimated profit (USD, before the bid and before tax) for taking a whole liquidation."""
    take = min(o["repay"], MAX_TAKE_USD)
    f = take / o["repay"] if o["repay"] else 0
    impact = ST.SWAP_COST[o["tier"]] + ST.IMPACT_PER_10K[o["tier"]] * take / 10_000
    return o["bonus_usd"] * f - o["seized"] * f * impact - gas_usd


def analyse(book: Book, agg: str, new_price: int, gas_price_wei: int):
    targets, how, cur = book.targets(agg)
    if not targets:
        return {"note": f"feed not used by any tracked loan ({how})"}
    if not cur:                                       # no snapshot-time price: fall back to the live one
        r = ST.mc([(Web3.to_checksum_address(agg), ST.cd("latestAnswer()"))])[0]
        cur = int.from_bytes(r[:32], "big", signed=True) if r else 0
    if cur <= 0 or not new_price:
        return {"note": "couldn't read the current price"}
    ratio = new_price / cur
    aave_assets = {t[1] for t in targets if t[0] == "aave"}
    morpho_roles = {}
    for t in targets:
        if t[0] == "morpho":
            morpho_roles.setdefault(t[1], set()).add(t[2])
    opps = []
    for l in book.aave:
        if not any(a in aave_assets for a, _ in l["c"] + l["d"]):
            continue
        l2 = dict(l, c=[(a, v * (ratio if a in aave_assets else 1)) for a, v in l["c"]],
                  d=[(a, v * (ratio if a in aave_assets else 1)) for a, v in l["d"]])
        o = ST.aave_after(l2, 0)
        if o:
            o["user"] = l["user"]
            opps.append(o)
    for l in book.morpho:
        roles = morpho_roles.get(l["mid"])
        if not roles:
            continue
        k = (ratio if "base" in roles else 1) / (ratio if "quote" in roles else 1)
        o = ST.morpho_after(dict(l, coll_usd=l["coll_usd"] * k), 0)
        if o:
            o["user"], o["mid"] = l["user"], l["mid"]
            opps.append(o)
    eth = ST.TOK.get(WETH, {}).get("px") or 1400
    gas_usd = SOLVER_GAS * gas_price_wei / 1e18 * eth
    for o in opps:
        o["profit_usd"] = round(value_opp(o, 0), 2)
    total_profit = sum(max(0, o["profit_usd"]) for o in opps) - gas_usd     # one solver op takes them all
    return {"matched_by": how, "ratio": round(ratio, 8), "price_move_pct": round((ratio - 1) * 100, 3), "n_liquidatable": len(opps),
            "repay_usd": round(sum(o["repay"] for o in opps)), "bonus_usd": round(sum(o["bonus_usd"] for o in opps)),
            "gas_usd": round(gas_usd, 2), "max_bid_usd": round(max(0.0, total_profit), 2),
            "bids_usd": {str(s): round(max(0.0, total_profit) * s, 2) for s in BID_SHARES},
            "loans": [{k: (round(v, 4) if isinstance(v, float) else v) for k, v in o.items()
                       if k in ("p", "user", "mid", "coll", "debt_tok", "repay", "bonus_usd", "profit_usd", "hf", "tier")}
                      for o in sorted(opps, key=lambda x: -x["bonus_usd"])[:25]]}


def analyse_best(book, live, agg, price, gas):
    """Live, precise analysis when possible; the snapshot-only estimate otherwise."""
    targets, how, base = book.targets(agg)
    if not targets:
        return {"note": f"feed not used by any tracked loan ({how})"}
    snap_move = round((price / base - 1) * 100, 3) if base else None
    if live:
        try:
            r = live.analyse(agg, price, gas, targets)
            r.update({"matched_by": how, "move_since_snapshot_pct": snap_move})
            return r
        except Exception as e:
            fallback = analyse(book, agg, price, gas)
            fallback["note"] = f"live analysis failed ({str(e)[:100]}); snapshot estimate used"
            return fallback
    return analyse(book, agg, price, gas)


# ------------------------------------------------------------------ main loop
async def run(seconds: float | None):
    book = Book()
    await asyncio.to_thread(book.maybe_reload)
    live = svr_live.Live(book)
    try:
        await asyncio.to_thread(live.setup)
        await asyncio.to_thread(live.follow_borrows)
        t_h = time.time()
        n_hot = await asyncio.to_thread(live.refresh_health)
        print(f"[{now_ist():%H:%M:%S}] health of every tracked loan measured in {time.time() - t_h:.0f} s: "
              f"{n_hot} loans are close to the line (health < {svr_live.HOT_HF})", flush=True)
        sim_state = ("full simulation ON (fake-feed self-test passed)" if live.sim and live.sim.ok
                     else f"full simulation OFF ({live.sim.why if live.sim else 'contract build output not found'})")
        print(f"[{now_ist():%H:%M:%S}] {sim_state}", flush=True)
        print(f"[{now_ist():%H:%M:%S}] live mode ready: {len(live.reserves)} Aave reserves; "
              f"{sum(len(v) for v in live.new_morpho.values())} new Morpho + {len(live.new_aave)} new Aave borrowers "
              f"from the last {getattr(live, 'backfill_h', '?')} h", flush=True)
    except Exception as e:
        print(f"[{now_ist():%H:%M:%S}] live mode unavailable ({str(e)[:120]}); using the snapshot only", flush=True)
        live = None
    sem = asyncio.Semaphore(3)                      # at most 3 analyses at once (1 CPU core)

    async def handle(rec, agg, price, gas):
        async with sem:
            start_delay = time.time() - rec["t"]
            if agg and price:
                try:
                    res = await asyncio.to_thread(analyse_best, book, live, str(agg), price, gas)
                except Exception as e:
                    res = {"note": f"analysis failed: {str(e)[:120]}"}
                rec.update(res or {"note": "feed not used by any tracked loan"})
            else:
                rec["note"] = "no aggregator/price in message (format to check in the raw log)"
            rec["queue_ms"] = round(start_delay * 1000)
            rec["done_ms"] = round((time.time() - rec["t"]) * 1000)
            with OUT.open("a") as f:
                f.write(json.dumps(rec, default=str) + "\n")
            if rec.get("n_liquidatable"):
                print(f"[{rec['t_ist'][11:19]}] AUCTION {str(rec['auction_id'])[:12]} | {rec.get('mode', 'snapshot')} "
                      f"| ready {rec['done_ms']} ms after it arrived | price {rec['price_move_pct']:+.2f}% | "
                      f"{rec['n_liquidatable']} loans go under, repay ${rec['repay_usd']:,}, bonus ${rec['bonus_usd']:,} | "
                      f"our break-even bid ${rec['max_bid_usd']:,.0f} (quote) / "
                      f"${rec.get('max_bid_sim_usd', 0):,.0f} (full simulation)", flush=True)

    async def housekeeping():                       # v7: snapshot reload + new borrowers every 60 s, never blocking
        while True:
            await asyncio.sleep(60)
            try:
                await asyncio.to_thread(book.maybe_reload)
                if live:
                    await asyncio.to_thread(live.follow_borrows)
                    await asyncio.to_thread(live.refresh_health)        # v8
            except Exception:
                pass

    asyncio.create_task(housekeeping())
    t_end = time.time() + seconds if seconds else None
    n_msgs = n_auctions = 0
    backoff = 2
    while True:
        try:
            async with websockets.connect(WS_URL, max_size=2 ** 24, ping_interval=20, ping_timeout=20,
                                          open_timeout=15) as ws:
                await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "solver_subscribe",
                                          "params": ["userOperations"]}))
                print(f"[{now_ist():%H:%M:%S}] connected to the SVR auction feed; subscribed", flush=True)
                backoff = 2
                last_reload = time.time()
                while True:
                    if t_end and time.time() > t_end:
                        print(f"--once finished: {n_msgs} messages, {n_auctions} Base auctions analysed")
                        return
                    try:
                        raw = await asyncio.wait_for(ws.recv(), timeout=30)
                    except asyncio.TimeoutError:
                        continue                                   # reloads now run in housekeeping()
                    t_rx = time.time()
                    n_msgs += 1
                    text = raw if isinstance(raw, str) else raw.decode()
                    try:
                        msg = json.loads(text)
                    except Exception:
                        msg = None
                    if msg is None or '"0x2105"' in text:          # keep Base messages only (all chains = ~100 MB/day)
                        day = now_ist().strftime("%Y-%m-%d")
                        with (C.LOGS / f"svr_raw_{day}.jsonl").open("a") as f:
                            f.write(json.dumps({"t": round(t_rx, 3), "msg": text}) + "\n")
                        for old in sorted(C.LOGS.glob("svr_raw_*.jsonl"))[:-14]:   # keep 14 days
                            old.unlink(missing_ok=True)
                    if msg is None:
                        continue
                    if seconds:
                        print(f"  message {n_msgs}: {str(raw)[:300]}")
                    auction = find(msg, ["auction_id", "auctionId"])
                    if auction is None:
                        if "error" in msg:
                            print(f"[{now_ist():%H:%M:%S}] feed error: {str(msg['error'])[:200]}", flush=True)
                        continue
                    chain = as_int(find(msg, ["chainId", "chain_id"]))
                    control = str(find(msg, ["control", "dAppControl", "dapp_control"]) or "").lower()
                    if chain not in (None, CHAIN_ID) or (control and control != DAPP_CONTROL):
                        continue                                             # another chain or another auction
                    hints = find(msg, ["hints"]) or {}
                    agg = find(hints, ["aggregator"]) or find(msg, ["aggregator"])
                    price = as_int(find(hints, ["medianPrice", "median_price"]) or find(msg, ["medianPrice"]))
                    gas = as_int(find(msg, ["maxFeePerGas", "gasPrice", "gas_price"])) or 15 * 10 ** 9
                    rec = {"t_ist": datetime.fromtimestamp(t_rx, IST).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3], "t": round(t_rx, 3),
                           "auction_id": auction, "aggregator": agg, "new_price": price, "gas_price_wei": gas}
                    n_auctions += 1
                    # v7: analyse in the background so the reader never stops listening. Before, each auction was
                    # analysed before the next message was even read; in a busy drop the queue grew and auctions were
                    # seen 5-30 s late, after the winning transaction had already landed.
                    asyncio.create_task(handle(rec, agg, price, gas))
        except Exception as e:
            print(f"[{now_ist():%H:%M:%S}] feed connection problem: {str(e)[:160]}; reconnecting in {backoff} s", flush=True)
            if t_end and time.time() > t_end:
                return
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)


if __name__ == "__main__":
    once = None
    if "--once" in sys.argv:
        i = sys.argv.index("--once")
        once = float(sys.argv[i + 1]) if len(sys.argv) > i + 1 else 120.0
    asyncio.run(run(once))
