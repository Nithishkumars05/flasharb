"""BSC cross-DEX scanner with Shadow Mode and Live Mode.

    python -m bot.scanner --mode shadow --hours 24     # $0: simulate only, record who captures gaps
    python -m bot.scanner --mode live                   # sends real transactions (after GO LIVE)

Shadow mode never signs anything and needs no BNB. It simulates FlashArbBSC by injecting the
compiled contract into eth_call (state override), so the contract does not even need deploying.
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import math
import time
from collections import defaultdict

import aiohttp
from eth_account import Account
from web3.exceptions import ContractLogicError

from . import amm, chain, config as C, ledger
from .chain import Pool, cs, dec_addr, dec_words, enc, multicall, refresh, simulate
from .risk import Risk

SHADOW_OPPS = C.LOGS / "shadow_opps.jsonl"
SHADOW_OUTCOMES = C.LOGS / "shadow_outcomes.jsonl"
ARB_TOPIC = chain.Web3.keccak(text="Arbitrage(address,uint256,uint256,address)")


def jlog(path, obj):
    with path.open("a") as f:
        f.write(json.dumps(obj, default=str) + "\n")


# ====================================================================== startup checks
async def verify_tokens(w3) -> None:
    """Whitelist sanity: code exists, symbol matches, proxy warning. Clones are listed for visibility."""
    print("\n== Token whitelist check ==")
    calls = []
    for sym, addr in C.ADDR.items():
        calls.append((addr, enc(w3, "symbol()")))
        calls.append((addr, enc(w3, "decimals()")))
    res = await multicall(w3, calls)
    impl_slot = int("0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc", 16)
    for i, (sym, addr) in enumerate(C.ADDR.items()):
        code = await w3.eth.get_code(addr)
        if len(code) == 0:
            raise SystemExit(f"{sym} {addr}: no contract code on this chain. Wrong RPC/chain?")
        try:
            onchain_sym = w3.codec.decode(["string"], res[2 * i])[0] if res[2 * i] else "?"
        except Exception:
            onchain_sym = "?"
        dec = dec_words(res[2 * i + 1], 1)
        impl = await w3.eth.get_storage_at(addr, impl_slot)
        proxy = int.from_bytes(impl, "big") != 0
        flag = "  <-- upgradeable proxy: owner can change transfer rules later" if proxy else ""
        print(f"  {sym:6} {addr}  symbol={onchain_sym!r} decimals={dec[0] if dec else '?'}{flag}")
        if onchain_sym not in ("?", sym):
            print(f"    WARNING: on-chain symbol {onchain_sym!r} differs from {sym!r}; check the address")
    for addr, note in C.KNOWN_CLONES.items():
        print(f"  BLOCKED clone {addr} ({note})")


async def discover_pools(w3, wbnb_usd: float) -> list[Pool]:
    """Find every whitelisted base/target pool on PancakeSwap V2/V3, BiSwap and THENA V1."""
    thena_ok = (await multicall(w3, [(C.THENA_V1_FACTORY, enc(w3, "allPairsLength()"))]))[0] is not None
    if not thena_ok:
        print("  THENA V1 factory did not respond as expected; THENA skipped (check config.THENA_V1_FACTORY)")
    queries = []  # (kind, fee_bps, base, target, call)
    for base in C.BASES:
        for tgt in C.TARGETS:
            b, t = C.ADDR[base], C.ADDR[tgt]
            queries.append(("PANCAKE_V2", 25, base, tgt, (C.PANCAKE_V2_FACTORY, enc(w3, "getPair(address,address)", ["address", "address"], [b, t]))))
            queries.append(("BISWAP_V2", None, base, tgt, (C.BISWAP_FACTORY, enc(w3, "getPair(address,address)", ["address", "address"], [b, t]))))
            if thena_ok:
                queries.append(("SOLIDLY_V2", C.THENA_VOLATILE_FEE_BPS, base, tgt, (C.THENA_V1_FACTORY, enc(w3, "getPair(address,address,bool)", ["address", "address", "bool"], [b, t, False]))))
            for tier in C.V3_FEE_TIERS:
                queries.append(("PANCAKE_V3", tier / 100, base, tgt, (C.PANCAKE_V3_FACTORY, enc(w3, "getPool(address,address,uint24)", ["address", "address", "uint24"], [b, t, tier]))))
    res = await multicall(w3, [q[4] for q in queries])
    found = [(q, dec_addr(r)) for q, r in zip(queries, res) if dec_addr(r)]

    meta_calls = []
    for (kind, *_), addr in found:
        meta_calls += [(addr, enc(w3, "token0()")), (addr, enc(w3, "token1()"))]
        meta_calls.append((addr, enc(w3, "swapFee()")) if kind == "BISWAP_V2" else (addr, enc(w3, "token0()")))
    meta = await multicall(w3, meta_calls)
    pools = []
    for i, ((kind, fee_bps, base, tgt, _), addr) in enumerate(found):
        t0, t1 = dec_addr(meta[3 * i]), dec_addr(meta[3 * i + 1])
        if not t0 or not t1:
            continue
        if kind == "BISWAP_V2":
            sf = dec_words(meta[3 * i + 2], 1)
            if not sf:
                continue
            fee_bps = sf[0] * 10  # swapFee is out of 1000
        pools.append(Pool(addr, kind, t0, t1, float(fee_bps), base, tgt))
    await refresh(w3, pools)

    usd = {"WBNB": wbnb_usd, "USDT": 1.0, "USDC": 1.0}
    kept = []
    print(f"\n== Pools (min ${C.MIN_POOL_USD:,.0f} base-side depth) ==")
    for p in pools:
        rb, _ = p.reserves_base_target()
        depth = rb / 1e18 * usd[p.base]
        ok = depth >= C.MIN_POOL_USD
        print(f"  {'KEEP' if ok else 'skip'} {p.target:5}/{p.base:4} {p.kind:10} fee {p.fee_bps:>5.1f}bp  depth ${depth:>12,.0f}  {p.address}")
        if ok:
            kept.append(p)
    return kept


async def discover_flash_sources(w3) -> dict[str, list[tuple[str, bool, float]]]:
    """For each base token: candidate lenders (pool, is_v3, fee_fraction), cheapest first."""
    pairs = [("WBNB", "USDT"), ("WBNB", "USDC"), ("USDT", "USDC")]
    calls, meta = [], []
    for a, b in pairs:
        for tier in C.V3_FEE_TIERS:
            calls.append((C.PANCAKE_V3_FACTORY, enc(w3, "getPool(address,address,uint24)", ["address", "address", "uint24"], [C.ADDR[a], C.ADDR[b], tier])))
            meta.append((a, b, True, tier / 1e6))
        calls.append((C.PANCAKE_V2_FACTORY, enc(w3, "getPair(address,address)", ["address", "address"], [C.ADDR[a], C.ADDR[b]])))
        meta.append((a, b, False, 0.0025))
    res = await multicall(w3, calls)
    out: dict[str, list] = defaultdict(list)
    for (a, b, is_v3, fee), r in zip(meta, res):
        addr = dec_addr(r)
        if addr:
            out[a].append((addr, is_v3, fee))
            out[b].append((addr, is_v3, fee))
    for k in out:
        out[k].sort(key=lambda s: s[2])
    return out


async def lender_balances(w3, sources) -> dict[tuple[str, str], int]:
    calls, keys = [], []
    for base, lst in sources.items():
        for addr, _, _ in lst:
            calls.append((C.ADDR[base], enc(w3, "balanceOf(address)", ["address"], [addr])))
            keys.append((base, addr))
    res = await multicall(w3, calls)
    return {k: (dec_words(r, 1) or [0])[0] for k, r in zip(keys, res)}


async def wbnb_price(w3) -> float:
    v2 = dec_addr((await multicall(w3, [(C.PANCAKE_V2_FACTORY, enc(w3, "getPair(address,address)", ["address", "address"], [C.ADDR["WBNB"], C.ADDR["USDT"]]))]))[0])
    p = Pool(v2, "PANCAKE_V2", "", "", 25, "USDT", "WBNB")
    t0 = dec_addr((await multicall(w3, [(v2, enc(w3, "token0()"))]))[0])
    p.token0 = t0
    await refresh(w3, [p])
    return p.price_base_per_target()  # USDT per WBNB (both 18 decimals)


# ====================================================================== scanner
class Scanner:
    def __init__(self, w3, mode: str, hours: float):
        self.w3, self.mode, self.hours = w3, mode, hours
        self.risk = Risk()
        self.pending: list[dict] = []
        self.stats = defaultdict(int)
        self.block_cache: dict[int, dict] = {}
        self.start = time.time()

    async def setup(self):
        art = chain.load_artifact("FlashArbBSC")
        chain.register_errors(art["abi"])
        if self.mode == "shadow":
            self.contract = self.w3.eth.contract(address=cs(C.SHADOW_CONTRACT), abi=art["abi"])
            self.override = chain.shadow_override(self.w3, art)
            self.sender = C.SHADOW_OWNER
        else:
            if not (C.FLASHARB_ADDRESS and C.PRIVATE_KEY):
                raise SystemExit("Live mode needs FLASHARB_ADDRESS and DEPLOYER_PRIVATE_KEY in .env")
            self.contract = self.w3.eth.contract(address=cs(C.FLASHARB_ADDRESS), abi=art["abi"])
            self.override = None
            self.acct = Account.from_key(C.PRIVATE_KEY)
            self.sender = self.acct.address
            self.send_w3 = chain.connect(C.SEND_RPC_URL) if C.SEND_RPC_URL else self.w3
            self.nonce = await self.w3.eth.get_transaction_count(self.sender, "pending")
            owner = await self.contract.functions.owner().call()
            if owner.lower() != self.sender.lower():
                raise SystemExit(f"Hot wallet {self.sender} is not the contract owner {owner}")
        await verify_tokens(self.w3)
        self.wbnb_usd = await wbnb_price(self.w3)
        print(f"\nWBNB price: ${self.wbnb_usd:,.2f}")
        self.pools = await discover_pools(self.w3, self.wbnb_usd)
        self.flash = await discover_flash_sources(self.w3)
        self.lender_bal = await lender_balances(self.w3, self.flash)
        groups = defaultdict(list)
        for p in self.pools:
            groups[(p.base, p.target)].append(p)
        self.pairs = [(a, b) for g in groups.values() for i, a in enumerate(g) for b in g[i + 1:]]
        print(f"\n{len(self.pools)} pools, {len(self.pairs)} cross-DEX pool pairs to watch")
        depeg_pools = [s for s in self.flash.get("USDT", []) if s[1] and abs(s[2] - 0.0001) < 1e-9]
        self.depeg_pool = None
        for addr, _, _ in depeg_pools:
            t0 = dec_addr((await multicall(self.w3, [(addr, enc(self.w3, "token0()"))]))[0])
            t1 = dec_addr((await multicall(self.w3, [(addr, enc(self.w3, "token1()"))]))[0])
            if {t0.lower(), t1.lower()} == {C.ADDR["USDT"].lower(), C.ADDR["USDC"].lower()}:
                self.depeg_pool = Pool(addr, "PANCAKE_V3", t0, t1, 1, "USDT", "USDC")
        await self.honeypot_probe()

    # ------------------------------------------------------------ helpers
    def usd(self, base: str) -> float:
        return self.wbnb_usd if base == "WBNB" else 1.0

    def pick_lender(self, base: str, amount: int, exclude: set[str]):
        for addr, is_v3, fee in self.flash.get(base, []):
            if addr.lower() in exclude:
                continue
            if self.lender_bal.get((base, addr), 0) >= amount * 2:
                return addr, is_v3, fee
        return None

    def build_route(self, lo: Pool, hi: Pool, amount: int, lender, min_profit: int, max_block: int):
        b, t = cs(C.ADDR[lo.base]), cs(C.ADDR[lo.target])
        legs = [(C.KIND[lo.kind], cs(lo.address), b, t), (C.KIND[hi.kind], cs(hi.address), t, b)]
        return (lender[1], cs(lender[0]), b, int(amount), int(min_profit), int(max_block), legs)

    def edge(self, lo: Pool, hi: Pool, flash_fee: float) -> tuple[float, float]:
        plo, phi = lo.price_base_per_target(), hi.price_base_per_target()
        if plo <= 0 or phi <= 0:
            return 0.0, -1.0
        gap = phi / plo - 1
        e = (1 + gap) * (1 - lo.fee_bps / 1e4) * (1 - hi.fee_bps / 1e4) * (1 - flash_fee) - 1
        return gap, e

    async def honeypot_probe(self):
        """Round-trip every pool pair once with a tiny size. Expected result: NoProfit (fees > gap).
        TransferTax / TransferFailed / anything unexpected => the pair is dropped."""
        print("\n== Honeypot / transfer-tax probe (full round-trip eth_call) ==")
        good = []
        for a, b in self.pairs:
            rb, _ = a.reserves_base_target()
            amt = max(int(rb * 0.0005), 10**15)
            lender = self.pick_lender(a.base, amt, {a.address.lower(), b.address.lower()})
            if not lender:
                continue
            n = await self.w3.eth.block_number
            route = self.build_route(a, b, amt, lender, 0, n + 50)
            _, reason = await simulate(self.w3, self.contract, route, shadow_override_obj=self.override, sender=self.sender)
            ok = reason in ("ok", "NoProfit")
            print(f"  {'PASS' if ok else 'DROP'} {a.target}/{a.base} {a.kind}->{b.kind}: {reason}")
            if not ok and "override" in reason.lower():
                raise SystemExit("This RPC does not support eth_call state overrides. Use another BSC RPC for shadow mode.")
            if ok:
                good.append((a, b))
        self.pairs = good

    # ------------------------------------------------------------ main loop
    async def run(self):
        await self.setup()
        last = 0
        last_status = time.time()
        deadline = self.start + self.hours * 3600 if self.hours else math.inf
        print(f"\nRunning in {self.mode.upper()} mode. Ctrl+C to stop.\n")
        while time.time() < deadline:
            n = await self.w3.eth.block_number
            if n == last:
                await asyncio.sleep(C.POLL_MS / 1000)
                continue
            if last and n > last + 1:
                self.stats["blocks_skipped"] += n - last - 1
            last = n
            t_seen = time.time()
            try:
                await self.on_block(n, t_seen)
            except SystemExit:
                raise
            except Exception as e:  # keep running through transient RPC errors
                self.stats["errors"] += 1
                print(f"[block {n}] error: {e}")
            if time.time() - last_status > 60:
                last_status = time.time()
                print(f"[status] block {n} | blocks {self.stats['blocks']} skipped {self.stats['blocks_skipped']} | "
                      f"opps {self.stats['opps']} sim_ok {self.stats['sim_ok']} | errors {self.stats['errors']}")
        if self.mode == "shadow":
            from .shadow_report import report
            print(report())

    async def on_block(self, n: int, t_seen: float):
        self.stats["blocks"] += 1
        await refresh(self.w3, self.pools)
        if n % 50 == 0:
            self.wbnb_usd = await wbnb_price(self.w3)
            self.lender_bal = await lender_balances(self.w3, self.flash)
        if self.depeg_pool and n % 10 == 0:
            await refresh(self.w3, [self.depeg_pool])
            self.risk.update_depeg(self.depeg_pool.price_base_per_target())
        if self.mode == "live" and n % 20 == 0:
            self.risk.check_gas_bank(await self.w3.eth.get_balance(self.sender))

        cands = []
        for a, b in self.pairs:
            if not self.risk.route_allowed(a.base):
                continue
            lo, hi = (a, b) if a.price_base_per_target() < b.price_base_per_target() else (b, a)
            flash_fee = (self.flash.get(lo.base) or [(None, None, 0.0025)])[0][2]
            gap, e = self.edge(lo, hi, flash_fee)
            if e * 1e4 < C.MIN_EDGE_BPS:
                continue
            if not self.risk.sane_gap(lo.address + hi.address, gap):
                self.stats["sanity_skips"] += 1
                jlog(C.LOGS / "sanity_skips.jsonl", {"block": n, "gap": gap, "lo": lo.address, "hi": hi.address})
                continue
            cands.append((e, gap, lo, hi))
        cands.sort(key=lambda c: -c[0])
        for e, gap, lo, hi in cands[:3]:
            await self.handle(n, t_seen, e, gap, lo, hi)
        if self.mode == "shadow":
            await self.resolve_outcomes(n)

    async def handle(self, n, t_seen, e, gap, lo: Pool, hi: Pool):
        self.stats["opps"] += 1
        ra, _ = lo.reserves_base_target()
        rb, _ = hi.reserves_base_target()
        x0 = amm.seed_size(e, ra, rb)
        exclude = {lo.address.lower(), hi.address.lower()}
        lender = self.pick_lender(lo.base, int(x0 * 2.5), exclude)
        if not lender:
            return
        exact_v2 = lo.kind in ("PANCAKE_V2", "BISWAP_V2") and hi.kind in ("PANCAKE_V2", "BISWAP_V2")
        if exact_v2:
            def fee(p):
                return (9975, 10000) if p.kind == "PANCAKE_V2" else (int(1000 - p.fee_bps / 10), 1000)
            lb, lt = lo.reserves_base_target()
            hb, ht = hi.reserves_base_target()
            def f(x):
                t = amm.v2_out(int(x), int(lb), int(lt), *fee(lo))
                return amm.v2_out(t, int(ht), int(hb), *fee(hi)) - x * (1 + lender[2])
            size, _ = amm.golden_max(f, 0, 4 * x0)
        else:
            async def fsim(x):
                p, _ = await simulate(self.w3, self.contract, self.build_route(lo, hi, int(x), lender, 0, n + 2),
                                      shadow_override_obj=self.override, sender=self.sender)
                return float(p) if p is not None else -1.0
            size, _ = await amm.golden_max_async(fsim, 0.25 * x0, 2.5 * x0, iters=7)
        size = int(size)
        if size <= 0:
            return
        min_profit_raw = int(C.MIN_PROFIT_USD / self.usd(lo.base) * 1e18) if self.mode == "live" else 0
        route = self.build_route(lo, hi, size, lender, min_profit_raw, n + 2)
        profit, status = await simulate(self.w3, self.contract, route, shadow_override_obj=self.override, sender=self.sender)
        gas_usd = C.EST_GAS_PER_ROUTE * C.GAS_PRICE_GWEI * 1e-9 * self.wbnb_usd
        profit_usd = (profit or 0) / 1e18 * self.usd(lo.base)
        rec = {
            "ts": time.time(), "block": n, "latency_ms": round((time.time() - t_seen) * 1000),
            "base": lo.base, "target": lo.target, "lo_pool": lo.address, "hi_pool": hi.address,
            "lo_kind": lo.kind, "hi_kind": hi.kind, "gap": gap, "edge": e,
            "seed_size_usd": x0 / 1e18 * self.usd(lo.base), "size_usd": size / 1e18 * self.usd(lo.base),
            "sim_status": status, "sim_profit_usd": profit_usd, "gas_usd": gas_usd, "net_usd": profit_usd - gas_usd,
            "lender": lender[0],
        }
        if status == "ok":
            self.stats["sim_ok"] += 1
        if self.mode == "shadow":
            jlog(SHADOW_OPPS, rec)
            if status == "ok" and rec["net_usd"] > 0:
                self.pending.append(rec)
                print(f"[{n}] {lo.target}/{lo.base} gap {gap:.2%} size ${rec['size_usd']:,.0f} "
                      f"sim profit ${profit_usd:,.2f} (net ${rec['net_usd']:,.2f})")
        elif status == "ok" and rec["net_usd"] >= C.MIN_PROFIT_USD:
            await self.send_live(route, rec, n)

    # ------------------------------------------------------------ shadow: who captured it?
    async def get_block_cached(self, num: int) -> dict:
        if num not in self.block_cache:
            b = await self.w3.eth.get_block(num)
            self.block_cache[num] = {"miner": b["miner"], "tx_count": len(b["transactions"])}
            if len(self.block_cache) > 500:
                self.block_cache.pop(next(iter(self.block_cache)))
        return self.block_cache[num]

    async def resolve_outcomes(self, n: int):
        ready = [o for o in self.pending if o["block"] + 2 <= n]
        self.pending = [o for o in self.pending if o["block"] + 2 > n]
        for o in ready:
            out = {"block": o["block"], "target": o["target"], "base": o["base"], "sim_profit_usd": o["sim_profit_usd"],
                   "net_usd": o["net_usd"], "persisted_next_block": None, "captors": []}
            try:
                # Was the gap still open one block later? (=> a normal-speed bot had a fair chance)
                lo = next(p for p in self.pools if p.address == o["lo_pool"])
                hi = next(p for p in self.pools if p.address == o["hi_pool"])
                lo2, hi2 = copy.copy(lo), copy.copy(hi)
                await refresh(self.w3, [lo2, hi2], o["block"] + 1)
                lo2, hi2 = (lo2, hi2) if lo2.price_base_per_target() < hi2.price_base_per_target() else (hi2, lo2)
                _, e1 = self.edge(lo2, hi2, 0.0)
                out["persisted_next_block"] = e1 * 1e4 >= C.MIN_EDGE_BPS
                logs = await self.w3.eth.get_logs({"fromBlock": o["block"] + 1, "toBlock": o["block"] + 2,
                                                  "address": [cs(o["lo_pool"]), cs(o["hi_pool"])]})
                by_tx = defaultdict(set)
                for lg in logs:
                    by_tx["0x" + lg["transactionHash"].hex().removeprefix("0x")].add(lg["address"].lower())
                for h, addrs in by_tx.items():
                    if len(addrs) < 2:
                        continue  # touched only one pool: ordinary trade, not an arb
                    tx = await self.w3.eth.get_transaction(h)
                    blk = await self.get_block_cached(tx["blockNumber"])
                    to = tx["to"] or ""
                    gp = tx.get("gasPrice", 0) or 0
                    label = C.KNOWN_BUILDER_CONTRACTS.get(to, "")
                    if label:
                        cls = f"known: {label}"
                    elif gp == 0:
                        cls = "zero-gas (builder-inserted / private flow)"
                    elif tx["transactionIndex"] >= blk["tx_count"] - 3:
                        cls = "end-of-block (likely builder backrun)"
                    else:
                        cls = "public searcher"
                    out["captors"].append({"tx": h, "from": tx["from"], "to": to, "gas_price_gwei": gp / 1e9,
                                           "tx_index": tx["transactionIndex"], "block_txs": blk["tx_count"],
                                           "block": tx["blockNumber"], "miner": blk["miner"], "class": cls})
            except Exception as e:
                out["error"] = str(e)[:120]
            jlog(SHADOW_OUTCOMES, out)

    # ------------------------------------------------------------ live sending
    async def send_live(self, route, rec, n):
        data = self.contract.encode_abi("execute", args=[route])
        gp = int(C.GAS_PRICE_GWEI * 1e9)
        tx = {"from": self.sender, "to": self.contract.address, "data": data, "chainId": 56,
              "nonce": self.nonce, "gasPrice": gp}
        try:
            est = await self.w3.eth.estimate_gas(tx)
        except ContractLogicError as e:
            print(f"[{n}] estimate reverted ({chain.revert_name(e)}); skipped, no gas spent")
            return
        tx["gas"] = min(int(est * C.GAS_BUFFER), C.MAX_GAS_LIMIT)
        signed = self.acct.sign_transaction(tx)
        raw = signed.raw_transaction
        h = "0x" + signed.hash.hex().removeprefix("0x")
        if C.BUNDLE_RPC_URL:
            body = {"jsonrpc": "2.0", "id": 1, "method": "eth_sendBundle",
                    "params": [{"txs": ["0x" + raw.hex().removeprefix("0x")], "maxBlockNumber": n + 2}]}
            async with aiohttp.ClientSession() as s:
                async with s.post(C.BUNDLE_RPC_URL, json=body, timeout=aiohttp.ClientTimeout(total=3)) as r:
                    resp = await r.json(content_type=None)
            if "error" in resp:
                print(f"[{n}] bundle rejected: {resp['error']}")
                return
        else:
            await self.send_w3.eth.send_raw_transaction(raw)
        print(f"[{n}] sent {h} size ${rec['size_usd']:,.0f} expected ${rec['net_usd']:,.2f}")
        receipt = None
        for _ in range(20):
            await asyncio.sleep(0.25)
            try:
                receipt = await self.w3.eth.get_transaction_receipt(h)
                break
            except Exception:
                continue
        self.nonce = await self.w3.eth.get_transaction_count(self.sender, "pending")
        if receipt is None:
            print(f"[{n}] not included (bundle dropped or still pending) - no gas spent if dropped")
            return
        gas_bnb = receipt["gasUsed"] * receipt.get("effectiveGasPrice", gp) / 1e18
        if receipt["status"] == 1:
            profit_raw = 0
            for lg in receipt["logs"]:
                if lg["topics"] and lg["topics"][0] == ARB_TOPIC:
                    _, profit_raw = self.w3.codec.decode(["uint256", "uint256"], lg["data"])
            profit_usd = profit_raw / 1e18 * self.usd(rec["base"])
            ledger.append_trade(
                block_number=receipt["blockNumber"], tx_hash=h, borrow_token_symbol=rec["base"],
                borrow_token_address=C.ADDR[rec["base"]],
                route_token_addresses=f"{C.ADDR[rec['base']]}>{C.ADDR[rec['target']]}>{C.ADDR[rec['base']]}",
                pools=f"{rec['lo_pool']}>{rec['hi_pool']}", flash_amount_raw=route[3], gross_profit_raw=profit_raw,
                gross_profit_usd=round(profit_usd, 4), gas_used=receipt["gasUsed"], gas_cost_bnb=gas_bnb,
                gas_cost_usd_not_deductible=round(gas_bnb * self.wbnb_usd, 4),
                notes=f"{rec['lo_kind']}->{rec['hi_kind']} flash from {rec['lender']}",
            )
            self.risk.record_result(True)
            print(f"[{n}] WIN profit ${profit_usd:,.2f} (gas ${gas_bnb * self.wbnb_usd:.3f}) -> ledger")
        else:
            ledger.append_revert(block_number=receipt["blockNumber"], tx_hash=h, reason="reverted on-chain", gas_cost_bnb=gas_bnb)
            print(f"[{n}] REVERTED (gas ${gas_bnb * self.wbnb_usd:.3f}); streak {self.risk.consecutive_reverts + 1}")
            self.risk.record_result(False)


async def amain():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--mode", choices=["shadow", "live"], default=C.env("MODE_DEFAULT", "shadow"))
    ap.add_argument("--hours", type=float, default=24.0, help="stop after N hours (0 = run forever)")
    args = ap.parse_args()
    w3 = chain.connect(C.BSC_RPC_URL)
    cid = await w3.eth.chain_id
    if cid != 56:
        raise SystemExit(f"RPC chain id is {cid}, expected 56 (BSC)")
    if args.mode == "live":
        print("LIVE MODE: real transactions will be signed and sent. Ctrl+C within 10 s to abort.")
        await asyncio.sleep(10)
    await Scanner(w3, args.mode, args.hours).run()


if __name__ == "__main__":
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        from .shadow_report import report
        if SHADOW_OPPS.exists():
            print(report())
