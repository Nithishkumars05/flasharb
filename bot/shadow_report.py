"""Turns shadow-mode logs into the "GO LIVE vs. PIVOT TO ARBITRUM" decision report.

    python -m bot.shadow_report
"""
from __future__ import annotations

import json
import statistics
from collections import Counter

from . import config as C

OPPS = C.LOGS / "shadow_opps.jsonl"
OUTCOMES = C.LOGS / "shadow_outcomes.jsonl"


def _read(path):
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def report() -> str:
    opps, outs = _read(OPPS), _read(OUTCOMES)
    if not opps:
        return "No shadow data yet. Run: python -m bot.scanner --mode shadow --hours 24"
    hours = max((opps[-1]["ts"] - opps[0]["ts"]) / 3600, 1e-9)
    sim_ok = [o for o in opps if o["sim_status"] == "ok"]
    profitable = [o for o in sim_ok if o["net_usd"] > 0]
    reasons = Counter(o["sim_status"] for o in opps if o["sim_status"] != "ok")
    resolved = [o for o in outs if o.get("persisted_next_block") is not None]
    persisted = [o for o in resolved if o["persisted_next_block"]]
    captor_classes = Counter(c["class"] for o in outs for c in o.get("captors", []))
    captor_to = Counter(c["to"] for o in outs for c in o.get("captors", []))
    captured = sum(1 for o in outs if o.get("captors"))
    lat = [o["latency_ms"] for o in opps]

    d = C.DECISION
    per_day = len(persisted) / hours * 24
    exp_daily = sum(o["net_usd"] for o in persisted) / hours * 24 * d["assumed_win_share"]
    window_usd = exp_daily * d["days_in_window"]
    checks = [
        (hours >= d["min_hours"], f"data covers {hours:.1f} h (need >= {d['min_hours']} h)"),
        (per_day >= d["min_persisted_per_day"], f"{per_day:.1f} gaps/day still open one block later (need >= {d['min_persisted_per_day']})"),
        (window_usd >= d["outlay_usd"], f"expected 8-day profit ${window_usd:,.2f} at {d['assumed_win_share']:.0%} win share (need >= ${d['outlay_usd']:.0f} outlay)"),
    ]
    go = all(ok for ok, _ in checks)

    L = []
    L.append("=" * 72)
    L.append(" SHADOW MODE REPORT  —  GO LIVE vs. PIVOT TO ARBITRUM")
    L.append("=" * 72)
    L.append(f" Window: {hours:.1f} h | opportunities screened: {len(opps)} | simulated OK: {len(sim_ok)} | net-positive after gas: {len(profitable)}")
    if lat:
        L.append(f" Detection latency (block seen -> simulated): median {statistics.median(lat):.0f} ms, p90 {sorted(lat)[int(0.9 * (len(lat) - 1))]:.0f} ms")
    if profitable:
        p = [o["net_usd"] for o in profitable]
        L.append(f" Net simulated profit per opportunity: median ${statistics.median(p):,.2f}, max ${max(p):,.2f}, total ${sum(p):,.2f}")
        L.append(f" Optimal size (pool-depth sizing): median ${statistics.median(o['size_usd'] for o in profitable):,.0f}")
    if reasons:
        L.append(" Simulation rejects: " + ", ".join(f"{k} x{v}" for k, v in reasons.most_common(6)))
    L.append("")
    L.append(f" Outcomes tracked: {len(outs)} | still open next block: {len(persisted)} | arb-captured within 2 blocks: {captured}")
    for cls, cnt in captor_classes.most_common():
        L.append(f"   captured by {cls}: {cnt}")
    if captor_to:
        L.append(" Top capturing contracts (look these up on BscScan and label them in config.KNOWN_BUILDER_CONTRACTS):")
        for addr, cnt in captor_to.most_common(8):
            L.append(f"   {addr}  x{cnt}")
    L.append("")
    for ok, text in checks:
        L.append(f"  [{'PASS' if ok else 'FAIL'}] {text}")
    L.append("")
    if go:
        L.append(" DECISION: GO LIVE (small). Deploy, fund the gas wallet with the LEAN amount first ($15),")
        L.append("           keep the kill switches on, and re-run this report after 48 h of live data.")
    else:
        L.append(" DECISION: PIVOT. Do not spend on BSC infrastructure. Gaps are being closed before a")
        L.append("           normal-speed bot can act. Next: Arbitrum/Base liquidation module (python -m bot.liquidator_l2 --chain base).")
    L.append("=" * 72)
    text = "\n".join(L)
    (C.LOGS / "shadow_report.txt").write_text(text)
    return text


if __name__ == "__main__":
    print(report())
