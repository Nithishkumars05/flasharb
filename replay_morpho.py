"""Morpho replay test: runs the bot's own Morpho code (bot/morpho_side.py) and the v2.1 contract against REAL past
Morpho liquidations on Base, one block before the real winner took each one. Nothing is sent.

    .venv/bin/python replay_morpho.py --rpc "$BASE_ARCHIVE_RPC"             # 100 races, about 10-20 min
    .venv/bin/python replay_morpho.py --rpc "$BASE_ARCHIVE_RPC" --n 200     # more races

Needs: forge build (out/LiquidatorV2.sol/LiquidatorV2.json with liquidateMorpho) and
gate-base-24h/morpho_state.json from morpho_scan.py (copy it from the VM: see the instructions you were given).
Uses your Alchemy key for past-block reads: run it when nothing else uses Alchemy (the bot is not live yet).

What it answers: of the Morpho liquidations a public bot could reach, at our arrival block
  - was the account really liquidatable? (checks the scan's 'race' and 'no-feed' labels)
  - did our bot build a working, profitable trade, and how much would it really have made after the swap?
"""
import argparse
import asyncio
import json
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ["V2_MORPHO"] = "0"                     # the replay builds its own Morpho side below
from bot import liquidator_v2 as V  # noqa: E402
from bot.morpho_side import MorphoSide  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--rpc", required=True, help="archive Base RPC (your Alchemy Base URL)")
ap.add_argument("--n", type=int, default=100)
ap.add_argument("--min-bonus", type=float, default=20.0, help="only liquidations whose bonus was at least this ($)")
ap.add_argument("--state", default="gate-base-24h/morpho_state.json")
a = ap.parse_args()
if not a.rpc.startswith("http"):
    raise SystemExit("--rpc is empty: run  export BASE_ARCHIVE_RPC=...  first")


def lif(lltv):
    return min(1.15, 1 / (0.3 * lltv + 0.7))


async def main():
    st = json.loads(Path(a.state).read_text())
    mk, cl = st["markets"], st["classes"]
    rows = []
    for e in st["events"]:
        c = cl.get(f'{e["tx"]}:{e["log"]}')
        m = mk.get(e["market"])
        if not c or not m or c[0] not in ("race", "no-feed"):
            continue
        bonus = int(e["repaid"]) / 10 ** m["ldec"] * m["loan_usd"] * (lif(m["lltv"]) - 1)
        if bonus >= a.min_bonus:
            rows.append((e, c[0], bonus))
    rows.sort(key=lambda r: r[0]["block"])
    step = max(1, len(rows) // a.n)
    rows = rows[::step][: a.n]
    print(f"Replaying {len(rows)} reachable Morpho liquidations (bonus >= ${a.min_bonus:.0f}), spread over the year\n")

    bot = V.BotV2("shadow", rpc=a.rpc)
    bot.load_positions = lambda: None
    await bot.setup()
    ms = MorphoSide(bot, V)
    await ms.setup(load_cache=False)
    await ms.add_markets(sorted({r[0]["market"] for r in rows}))

    res = []
    for i, (e, cls, bonus) in enumerate(rows, 1):
        blk = e["block"] - 1
        key = (e["market"], V.cs(e["borrower"]))
        verdict, simu, net = "", 0.0, 0.0
        for k in range(4):
            try:
                await bot.price_moved(blk)
                ts = (await bot.w3.eth.get_block(blk))["timestamp"]
                ms.pos[key] = {"hf": 9.0, "debt": 0.0, "next": 0}
                await ms.refresh_rates(force=True, block=blk)
                ms.seen.pop(key, None)
                bot.last_reasons = []
                found_before = ms.found
                todo = await ms.check([key], block=blk, now_ts=ts)
                hf = ms.pos[key]["hf"]
                if not todo:
                    verdict = f"not liquidatable at our block (HF {hf:.4f})" if hf >= 1 else "below $ minimum / no price"
                elif ms.found == found_before:
                    verdict = "no working route" + (f" ({bot.last_reasons[0][:40]})" if bot.last_reasons else "")
                else:
                    plan = ms.last_plan
                    simu = plan["profit_usd"]
                    prio, fee_inr = V.bid_for(simu, bot.prices.get(V.WETH, 0) / 1e8 or 1500)
                    net = simu * V.FX * (1 - V.TAX) - fee_inr
                    verdict = "route OK, would SEND" if net >= V.MIN_NET_USD * V.FX else "route OK, too small"
                break
            except Exception as ex:
                msg = str(ex)
                if "429" in msg and k < 3:
                    await asyncio.sleep(2 * 2 ** k)
                    continue
                verdict = f"error: {msg[:60]}"
                break
        m = ms.markets.get(e["market"], {})
        res.append({"cls": cls, "bonus": bonus, "simu": simu, "net": net, "verdict": verdict.split(" (")[0], "month": None,
                    "pair": f'{m.get("csym", "?")}/{m.get("lsym", "?")}'})
        print(f"{i:>4}. block {e['block']:,} {res[-1]['pair']:<16} {cls:<8} bonus ${bonus:>9,.2f} | "
              f"bot simulated ${simu:>9,.2f} | {verdict}" + (f" | net if won Rs {net:,.0f}" if net else ""))
        await asyncio.sleep(0.3)

    print("\n" + "=" * 92)
    cnt = Counter(r["verdict"] for r in res)
    for k, v in cnt.most_common():
        print(f"  {k:<44}{v:>5}  ({100 * v / len(res):.0f}%)")
    valid = [r for r in res if not r["verdict"].startswith("error")]
    liq = [r for r in valid if not r["verdict"].startswith("not liquidatable")]
    ok = [r for r in liq if r["verdict"].startswith("route OK")]
    send = [r for r in ok if "SEND" in r["verdict"]]
    print(f"\n  Liquidatable at our arrival block: {len(liq)} of {len(valid)} valid "
          f"({100 * len(liq) / max(len(valid), 1):.0f}%)  <- checks the scan's 'reachable' label")
    by = defaultdict(lambda: [0, 0])
    for r in valid:
        by[r["cls"]][0] += 1
        by[r["cls"]][1] += not r["verdict"].startswith("not liquidatable")
    for c, (n, l) in by.items():
        print(f"     {c:<8}: {l} of {n} liquidatable")
    print(f"  Bot built a working trade: {len(ok)} of {len(liq)} liquidatable ({100 * len(ok) / max(len(liq), 1):.0f}%), "
          f"{len(send)} worth sending")
    print(f"  Scan's estimated bonus on these: ${sum(r['bonus'] for r in valid):,.0f} | bot's real simulated profit "
          f"(after the swap): ${sum(r['simu'] for r in ok):,.0f}")
    print(f"  Net if we had won every one we would send: Rs {sum(r['net'] for r in send):,.0f} "
          f"(upper limit; real result depends on rivals)")


if __name__ == "__main__":
    asyncio.run(main())
