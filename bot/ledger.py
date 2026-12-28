"""Schedule VDA ledger (tax year 2026-27). One row per executed, profitable trade.

Columns are designed for your CA / crypto-tax tool. Gas, VPS and RPC costs are recorded for your
own P&L but are NOT deductible against VDA income under the Income-tax Act 2025.
"""
from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone

from . import config as C

IST = timezone(timedelta(hours=5, minutes=30))
FIELDS = [
    "timestamp_ist", "block_number", "tx_hash", "chain", "borrow_token_symbol", "borrow_token_address",
    "route_token_addresses", "pools", "flash_amount_raw", "gross_profit_raw", "gross_profit_usd",
    "usd_inr_rate", "gross_profit_inr", "gas_used", "gas_cost_bnb", "gas_cost_usd_not_deductible",
    "tax_act", "tax_section_rate", "tax_section_tds", "tax_year", "notes",
]


def append_trade(**row) -> None:
    new = not C.LEDGER_PATH.exists()
    row.setdefault("timestamp_ist", datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"))
    row.setdefault("chain", "BSC (56)")
    row.setdefault("usd_inr_rate", C.USD_INR)
    if "gross_profit_usd" in row and "gross_profit_inr" not in row:
        row["gross_profit_inr"] = round(float(row["gross_profit_usd"]) * float(row["usd_inr_rate"]), 2)
    row.setdefault("tax_act", C.TAX_ACT)
    row.setdefault("tax_section_rate", C.TAX_SECTION_RATE)
    row.setdefault("tax_section_tds", C.TAX_SECTION_TDS)
    row.setdefault("tax_year", C.TAX_YEAR)
    with C.LEDGER_PATH.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)


def append_revert(**row) -> None:
    """Failed attempts go to a separate file (they are not VDA transfers, but the gas is real)."""
    path = C.LOGS / "reverts.csv"
    new = not path.exists()
    row.setdefault("timestamp_ist", datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S IST"))
    with path.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["timestamp_ist", "block_number", "tx_hash", "reason", "gas_cost_bnb"],
                           extrasaction="ignore")
        if new:
            w.writeheader()
        w.writerow(row)
