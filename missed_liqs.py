"""Missed-liquidations report: every REAL Aave + Morpho liquidation on Base in the last N hours, who took it,
how big it was, and whether our bot even noticed it. This is the honest answer to "are we competitive?".

    .venv/bin/python missed_liqs.py --hours 15        (~2-5 minutes; uses public nodes only, never Alchemy)

Read-only. Our side comes from logs/v2_events.jsonl (sent / would_send / no_route / too_small decisions).
"""
import argparse
import json
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

import requests
from web3 import Web3

sys.path.insert(0, str(Path(__file__).resolve().parent))
from bot import config as C  # noqa: E402

AAVE_POOL = "0xA238Dd80C259a72e81d7e4664a9801593F98d1c5"
AAVE_ORACLE = None                     # looked up from the pool at start
MORPHO = "0xBBBBBbbBBb9cC5e90e3b3Af64bdAF62C37EEFFCb"
T_AAVE = "0x" + Web3.keccak(text="LiquidationCall(address,address,address,uint256,uint256,address,bool)").hex().removeprefix("0x")
T_MORPHO = "0x" + Web3.keccak(text="Liquidate(bytes32,address,address,uint256,uint256,uint256,uint256,uint256)").hex().removeprefix("0x")
STABLE = {"USDC", "USDBC", "USDT", "DAI", "USDS", "GHO", "USDE", "PYUSD", "USDT0", "EURC"}
OURS = (C.env("LIQUIDATOR_V2_ADDRESS") or "").lower()   # your deployed LiquidatorV2
RPCS = ["https://base-rpc.publicnode.com", "https://mainnet.base.org"]
FX = 86.0

ap = argparse.ArgumentParser()
ap.add_argument("--hours", type=float, default=15)
ap.add_argument("--details", type=int, default=40, help="look up liquidator + fee for this many (largest first)")
a = ap.parse_args()


def rpc(method, params):
    last = None
    for k in range(8):
        try:
            j = requests.post(RPCS[k % 2], json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                              timeout=25).json()
            if "error" in j:
                raise RuntimeError(str(j["error"])[:150])
            return j["result"]
        except Exception as e:
            last = e
            time.sleep(0.6 * (k + 1))
    raise RuntimeError(last)


def call(to, sig, args_hex=""):
    data = "0x" + Web3.keccak(text=sig).hex().removeprefix("0x")[:8] + args_hex
    return rpc("eth_call", [{"to": to, "data": data}, "latest"])


def word(h, i):
    h = h.removeprefix("0x")
    return int(h[64 * i:64 * i + 64] or "0", 16)


tok_cache = {}


def tok(addr):
    addr = Web3.to_checksum_address(addr)
    if addr in tok_cache:
        return tok_cache[addr]
    dec, sym, px = 18, "?", 0.0
    try:
        dec = word(call(addr, "decimals()"), 0)
        s = bytes.fromhex(call(addr, "symbol()").removeprefix("0x"))
        sym = (s[64:64 + int.from_bytes(s[32:64], "big")] if len(s) >= 96 else s[:32].rstrip(b"\0")).decode(errors="ignore")
    except Exception:
        pass
    try:
        px = word(call(AAVE_ORACLE, "getAssetPrice(address)", addr.lower().removeprefix("0x").rjust(64, "0")), 0) / 1e8
    except Exception:
        px = 0.0
    if not px and sym.upper().replace(".E", "") in STABLE:
        px = 1.0
    tok_cache[addr] = (dec, sym, px)
    return tok_cache[addr]


