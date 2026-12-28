"""Race judge: scores the bot against the REAL rival bots (shadow decisions and real live sends).

While the bot runs in SHADOW mode it writes every trade it would have sent (with the block it decided in, its bid, and
its reaction time) to logs/v2_events.jsonl. This script looks up who REALLY liquidated each of those borrowers on Base,
in which block and with what priority fee, and gives a verdict for each:

    WIN        the real winner landed 2+ blocks after our decision: our transaction (next block) would have been first
    FEE-DECIDES  the winner landed in the very next block, the same block as ours: Base orders by priority fee,
               so we compare our bid with theirs (win if ours was higher)
    LOST       the winner was already in the block where we decided: they were faster than us
    UNTAKEN    nobody liquidated it within ~300 blocks (our trade would most likely have gone through)

    python3 race_judge.py                       # judges everything in logs/v2_events.jsonl (seconds to minutes)
    python3 race_judge.py --since "2026-12-09 18:00"
    python3 race_judge.py --events /path/to/v2_events.jsonl

Read-only. Uses BASE_FAST_RPC (or public Base nodes) from .env.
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

AAVE_POOL = "0xA238Dd80C259a72e81d7e4664a9801593F98d1c5"
MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
T_AAVE = "0x" + Web3.keccak(text="LiquidationCall(address,address,address,uint256,uint256,address,bool)").hex().removeprefix("0x")
T_MORPHO = "0x" + Web3.keccak(text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)").hex().removeprefix("0x")
WINDOW = 300                    # blocks to look ahead for the real liquidation
FX, TAX = 92.98, 0.312

ap = argparse.ArgumentParser()
ap.add_argument("--events", default=str(C.LOGS / "v2_events.jsonl"))
ap.add_argument("--since", default="")
a = ap.parse_args()
rpcs = [u for u in [C.env("BASE_FAST_RPC"), "https://base-rpc.publicnode.com", "https://mainnet.base.org"] if u]


def rpc(method, params):
    last = None
    for k in range(6):
        url = rpcs[k % len(rpcs)]
        try:
            r = requests.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=20)
            j = r.json()
            if "error" in j:
                raise RuntimeError(str(j["error"])[:120])
            return j["result"]
        except Exception as e:
            last = e
            time.sleep(0.5 * (k + 1))
    raise RuntimeError(last)


def topic_addr(addr):
    return "0x" + addr.lower().removeprefix("0x").rjust(64, "0")


def main():
    path = Path(a.events)
    if not path.exists():
        raise SystemExit(f"no events file at {path} (run the bot in shadow mode first)")
    evs, seen = [], set()
    for line in path.read_text().splitlines():
        try:
            e = json.loads(line)
        except Exception:
            continue
        if e.get("kind") not in ("would_send", "sent") or (a.since and e.get("ts", "") < a.since):
            continue
        key = (e.get("side", "aave"), e["user"].lower())
        if key in seen:
            continue                            # judge the first decision per borrower
        seen.add(key)
        evs.append(e)
    if not evs:
        raise SystemExit("no 'would send' decisions yet: let shadow mode run during some price moves first")
    head = int(rpc("eth_blockNumber", []), 16)
    print(f"Judging {len(evs)} shadow decisions against the real rivals (chain head {head:,})\n")
    res = []
    for i, e in enumerate(evs, 1):
        b = int(e["block"])
        side = e.get("side", "aave")
        flt = {"fromBlock": hex(max(b - 2, 0)), "toBlock": hex(min(b + WINDOW, head)),
               "address": MORPHO if side == "morpho" else AAVE_POOL,
               "topics": [T_MORPHO, None, None, topic_addr(e["user"])] if side == "morpho"
               else [T_AAVE, None, None, topic_addr(e["user"])]}
        try:
            logs = rpc("eth_getLogs", [flt])
        except Exception as ex:
            res.append(("ERROR", e, None, str(ex)[:60]))
            continue
        logs = [lg for lg in logs if int(lg["blockNumber"], 16) >= b - 2]
        if not logs:
            verdict = "UNTAKEN" if head - b > WINDOW else "PENDING"
            res.append((verdict, e, None, ""))
        else:
            lg = min(logs, key=lambda x: (int(x["blockNumber"], 16), int(x["logIndex"], 16)))
            wb = int(lg["blockNumber"], 16)
            tx = rpc("eth_getTransactionByHash", [lg["transactionHash"]])
            rc = rpc("eth_getTransactionReceipt", [lg["transactionHash"]])
            blk = rpc("eth_getBlockByNumber", [hex(wb), False])
            their_tip = (int(rc["effectiveGasPrice"], 16) - int(blk.get("baseFeePerGas", "0x0"), 16)) / 1e9
            ours = float(e.get("prio_gwei", 0))
            if wb <= b:
                verdict = "LOST"
            elif wb == b + 1:
                verdict = "FEE-DECIDES:win" if ours > their_tip else "FEE-DECIDES:lose"
            else:
                verdict = "WIN"
            res.append((verdict, e, {"block": wb, "tip": their_tip, "from": tx["from"], "to": tx.get("to")},
                        f"winner block {wb:,} (+{wb - b}), their tip {their_tip:.4f} gwei vs ours {ours:.4f}"))
        v, ev, _, note = res[-1]
        print(f"{i:>4}. {ev.get('ts', '')} {side:<6} {ev['user'][:10]}… profit ${float(ev.get('profit_usd', 0)):>8,.2f} "
              f"| {v:<17} {note}")
        time.sleep(0.2)

    print("\n" + "=" * 90)
    cnt = Counter(r[0].split(":")[0] if not r[0].startswith("FEE") else r[0] for r in res)
    for k, n in cnt.most_common():
        print(f"  {k:<20}{n:>5}")
    judged = [r for r in res if r[0] not in ("PENDING", "ERROR")]
    wins = [r for r in judged if r[0] in ("WIN", "FEE-DECIDES:win", "UNTAKEN")]
    if judged:
        usd = sum(float(r[1].get("profit_usd", 0)) for r in wins)
        print(f"\n  Estimated win rate against real rivals: {len(wins)} of {len(judged)} = {100 * len(wins) / len(judged):.0f}%")
        print(f"  Profit we would have taken: ${usd:,.2f}  (about Rs {usd * FX * (1 - TAX):,.0f} after tax, before fees)")
        rx = [int(r[1]["reaction_ms"]) for r in judged if r[1].get("reaction_ms")]
        if rx:
            rx.sort()
            print(f"  Our reaction after the price update: median {rx[len(rx) // 2]} ms")
        lost = [r for r in judged if r[0] == "LOST"]
        if lost:
            print(f"  LOST means a rival got in before our decision block: speed is what to improve.")
        fl = [r for r in judged if r[0] == "FEE-DECIDES:lose"]
        if fl:
            print(f"  FEE-DECIDES:lose means same block, they bid more: our bid share/cap is what to tune.")
    print("\n  Caveat: assumes our transaction would land in the block right after our decision, as it should "
          "from a US server. From the laptop in India it would usually land later.")


if __name__ == "__main__":
    main()
