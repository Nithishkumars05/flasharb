"""Phase 2 pivot: Aave V3 liquidation scanner for Arbitrum One / Base, using LiquidatorL2.sol.

    python -m bot.liquidator_l2 --chain base --mode shadow      # $0: find & simulate liquidations
    python -m bot.liquidator_l2 --chain base --mode live        # after deploying LiquidatorL2

Flow: discover borrowers from Aave Borrow events -> poll health factors with multicall ->
for any account below 1.0, pick its largest debt and collateral, cover 50% of the debt ->
simulate LiquidatorL2.liquidate() (Morpho 0% flash loan if available, else Aave 0.05%) ->
log (shadow) or send (live). Same risk controls and tax ledger as the BSC bot.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time

from eth_account import Account
from web3 import Web3

from . import chain, config as C, ledger
from .chain import cs, dec_addr, dec_words, enc, multicall
from .risk import Risk

BORROW_TOPIC = Web3.keccak(text="Borrow(address,address,address,uint256,uint8,uint256,uint16)")
SHADOW_LIQ = "0x00000000000000000000000000000000F1A5A4B1"
SWAP_FEES = [500, 3000, 100, 10000]


def l2_override(artifact: dict, cfg: dict, morpho: str | None) -> dict:
    layout = {s["label"]: int(s["slot"]) for s in artifact["storageLayout"]["storage"]}
    w = lambda v: "0x" + int(v).to_bytes(32, "big").hex()
    diff = {
        w(layout["owner"]): w(int(C.SHADOW_OWNER, 16)),
        w(layout["profitWallet"]): w(int(C.SHADOW_OWNER, 16)),
        w(layout["aavePool"]): w(int(cfg["aave_pool"], 16)),
        w(layout["morpho"]): w(int(morpho, 16) if morpho else 0),
        w(layout["router"]): w(int(cfg["swap_router02"], 16)),
    }
    return {cs(SHADOW_LIQ): {"code": artifact["deployedBytecode"]["object"], "stateDiff": diff}}


class Liquidator:
    def __init__(self, chain_name: str, mode: str, lookback: int):
        self.cfg = C.L2[chain_name]
        self.name, self.mode, self.lookback = chain_name, mode, lookback
        self.w3 = chain.connect(self.cfg["rpc"])
        self.risk = Risk()
        self.borrowers: set[str] = set()
        self.seen: dict[str, float] = {}

    async def setup(self):
        if await self.w3.eth.chain_id != self.cfg["chain_id"]:
            raise SystemExit("RPC chain id does not match --chain")
        art = chain.load_artifact("LiquidatorL2")
        chain.register_errors(art["abi"])
        self.morpho = self.cfg.get("morpho")
        if self.mode == "shadow":
            self.c = self.w3.eth.contract(address=cs(SHADOW_LIQ), abi=art["abi"])
            self.override = l2_override(art, self.cfg, self.morpho)
            self.sender = C.SHADOW_OWNER
        else:
            if not (C.LIQUIDATOR_L2_ADDRESS and C.PRIVATE_KEY):
                raise SystemExit("Live mode needs LIQUIDATOR_L2_ADDRESS and DEPLOYER_PRIVATE_KEY in .env")
            self.c = self.w3.eth.contract(address=cs(C.LIQUIDATOR_L2_ADDRESS), abi=art["abi"])
            self.override = None
            self.acct = Account.from_key(C.PRIVATE_KEY)
            self.sender = self.acct.address
        pool = self.cfg["aave_pool"]
        res = await multicall(self.w3, [(pool, enc(self.w3, "getReservesList()")), (pool, enc(self.w3, "ADDRESSES_PROVIDER()"))])
        self.reserves = [cs(a) for a in self.w3.codec.decode(["address[]"], res[0])[0]]
        provider = dec_addr(res[1])
        self.oracle = dec_addr((await multicall(self.w3, [(provider, enc(self.w3, "getPriceOracle()"))]))[0])
        calls = [(pool, enc(self.w3, "getReserveData(address)", ["address"], [a])) for a in self.reserves]
        calls += [(a, enc(self.w3, "decimals()")) for a in self.reserves]
        r = await multicall(self.w3, calls)
        n = len(self.reserves)
        self.meta = {}
        for i, a in enumerate(self.reserves):
            words = dec_words(r[i], 11)
            dec = dec_words(r[n + i], 1)
            if not words or not dec:
                continue
            self.meta[a] = {"aToken": cs(hex(words[8])), "vDebt": cs(hex(words[10])), "decimals": dec[0]}
        print(f"{self.name}: {len(self.meta)} Aave reserves, oracle {self.oracle}, "
              f"flash source {'Morpho (0%)' if self.morpho else 'Aave (0.05%)'}")
        await self.discover_borrowers()

    async def discover_borrowers(self):
        head = await self.w3.eth.block_number
        start = max(0, head - self.lookback)
        step = 5_000
        for b in range(start, head, step):
            try:
                logs = await self.w3.eth.get_logs({"fromBlock": b, "toBlock": min(b + step - 1, head),
                                                  "address": cs(self.cfg["aave_pool"]), "topics": [BORROW_TOPIC]})
            except Exception as e:
                print(f"  log range {b}: {str(e)[:80]} (free RPCs limit log ranges; lower --lookback)")
                continue
            for lg in logs:
                self.borrowers.add(cs("0x" + lg["topics"][2].hex().removeprefix("0x")[-40:]))
        print(f"  {len(self.borrowers)} borrowers found in last {self.lookback:,} blocks")

    async def scan(self):
        users = sorted(self.borrowers)
        calls = [(self.cfg["aave_pool"], enc(self.w3, "getUserAccountData(address)", ["address"], [u])) for u in users]
        res = await multicall(self.w3, calls)
        for u, r in zip(users, res):
            w = dec_words(r, 6)
            if not w:
                continue
            debt_usd = w[1] / 1e8
            hf = w[5] / 1e18
            if hf < 1.0 and debt_usd > 50 and time.time() - self.seen.get(u, 0) > 30:
                self.seen[u] = time.time()
                await self.try_liquidate(u, hf, debt_usd)

    async def try_liquidate(self, user: str, hf: float, debt_usd: float):
        calls = []
        for a, m in self.meta.items():
            calls += [(m["aToken"], enc(self.w3, "balanceOf(address)", ["address"], [user])),
                      (m["vDebt"], enc(self.w3, "balanceOf(address)", ["address"], [user])),
                      (self.oracle, enc(self.w3, "getAssetPrice(address)", ["address"], [a]))]
        r = await multicall(self.w3, calls)
        best_col, best_debt = (None, 0.0, 0), (None, 0.0, 0)
        for i, (a, m) in enumerate(self.meta.items()):
            col = (dec_words(r[3 * i], 1) or [0])[0]
            debt = (dec_words(r[3 * i + 1], 1) or [0])[0]
            price = (dec_words(r[3 * i + 2], 1) or [0])[0] / 1e8
            scale = 10 ** m["decimals"]
            if col * price / scale > best_col[1]:
                best_col = (a, col * price / scale, col)
            if debt * price / scale > best_debt[1]:
                best_debt = (a, debt * price / scale, debt)
        if not best_col[0] or not best_debt[0]:
            return
        cover = best_debt[2] // 2  # Aave V3 close factor is 50% while HF > 0.95
        source = 0 if self.morpho else 1
        head = await self.w3.eth.block_number
        best = (None, None)
        for fee in SWAP_FEES if best_col[0] != best_debt[0] else [500]:
            p = (source, best_col[0], best_debt[0], user, cover, fee, 0, 0, head + 20)
            data = self.c.encode_abi("liquidate", args=[p])
            tx = {"to": self.c.address, "data": data, "from": self.sender, "gas": 4_000_000}
            try:
                raw = await (self.w3.eth.call(tx, "latest", self.override) if self.override else self.w3.eth.call(tx, "latest"))
                profit = self.w3.codec.decode(["uint256"], raw)[0]
                if best[0] is None or profit > best[0]:
                    best = (profit, p)
            except Exception as e:
                reason = chain.revert_name(e)
                if "override" in reason.lower():
                    raise SystemExit("This RPC does not support eth_call state overrides; use another endpoint.")
        rec = {"ts": time.time(), "chain": self.name, "user": user, "hf": hf, "debt_usd": debt_usd,
               "collateral": best_col[0], "debt": best_debt[0], "cover_raw": cover}
        if best[0] is None:
            rec["result"] = "no profitable route"
        else:
            dm = self.meta[best_debt[0]]
            price = best_debt[1] / (best_debt[2] / 10 ** dm["decimals"]) if best_debt[2] else 0
            rec.update(result="ok", profit_raw=best[0], profit_usd=best[0] / 10 ** dm["decimals"] * price, swap_fee=best[1][5])
        with (C.LOGS / f"l2_{self.name}_liquidations.jsonl").open("a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
        print(f"[{self.name}] HF {hf:.4f} debt ${debt_usd:,.0f} -> {rec['result']}"
              + (f" profit ${rec['profit_usd']:,.2f}" if rec.get("profit_usd") else ""))
        if self.mode == "live" and best[0] and rec["profit_usd"] >= C.MIN_PROFIT_USD:
            await self.send(best[1], best[0], rec)

    async def send(self, p, sim_profit, rec):
        p = list(p)
        p[7] = int(sim_profit * 0.8)  # minProfit: revert if <80% of the simulated profit is realised
        data = self.c.encode_abi("liquidate", args=[tuple(p)])
        gp = await self.w3.eth.gas_price
        tx = {"from": self.sender, "to": self.c.address, "data": data, "chainId": self.cfg["chain_id"],
              "nonce": await self.w3.eth.get_transaction_count(self.sender, "pending"), "gasPrice": gp}
        try:
            tx["gas"] = min(int(await self.w3.eth.estimate_gas(tx) * C.GAS_BUFFER), 3_000_000)
        except Exception as e:
            print(f"  estimate reverted ({chain.revert_name(e)}); skipped")
            return
        signed = self.acct.sign_transaction(tx)
        h = await self.w3.eth.send_raw_transaction(signed.raw_transaction)
        receipt = await self.w3.eth.wait_for_transaction_receipt(h, timeout=30)
        ok = receipt["status"] == 1
        self.risk.record_result(ok)
        hx = "0x" + h.hex().removeprefix("0x")
        if ok:
            ledger.append_trade(block_number=receipt["blockNumber"], tx_hash=hx, chain=f"{self.name} ({self.cfg['chain_id']})",
                                borrow_token_address=rec["debt"], route_token_addresses=f"{rec['debt']}>{rec['collateral']}>{rec['debt']}",
                                pools=f"Aave V3 liquidation of {rec['user']}", gross_profit_raw=sim_profit,
                                gross_profit_usd=round(rec["profit_usd"], 4), gas_used=receipt["gasUsed"],
                                notes="liquidation; gross profit estimated from simulation, confirm with explorer")
        else:
            ledger.append_revert(block_number=receipt["blockNumber"], tx_hash=hx, reason="liquidation reverted")
        print(f"  {'WIN' if ok else 'REVERT'} {hx}")

    async def run(self, interval: float):
        await self.setup()
        while True:
            try:
                await self.scan()
            except SystemExit:
                raise
            except Exception as e:
                print(f"scan error: {str(e)[:120]}")
            await asyncio.sleep(interval)


async def amain():
    ap = argparse.ArgumentParser()
    ap.add_argument("--chain", choices=list(C.L2), required=True)
    ap.add_argument("--mode", choices=["shadow", "live"], default="shadow")
    ap.add_argument("--lookback", type=int, default=200_000, help="blocks of Borrow events to scan for borrowers")
    ap.add_argument("--interval", type=float, default=2.0, help="seconds between health-factor scans")
    a = ap.parse_args()
    await Liquidator(a.chain, a.mode, a.lookback).run(a.interval)


if __name__ == "__main__":
    asyncio.run(amain())