def main():
    global AAVE_ORACLE
    prov = "0x" + call(AAVE_POOL, "ADDRESSES_PROVIDER()")[-40:]
    AAVE_ORACLE = "0x" + call(Web3.to_checksum_address(prov), "getPriceOracle()")[-40:]
    head = int(rpc("eth_blockNumber", []), 16)
    t_head = int(rpc("eth_getBlockByNumber", [hex(head), False])["timestamp"], 16)
    start = head - int(a.hours * 3600 / 0.2)
    print(f"Scanning blocks {start:,} .. {head:,} ({a.hours:g} h) for Aave + Morpho liquidations on Base ...")
    logs, b = [], start
    while b <= head:
        e = min(b + 1999, head)
        for addr, topic in ((AAVE_POOL, T_AAVE), (MORPHO, T_MORPHO)):
            logs += rpc("eth_getLogs", [{"fromBlock": hex(b), "toBlock": hex(e), "address": addr, "topics": [topic]}])
        b = e + 1
        time.sleep(0.05)
    mkt = {}
    rows = []
    for lg in logs:
        blk = int(lg["blockNumber"], 16)
        ts = t_head - (head - blk) * 0.2 + 5.5 * 3600
        when = time.strftime("%d %b %H:%M", time.gmtime(ts))
        if lg["address"].lower() == AAVE_POOL.lower():
            debt = "0x" + lg["topics"][2][-40:]
            user = "0x" + lg["topics"][3][-40:]
            dec, sym, px = tok(debt)
            amt = word(lg["data"], 0) / 10 ** dec
            rows.append({"p": "Aave", "when": when, "blk": blk, "user": user.lower(), "sym": sym, "usd": amt * px,
                         "tx": lg["transactionHash"], "bad": 0})
        else:
            mid = lg["topics"][1]
            if mid not in mkt:
                try:
                    r = call(MORPHO, "idToMarketParams(bytes32)", mid.removeprefix("0x"))
                    mkt[mid] = tok("0x" + hex(word(r, 0))[2:].rjust(40, "0"))
                except Exception:
                    mkt[mid] = (18, "?", 0.0)
            dec, sym, px = mkt[mid]
            user = "0x" + lg["topics"][3][-40:]
            amt = word(lg["data"], 0) / 10 ** dec
            rows.append({"p": "Morpho", "when": when, "blk": blk, "user": user.lower(), "sym": sym, "usd": amt * px,
                         "tx": lg["transactionHash"], "bad": word(lg["data"], 3)})
    ev = defaultdict(set)
    p = C.LOGS / "v2_events.jsonl"
    if p.exists():
        for line in p.read_text().splitlines():
            try:
                e = json.loads(line)
                ev[e.get("user", "").lower()].add(e.get("kind", "?"))
            except Exception:
                pass
    rows.sort(key=lambda r: -r["usd"])
    for r in rows[: a.details]:
        try:
            tx = rpc("eth_getTransactionByHash", [r["tx"]])
            rc = rpc("eth_getTransactionReceipt", [r["tx"]])
            bf = int(rpc("eth_getBlockByNumber", [hex(r["blk"]), False]).get("baseFeePerGas", "0x0"), 16)
            r["bot"] = (tx.get("to") or "?").lower()
            r["tip"] = (int(rc["effectiveGasPrice"], 16) - bf) / 1e9
            r["fee_usd"] = int(rc["gasUsed"], 16) * int(rc["effectiveGasPrice"], 16) / 1e18 * (tok_cache.get(
                Web3.to_checksum_address("0x4200000000000000000000000000000000000006"), (18, "", 0))[2] or 1500)
        except Exception:
            r["bot"], r["tip"], r["fee_usd"] = "?", 0, 0
        time.sleep(0.1)
    tok("0x4200000000000000000000000000000000000006")
    print(f"\n{len(rows)} liquidations in the last {a.hours:g} h "
          f"(Aave {sum(r['p'] == 'Aave' for r in rows)}, Morpho {sum(r['p'] == 'Morpho' for r in rows)}), "
          f"total repaid ~${sum(r['usd'] for r in rows):,.0f}\n")
    print(f"{'when (IST)':<13}{'proto':<7}{'repaid':>11}  {'token':<7}{'winner contract':<14}{'tip gwei':>9}  our bot")
    for r in rows[: a.details]:
        k = ev.get(r["user"], set())
        ours = ("OURS!" if r.get("bot") == OURS else
                ("sent" if "sent" in k else "saw: " + ",".join(sorted(k)) if k else "never noticed"))
        print(f"{r['when']:<13}{r['p']:<7}${r['usd']:>10,.0f}  {r['sym'][:6]:<7}{r.get('bot', '?')[:12]:<14}"
              f"{r.get('tip', 0):>9.4f}  {ours}")
    bots = Counter(r.get("bot") for r in rows[: a.details] if r.get("bot"))
    print("\nWho wins (by liquidator contract, among the largest):")
    for b_, n in bots.most_common(8):
        print(f"  {b_}  {n}")
    seen = sum(1 for r in rows if ev.get(r["user"]))
    print(f"\nOur bot had noticed {seen} of {len(rows)} of these borrowers.")
    small = [r for r in rows if 0 < r["usd"] < 2000]
    print(f"Small ones (< $2,000 repaid): {len(small)} (the size class we can realistically win)")


if __name__ == "__main__":
    main()
