"""Offline self-test of the v9 fast gate maths (no network). Run: .venv/bin/python gate_selftest.py  (~2 s)"""
import asyncio, sys, types
from bot import liquidator_v2 as V
from bot.fast_gate import FastGate, ANSWER_UPDATED

A_ETH, A_USDC = "0x" + "11" * 20, "0x" + "22" * 20
F_ETH = V.cs("0x" + "aa" * 20)
U1, U2 = "0x" + "01" * 20, "0x" + "02" * 20
b = types.SimpleNamespace()
b.meta = {A_ETH: {"id": 0, "decimals": 18, "lt": 0.83}, A_USDC: {"id": 1, "decimals": 6, "lt": 0.78}}
b.prices = {A_ETH: 1500 * 10**8, A_USDC: 10**8}
# U1: 1 ETH collateral, 1200 USDC debt -> hf = 1500*0.83/1200 = 1.0375 ; U2: borrowed ETH against USDC
bits1 = (1 << (2 * 0 + 1)) | (1 << (2 * 1))
bits2 = (1 << (2 * 1 + 1)) | (1 << (2 * 0))
b.prepared = {U1: {"bits": bits1, "bal": {A_ETH: (10**18, 0), A_USDC: (0, 1200 * 10**6)}},
              U2: {"bits": bits2, "bal": {A_USDC: (2000 * 10**6, 0), A_ETH: (0, 10**18)}}}
hf1, hf2 = 1500 * 0.83 / 1200, 2000 * 0.78 / 1500
b.users = {U1: {"hf": hf1, "debt": 1200}, U2: {"hf": hf2, "debt": 1500}}
ms = types.SimpleNamespace(roles={"m1": ({F_ETH}, set())}, pos={("m1", U1): {"hf": 1.02, "debt": 500}}, seen={})
b.ms = ms
b.noroute = {}
g = FastGate(b, V)
g.reindex()
g.set_asset_feeds({A_ETH: {F_ETH}})
g.last[F_ETH] = 1500 * 10**8
ok = True
def log(price):
    return {"address": F_ETH, "topics": [bytes.fromhex(ANSWER_UPDATED), (price).to_bytes(32, "big")]}
# ETH -3%: Aave U1 -> 1.006 (just above 1 + eps, not yet); Morpho m1 1.02 -> 0.989 (crosses). ETH -4%: both cross
for drop, want_a, want_m in ((0.97, [], [("m1", U1)]), (0.96, [U1], [("m1", U1)])):
    g.last[F_ETH] = 1500 * 10**8
    assert g.note(log(int(1500 * 10**8 * drop)))
    rat = g.ratios()
    a, m = [x[0] for x in g.aave_candidates(rat)], g.morpho_candidates(rat)
    exp1 = 1500 * drop * 0.83 / 1200
    est1 = hf1 * rat[F_ETH]   # U1 is all-ETH collateral, so hf scales exactly with the ratio
    print(f"ETH x{drop}: aave {a} (U1 exact {exp1:.4f}), morpho {m}")
    ok &= a == want_a and m == want_m and abs(est1 - exp1) < 1e-9
# ETH +10%: U2 (ETH debt) should cross: 1.04/1.1 = 0.945
g.last[F_ETH] = 1500 * 10**8
g.note(log(int(1500 * 10**8 * 1.10)))
rat = g.ratios(); a = [x[0] for x in g.aave_candidates(rat)]
print(f"ETH x1.10: aave {a} (U2 exact {2000*0.78/(1650):.4f})")
ok &= a == [U2]
print("SELFTEST PASS" if ok else "SELFTEST FAIL"); sys.exit(0 if ok else 1)
