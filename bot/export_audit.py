"""48-hour sweep summary + audit pack for your CA and the INR off-ramp.

    python -m bot.export_audit --hours 48      # summary of the last 48 h + audit pack
    python -m bot.export_audit --all           # whole tax year

Creates logs/audit_pack_<timestamp>/ (and a .zip) containing:
  - schedule_vda_ledger_2026_27.csv (full) and ledger_window.csv (selected window)
  - reverts.csv (failed attempts and their gas, for your own P&L)
  - explorer_*.csv: transaction + token-transfer history from the Etherscan V2 API (chainid 56)
    for the hot wallet, the FlashArbBSC contract and the profit wallet
  - summary.txt: gross profit USD/INR, the 31.2% tax reserve, and what to off-ramp
"""
from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

import pandas as pd
from eth_account import Account

from . import chain, config as C
from .chain import enc, multicall, dec_words
from .ledger import IST

API = "https://api.etherscan.io/v2/api"


def explorer(action: str, address: str, chain_id: int = 56) -> list[dict]:
    if not C.ETHERSCAN_API_KEY:
        return []
    q = urllib.parse.urlencode({"chainid": chain_id, "module": "account", "action": action, "address": address,
                                "startblock": 0, "endblock": 99_999_999, "sort": "asc", "apikey": C.ETHERSCAN_API_KEY})
    with urllib.request.urlopen(f"{API}?{q}", timeout=30) as r:
        data = json.loads(r.read())
    return data["result"] if isinstance(data.get("result"), list) else []


async def profit_wallet_balances() -> dict[str, float]:
    w3 = chain.connect(C.BSC_RPC_URL)
    calls = [(C.ADDR[s], enc(w3, "balanceOf(address)", ["address"], [chain.cs(C.PROFIT_WALLET)])) for s in C.ADDR]
    res = await multicall(w3, calls)
    return {s: (dec_words(r, 1) or [0])[0] / 1e18 for s, r in zip(C.ADDR, res)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=48)
    ap.add_argument("--all", action="store_true")
    a = ap.parse_args()

    stamp = datetime.now(IST).strftime("%Y%m%d_%H%M")
    out = C.LOGS / f"audit_pack_{stamp}"
    out.mkdir(parents=True, exist_ok=True)

    lines = [f"Audit pack generated {datetime.now(IST):%Y-%m-%d %H:%M IST}", ""]
    if C.LEDGER_PATH.exists():
        df = pd.read_csv(C.LEDGER_PATH)
        shutil.copy(C.LEDGER_PATH, out / C.LEDGER_PATH.name)
        df["ts"] = pd.to_datetime(df["timestamp_ist"].str.replace(" IST", ""), format="%Y-%m-%d %H:%M:%S")
        if not a.all:
            cutoff = datetime.now(IST).replace(tzinfo=None) - timedelta(hours=a.hours)
            df = df[df["ts"] >= cutoff]
        df.drop(columns=["ts"]).to_csv(out / "ledger_window.csv", index=False)
        gross_usd = float(df["gross_profit_usd"].sum())
        gross_inr = float(df["gross_profit_inr"].sum())
        gas_usd = float(df["gas_cost_usd_not_deductible"].fillna(0).sum())
        window = "whole ledger" if a.all else f"last {a.hours:.0f} h"
        lines += [
            f"Window: {window}",
            f"Winning trades: {len(df)}",
            f"Gross VDA profit: ${gross_usd:,.2f}  =  INR {gross_inr:,.0f}",
            f"Tax reserve 31.2% (30% + 4% cess, {C.TAX_SECTION_RATE}): INR {gross_inr * 0.312:,.0f}  <- keep aside, do not spend",
            f"Gas on winning trades (not deductible): ${gas_usd:,.2f}",
            "",
            "Off-ramp note: selling on an FIU-IND exchange deducts 1% TDS on the sale value",
            f"({C.TAX_SECTION_TDS}); it appears in Form 26AS/AIS and is credited against the 31.2%.",
        ]
    else:
        lines.append("No ledger yet (no winning live trades).")
    rev = C.LOGS / "reverts.csv"
    if rev.exists():
        shutil.copy(rev, out / "reverts.csv")
        lines.append(f"Reverted attempts logged: {len(pd.read_csv(rev))}")

    if C.PROFIT_WALLET:
        bals = asyncio.run(profit_wallet_balances())
        lines += ["", f"Profit wallet {C.PROFIT_WALLET} balances now:"]
        lines += [f"  {s:6} {v:,.6f}" for s, v in bals.items() if v > 0] or ["  (empty)"]

    addrs = {}
    if C.PRIVATE_KEY:
        addrs["hot_wallet"] = Account.from_key(C.PRIVATE_KEY).address
    if C.FLASHARB_ADDRESS:
        addrs["flasharb_contract"] = C.FLASHARB_ADDRESS
    if C.PROFIT_WALLET:
        addrs["profit_wallet"] = C.PROFIT_WALLET
    if C.ETHERSCAN_API_KEY:
        for label, addr in addrs.items():
            for action in ("txlist", "tokentx"):
                rows = explorer(action, addr)
                if rows:
                    pd.DataFrame(rows).to_csv(out / f"explorer_{label}_{action}.csv", index=False)
        lines.append("\nExplorer history exported via Etherscan V2 API (chainid 56).")
    else:
        lines.append("\nSet ETHERSCAN_API_KEY in .env to include explorer CSVs (or export them manually from bscscan.com).")

    (out / "summary.txt").write_text("\n".join(lines) + "\n")
    shutil.make_archive(str(out), "zip", out)
    print("\n".join(lines))
    print(f"\nAudit pack: {out}.zip")


if __name__ == "__main__":
    main()
