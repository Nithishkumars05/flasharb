"""Replay test for the go-live bot: runs bot/liquidator_v2.py's own planning code and contract v2 against REAL past
liquidations, at the block our bot would have arrived (a copy of the chain as it was then; nothing is sent).

    .venv/bin/python replay_v2.py --rpc "$BASE_ARCHIVE_RPC"            # 40 races, about 3-6 minutes
    .venv/bin/python replay_v2.py --rpc "$BASE_ARCHIVE_RPC" --n 80     # more races

Needs: out/LiquidatorV2.sol/LiquidatorV2.json (forge build), gate-base-24h/profit_check.csv (profit_check.py).
Pass mark: the bot finds a working route for most races that profit_check says were profitable at our arrival block,
and its simulated profit is close to that measured profit. Read-only; costs ~20k Alchemy CU (free tier).
"""
import argparse
import asyncio
import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bot import liquidator_v2 as V  # noqa: E402
from bot.chain import dec_words, enc  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("--rpc", required=True, help="archive Base RPC (your Alchemy Base URL)")
ap.add_argument("--n", type=int, default=40)
ap.add_argument("--min-usd", type=float, default=3.0, help="only races that were worth at least this at our arrival")
a = ap.parse_args()
if not a.rpc.startswith("http"):
    raise SystemExit("--rpc is empty: run  export BASE_ARCHIVE_RPC=...  first")

PC = Path("gate-base-24h/profit_check.csv")
if not PC.exists():
    raise SystemExit("Missing gate-base-24h/profit_check.csv (run profit_check.py first)")


async def main():
    rows = [r for r in csv.DictReader(PC.open()) if float(r["real_at_arrival_usd"] or 0) >= a.min_usd]
    rows.sort(key=lambda r: int(r["arrive_block"]))
    step = max(1, len(rows) // a.n)
    rows = rows[::step][: a.n]                      # spread across the 14 days, small and big alike
    print(f"Replaying {len(rows)} real races (of those worth >= ${a.min_usd:.0f} at our arrival block)\n")

    bot = V.BotV2("shadow", rpc=a.rpc)
    bot.load_positions = lambda: None               # replay never needs the live account list
    await bot.setup()
    pool = V.CFG["aave_pool"]
    found = sent = 0
    sim_total = meas_total = 0.0
    out = []
    for i, r in enumerate(rows, 1):
        user = V.cs(r["key"].split(":")[1])
        blk = int(r["arrive_block"])
        meas = float(r["real_at_arrival_usd"])
        try:
            await bot.price_moved(blk)
            raw = (await V.multicall(bot.w3, [(pool, enc(bot.w3, "getUserAccountData(address)", ["address"], [user]))], blk))[0]
            w = dec_words(raw, 6)
            coll, debt, hf = w[0] / 1e8, w[1] / 1e8, w[5] / 1e18
            if hf >= 1.0:
                verdict, simu = f"already safe/taken (HF {hf:.3f})", 0.0
            else:
                plan = await bot.plan(user, hf, debt, coll, blk)
                if not plan:
                    verdict, simu = "no working route", 0.0
                else:
                    found += 1
                    simu = plan["profit_usd"]
                    prio, fee_inr = V.bid_for(simu, bot.prices.get(V.WETH, 0) / 1e8 or 1500)
                    net = simu * V.FX * (1 - V.TAX) - fee_inr
                    ok = net >= V.MIN_NET_USD * V.FX
                    sent += ok
                    verdict = f"route OK, would {'SEND' if ok else 'skip (too small)'}; net if won Rs {net:,.0f}"
        except Exception as e:
            verdict, simu = f"error: {str(e)[:70]}", 0.0
        sim_total += simu
        meas_total += meas
        out.append((blk, user, meas, simu, verdict))
        print(f"{i:>3}. block {blk:,} {user[:10]}.. measured ${meas:>8,.2f} | bot simulated ${simu:>8,.2f} | {verdict}")

    n = len(rows)
    print("\n" + "=" * 78)
    print(f"Races replayed: {n} | bot found a working route: {found} ({found / max(n, 1):.0%}) | would send: {sent}")
    print(f"Profit: measured ${meas_total:,.2f} | bot's own simulation ${sim_total:,.2f} "
          f"({sim_total / meas_total:.0%} of measured)" if meas_total else "")
    print("PASS" if found >= 0.7 * n and (meas_total == 0 or sim_total >= 0.6 * meas_total) else
          "CHECK: fewer routes or less profit than measured; investigate before going live")


asyncio.run(main())
